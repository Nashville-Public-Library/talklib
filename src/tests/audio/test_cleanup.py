"""Exercise the real local FFmpeg binary. No network or production media needed."""
import os
from pathlib import Path
import subprocess
import sys
import wave
from array import array

import pytest

from talklib import TLAudio
from talklib.audio import processor
from talklib.audio import mouth
from talklib.audio.intro import _detect
from talklib.audio.noise import _power
from talklib.audio.silence import RATE, Cut, pauses, shorten


def recording(path, expression, duration, *args):
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
        "-i", f"aevalsrc={expression}:s=44100:d={duration}", *args, path,
    ], check=True)
    return path


@pytest.fixture
def tone_bounds(monkeypatch):
    # Isolate DSP tests from the voice classifier. A sine wave isn't narration.
    monkeypatch.setattr(processor, "speech_bounds", lambda count, read: (0, count))


def assert_padding(f):
    f.rewind()
    assert f.readframes(22050) == bytes(44100)
    assert f.readframes(1) != bytes(2)
    f.setpos(f.getnframes() - 22051)
    assert f.readframes(1) != bytes(2)
    assert f.readframes(22050) == bytes(44100)


def test_wav_pause_limit_hints_and_loudness(tmp_path, tone_bounds):
    source = recording(tmp_path / "Morning News.WAV",
                       r"0.2*sin(2*PI*440*t)*(between(t\,0\,2)+between(t\,11\,13)+"
                       r"between(t\,14\,16)+between(t\,24\,26))", 26)
    original = source.read_bytes()
    result = TLAudio(source, noise_reduction=False).process()
    assert source.read_bytes() != original
    assert result.output_file.name == "Morning News.WAV"
    assert list(tmp_path.iterdir()) == [source]
    assert result.pauses_shortened == 2
    assert result.silence_removed == pytest.approx(13, abs=0.02)
    assert result.processed_duration == pytest.approx(14, abs=0.02)
    assert result.loudness_lufs == pytest.approx(-22, abs=0.5)
    assert [line[:12] for line in result.review_suggestions] == ["00:00:02.500", "00:00:09.500"]
    with wave.open(str(result.output_file)) as f:
        assert f.getparams()[:3] == (1, 2, 44100)
        assert_padding(f)


def test_opening_detection():
    quiet = [mouth.Window(-90, -80, 0)] * 32
    music = [mouth.Window(-23, -12, .02)] * 70
    voice = [mouth.Window(-22, -14, .96)] * 80
    bumper = music + voice + music + quiet
    for opening in (quiet, music[:12], [mouth.Window(-45, -36, .05)] * 75):
        assert _detect(opening + voice + quiet + voice) == (0, 0)
    for n in (1, 2):
        end, number = _detect(quiet + bumper * n + voice)
        assert number == n
        assert 0 < (len(quiet + bumper * n) * .032 - end) < 1.024
    assert _detect(music + voice) == (len(music) * .032, 1)


def test_two_bumpers_before_reading(tmp_path):
    if " flite " not in subprocess.check_output(["ffmpeg", "-hide_banner", "-filters"], text=True):
        pytest.skip("This FFmpeg build lacks the flite speech synthesizer")
    source = tmp_path / "program.wav"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
        "flite=text='Today we are reading a story in the morning newspaper.'"
        ",aresample=44100,adelay=13000:all=1,apad=pad_dur=1[s];"
        "sine=f=440:d=3,adelay=1000:all=1[a];"
        "sine=f=880:d=3,adelay=7000:all=1[b];"
        "[s][a][b]amix=inputs=3:duration=first:normalize=0", source,
    ], check=True)
    result = TLAudio(source, normalization=False).process()
    assert "Preserved 2" in result.summary()
    assert result.pauses_shortened == 2
    assert result.processed_duration > 12
    with wave.open(str(source)) as f:
        assert_padding(f)
        # Three seconds of each signal with the three-second gap capped at two.
        for t, hz in [(0.6, 440), (5.6, 880)]:
            f.setpos(round(t * RATE))
            signal = array("h", f.readframes(round(2.8 * RATE)))
            crossings = sum(x <= 0 < y for x, y in zip(signal, signal[1:]))
            assert crossings == pytest.approx(2.8 * hz, abs=2)
            assert max(signal) == pytest.approx(4095, abs=2)


def test_manual_intro_review_offsets(tmp_path, monkeypatch):
    source = recording(tmp_path / "opening.wav",
                       r"0.2*sin(2*PI*440*t)*(between(t\,1\,4)+between(t\,5\,9))", 9)
    monkeypatch.setattr(processor, "find_intro", lambda _: pytest.fail("Auto detection ran"))
    monkeypatch.setattr(processor, "speech_bounds", lambda count, read: (RATE, count))
    monkeypatch.setattr(processor, "mouth_cuts", lambda *args: ([], [2 * RATE]))
    result = TLAudio(source, intro_end=4, normalization=False, noise_reduction=False).process()
    assert result.original_duration == pytest.approx(9)
    assert result.review_suggestions[0].startswith("00:00:05.500")
    assert "00:00:05.000" in result.summary()


@pytest.mark.parametrize("end", [-1, float("nan"), 10])
def test_invalid_intro_preserves_source(tmp_path, end):
    source = recording(tmp_path / "opening.wav", "0.1*sin(2*PI*440*t)", 3)
    original = source.read_bytes()
    with pytest.raises(ValueError, match="intro-end"):
        TLAudio(source, intro_end=end, noise_reduction=False).process()
    assert source.read_bytes() == original


def test_cli_stereo_mp3_without_server_environment(tmp_path):
    if " flite " not in subprocess.check_output(["ffmpeg", "-hide_banner", "-filters"], text=True):
        pytest.skip("This FFmpeg build lacks the flite speech synthesizer")
    source = tmp_path / "stereo source.mp3"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
        "flite=text='Here is the morning newspaper. This is a recording for testing the audio system.'"
        ",aresample=44100,adelay=2000:all=1,apad=pad_dur=2[s];"
        "anoisesrc=d=0.4:a=0.02:r=44100:seed=42[n];[s][n]amix=duration=first:normalize=0",
        "-ar", "48000", "-ac", "2", source,
    ], check=True)
    out = tmp_path / "stereo source.wav"
    out.write_bytes(b"old output")
    env = os.environ.copy()
    env.pop("destinations", None)
    cli = [sys.executable, "-m", "talklib.cli", "--clean-audio", source]
    kwargs = dict(cwd=Path(__file__).resolve().parents[2], env=env, text=True, capture_output=True)
    run = subprocess.run(cli, **kwargs)
    assert run.returncode == 0, run.stderr
    assert "Measured output loudness" in run.stdout
    assert "Working on your file..." in run.stderr
    assert "Working on your file..." not in run.stdout
    with wave.open(str(out)) as f:
        assert f.getparams()[:3] == (1, 2, 44100)
        assert_padding(f)
        assert 3 < f.getnframes() / 44100 < 9
        f.setpos(22050)
        assert max(memoryview(f.readframes(4410)).cast("h")) > 100
    assert list(tmp_path.iterdir()) == [out]


def test_mp3_explicit_destination_removes_source(tmp_path, tone_bounds):
    source = recording(tmp_path / "article.MP3", "0.1*sin(2*PI*440*t)", 4)
    out = tmp_path / "custom.wav"
    assert TLAudio(source, out).process().output_file == out
    assert list(tmp_path.iterdir()) == [out]
    with wave.open(str(out)) as f:
        assert f.getparams()[:3] == (1, 2, 44100)


def test_mp3_destination_failure_keeps_source(tmp_path, tone_bounds):
    source = recording(tmp_path / "article.mp3", "0.1*sin(2*PI*440*t)", 4)
    original = source.read_bytes()
    source.with_suffix(".wav").mkdir()
    with pytest.raises(OSError):
        TLAudio(source).process()
    assert source.read_bytes() == original


@pytest.mark.parametrize("duration", [0.2, 2, 4])
def test_silence_preserves_original(tmp_path, duration):
    source = recording(tmp_path / "silence.wav", "0", duration)
    original = source.read_bytes()
    with pytest.raises(ValueError, match="narration"):
        TLAudio(source).process()
    assert source.read_bytes() == original


def test_untouched_short_pauses_and_end_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(processor, "speech_bounds", lambda count, read: (3*44100, 7*44100))
    source = recording(tmp_path / "edges.wav",
                       r"0.2*sin(2*PI*450*t)*(between(t\,3\,4)+between(t\,6\,7))", 10)
    out = tmp_path / "separate.wav"
    out.write_bytes(b"old output")
    result = TLAudio(source, out, normalization=False, noise_reduction=False).process()
    assert result.output_file == out
    assert result.pauses_shortened == 0
    assert result.processed_duration == pytest.approx(5, abs=0.001)
    with wave.open(str(result.output_file)) as f, wave.open(str(source)) as src:
        assert_padding(f)
        f.setpos(44100)
        assert f.readframes(2*44100).count(0) > 44100
        assert src.getnframes() == 10*44100


@pytest.mark.parametrize("hz", [50, 60])
def test_hum_is_reduced(tmp_path, hz, tone_bounds):
    source = recording(tmp_path / "hum.wav", f"0.1*sin(2*PI*{hz}*t)+0.2*sin(2*PI*440*t)", 6)
    result = TLAudio(source, normalization=False).process()
    assert f"{hz} Hz" in result.summary()
    samples = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", "1", "-i", source,
                                       "-t", "1", "-ar", "2000", "-f", "f32le", "pipe:1"])
    assert _power(array("f", samples), hz) < 1e-5


def test_invalid_files_preserve_input(tmp_path):
    source = tmp_path / "broken.wav"
    source.write_bytes(b"invalid")
    with pytest.raises(ValueError):
        TLAudio(source, tmp_path / "out.mp3").process()
    with pytest.raises(RuntimeError):
        TLAudio(source).process()
    assert source.read_bytes() == b"invalid"
    assert list(tmp_path.iterdir()) == [source]


def test_interactive_progress(tmp_path, tone_bounds, monkeypatch, capsys):
    from rich.console import Console
    from talklib.cli import _clean_with_progress

    source = recording(tmp_path / "progress.wav", "0.1*sin(2*PI*550*t)", 3)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    # Use a fixed-width terminal without writing through the Windows console
    # API, which bypasses pytest's captured stderr.
    monkeypatch.setenv("TERM", "xterm")
    terminal = Console(file=sys.stderr, width=100, force_terminal=True,
                       legacy_windows=False, color_system=None)
    monkeypatch.setattr("rich.console.Console", lambda **kwargs: terminal)
    result = _clean_with_progress(TLAudio(source))
    assert result.output_file == source
    captured = capsys.readouterr()
    assert captured.out == ""
    stages = ["Reducing background noise", "Removing mouth clicks", "Checking speech pauses",
              "Measuring loudness", "Verifying output", "Saving WAV", "Complete"]
    for stage in stages:
        assert stage in captured.err, (stage, captured.err[-1000:])
    positions = [captured.err.index(stage) for stage in stages]
    assert positions == sorted(positions)


def test_basic_terminal_gets_plain_status(monkeypatch, capsys):
    from talklib.cli import _clean_with_progress
    from unittest.mock import Mock

    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "dumb")
    _clean_with_progress(Mock())
    assert capsys.readouterr().err == "Working on your file...\n"


def test_api_quiet_by_default(tmp_path, tone_bounds, capsys):
    source = recording(tmp_path / "api.wav", "0.1*sin(2*PI*550*t)", 2)
    TLAudio(source).process()
    assert capsys.readouterr() == ("", "")


def test_denoise_preserves_both_edges(tmp_path, tone_bounds):
    # Quiet background between tones triggers the broadband filter.
    source = recording(tmp_path / "edges.wav",
                       r"0.002*sin(2*PI*310*t)+0.3*cos(2*PI*510*t)*(lt(t\,2)+gt(t\,3.5))", 6)
    result = TLAudio(source, normalization=False).process()
    assert "11.7 dB noise reduction" in result.summary()
    assert result.processed_duration == pytest.approx(7, abs=0.001)
    with wave.open(str(result.output_file)) as f:
        assert_padding(f)
        f.setpos(22050)
        assert max(memoryview(f.readframes(100)).cast("h")) > 1000
        f.setpos(3*44100)
        assert max(memoryview(f.readframes(4410)).cast("h")) < 20
        f.setpos(f.getnframes() - 22050 - 441)
        assert max(memoryview(f.readframes(441)).cast("h")) > 1000


def test_noisy_room_with_quiet_speech(tmp_path, tone_bounds):
    source = recording(tmp_path / "quiet.wav",
                       r"0.001*sin(2*PI*330*t)+0.06*sin(2*PI*610*t)*(lt(t\,2)+gt(t\,7))", 9)
    result = TLAudio(source, noise_reduction=False).process()
    assert result.pauses_shortened == 1
    assert result.silence_removed == pytest.approx(3, abs=0.02)
    assert result.loudness_lufs == pytest.approx(-22, abs=0.5)


def test_pause_measured_after_click_removal(tmp_path, tone_bounds, monkeypatch):
    # The background is too loud to pass the peak-only silence threshold.
    source = recording(tmp_path / "break.wav",
                       r"0.015*sin(2*PI*310*t)+0.2*sin(2*PI*610*t)*(lt(t\,2)+gt(t\,5))", 7)
    monkeypatch.setattr(processor, "mouth_cuts", lambda *args: ([Cut(3*RATE, RATE//2)], []))
    voice = mouth.Window(-24, -14, .98)
    room = mouth.Window(-40, -34, .02)

    def scan(length, read_window):
        assert length == RATE * 6.5
        return [voice]*62 + [room]*78 + [voice]*63

    monkeypatch.setattr(processor, "scan_windows", scan)
    result = TLAudio(source, noise_reduction=False, normalization=False).process()
    assert result.pauses_shortened == 1
    assert 0.5 <= result.silence_removed <= 0.6
    assert 6.9 <= result.processed_duration <= 7


def test_noisy_pause_preserves_quiet_words_and_avoids_double_cut(tmp_path):
    levels = tmp_path / "levels.txt"
    voice = mouth.Window(-22, -13, .99)
    soft = mouth.Window(-48, -38, .96)
    background = mouth.Window(-54, -40, .04)
    windows = [voice]*10 + [background]*42 + [soft]*6 + [background]*42 + [voice]*10
    levels.write_text("lavfi.peak=-32\n" * 352)
    assert pauses(levels, 352*441, 2*RATE, windows) == []
    windows[52:58] = [background]*6
    windows[55] = mouth.Window(-44, -34, .6)  # One transient, no sustained voice.
    levels.write_text("lavfi.peak=-20\n"*32 + "lavfi.peak=-80\n"*288 + "lavfi.peak=-20\n"*32)
    gaps = pauses(levels, 352*441, 2*RATE, windows)
    assert len(gaps) == 1
    assert 1.9*RATE <= gaps[0].length - gaps[0].removed <= 2*RATE


def test_isolated_click_group_excised_with_breath(tmp_path, monkeypatch):
    room = mouth.Window(-68, -60, .02)
    click = mouth.Window(-43, -23, .12)
    voice = mouth.Window(-22, -14, .99)
    breath = mouth.Window(-50, -41, .03)
    windows = ([voice]*10 + [room]*10 + [click, room, click] +
               [breath]*9 + [room]*7 + [voice]*11)
    monkeypatch.setattr(mouth, "scan_windows", lambda *args: windows)
    count = round(len(windows) * .032 * RATE)
    cuts, review = mouth.mouth_cuts(count, None, 0, count)
    assert len(cuts) == 1 and not review
    samples = array("f", [0.0]) * count
    for i in (20, 22, 30):
        samples[round((i + .5) * .032 * RATE)] = .75
    samples[-1] = .25
    raw = tmp_path / "clicks.pcm"
    raw.write_bytes(samples.tobytes())
    cleaned = array("f", shorten(raw, cuts, 0, count).read_bytes())
    assert len(cleaned) == count - cuts[0].removed
    assert all(s == 0 for s in cleaned[:-1])
    assert cleaned[-1] == .25


def test_impulse_next_to_speech_is_not_cut():
    windows = [mouth.Window(-65, -56, .02)] * 24
    windows[11] = mouth.Window(-43, -21, .09)
    windows[13] = mouth.Window(-25, -15, .99)
    assert list(mouth._regions(windows)) == [(11, None)]


@pytest.mark.parametrize("burst", [
    [(-37, -19, .05), (-62, -51, .07), (-50, -33, .17)],
    [(-35, -14, .06), (-49, -33, .10), (-42, -29, .44)],
    [(-38, -19, .02), (-50, -33, .16), (-52, -35, .21)],
])
def test_loud_cluster_in_quiet_gap(burst):
    room = mouth.Window(-68, -60, .02)
    voice = mouth.Window(-23, -12, .99)
    windows = [voice]*8 + [room]*9 + [mouth.Window(*v) for v in burst]
    windows += [mouth.Window(-52, -41, .18)]*5 + [room]*5 + [voice]*8
    regions = list(mouth._regions(windows))
    assert len(regions) == 1
    left, right = regions[0]
    assert left < 17 and 20 <= right < 30


def test_loud_plosive_leading_into_word_is_preserved():
    room = mouth.Window(-68, -60, .02)
    voice = mouth.Window(-23, -12, .99)
    windows = [room]*12 + [mouth.Window(-32, -11, .12), room] + [voice]*10
    assert not any(end is not None for _, end in mouth._regions(windows))


@pytest.mark.parametrize("ticks,tail", [
    ([(-46,-24,.12), (-47,-29,.25), (-60,-50,.12), (-43,-28,.61)],
     [(-51,-41,.65), (-46,-36,.87), (-45,-35,.86)]),
    ([(-62,-44,.07), (-54,-39,.14), (-59,-52,.07), (-47,-32,.70)],
     [(-57,-48,.40), (-62,-54,.19), (-57,-49,.06)]),
    ([(-64,-49,.08), (-51,-36,.22)],
     [(-59,-50,.13), (-56,-46,.08), (-52,-43,.16)]),
    ([(-38,-20,.04), (-49,-33,.29), (-51,-33,.45)],
     [(-53,-42,.38), (-48,-38,.56), (-45,-35,.68)]),
])
def test_quiet_click_clusters_before_breath(ticks, tail):
    room = mouth.Window(-68, -61, .02)
    voice = mouth.Window(-23, -12, .99)
    windows = [voice]*8 + [room]*8 + [mouth.Window(*v) for v in ticks + tail]
    windows += [mouth.Window(-46, -36, .7)]*5 + [room]*4 + [voice]*8
    cuts = [(a,b) for a,b in mouth._regions(windows) if b is not None]
    assert len(cuts) == 1
    start, end = cuts[0]
    assert start < 16 and 16 + len(ticks) <= end < 16 + len(ticks) + len(tail)


def test_paired_consonants_are_not_removed_before_a_vowel():
    room = mouth.Window(-68, -60, .02)
    voice = mouth.Window(-23, -12, .99)
    ticks = [mouth.Window(-48, -30, .05), mouth.Window(-44, -28, .2)]
    windows = [room]*10 + ticks + [room] + [voice]*12
    assert not any(end is not None for _, end in mouth._regions(windows))


def test_faint_trailing_tick_needs_an_isolated_pair():
    room = mouth.Window(-68, -60, .02)
    voice = mouth.Window(-23, -12, .99)
    pair = [mouth.Window(-54, -39, .14), mouth.Window(-47, -31, .7)]
    tick = mouth.Window(-64.4, -52.2, .02)
    windows = [room]*9 + pair + [room]*5 + [tick] + [room]*8 + [voice]*8
    assert any(end and start < 9 and end > 16 for start, end in mouth._regions(windows))
    windows[9:11] = [room, room]
    assert list(mouth._regions(windows)) == []


@pytest.mark.parametrize("filename", ["input.wav", "input.mp3"])
def test_no_publish_on_verification_failure(tmp_path, monkeypatch, filename, tone_bounds):
    source = recording(tmp_path / filename, "0.1*sin(2*PI*550*t)", 1)
    original = source.read_bytes()
    destination = source.with_suffix(".wav")
    if source != destination:
        destination.write_bytes(b"previous WAV")

    def fail(*args):
        raise RuntimeError("verify failed")

    monkeypatch.setattr(processor, "_verify", fail)
    with pytest.raises(RuntimeError, match="verify failed"):
        TLAudio(source).process()
    assert source.read_bytes() == original
    assert destination.read_bytes() == (original if source == destination else b"previous WAV")
    assert set(tmp_path.iterdir()) == {source, destination}
