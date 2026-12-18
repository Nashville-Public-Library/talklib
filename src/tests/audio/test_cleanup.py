"""Exercise the real local FFmpeg binary. No network or production media needed."""
import os
from pathlib import Path
import subprocess
import sys
import wave

import pytest

from talklib import TLAudio
from talklib.audio import processor


def recording(path, expression, duration, *args):
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
        "-i", f"aevalsrc={expression}:s=44100:d={duration}", *args, path,
    ], check=True)
    return path


def test_wav_pause_limit_hints_and_loudness(tmp_path):
    source = recording(tmp_path / "Morning News.WAV",
                       r"0.2*sin(2*PI*440*t)*(between(t\,0\,2)+between(t\,11\,13)+"
                       r"between(t\,14\,16)+between(t\,24\,26))", 26)
    original = source.read_bytes()
    result = TLAudio(source).process()
    assert source.read_bytes() != original
    assert result.output_file.name == "Morning News.WAV"
    assert list(tmp_path.iterdir()) == [source]
    assert result.pauses_shortened == 2
    assert result.silence_removed == pytest.approx(13, abs=0.02)
    assert result.processed_duration == pytest.approx(13, abs=0.02)
    assert result.loudness_lufs == pytest.approx(-22, abs=0.5)
    assert [line[:12] for line in result.review_suggestions] == ["00:00:02.000", "00:00:09.000"]
    with wave.open(str(result.output_file)) as f:
        assert f.getparams()[:3] == (1, 2, 44100)
    assert TLAudio(source, source).process().output_file == source


def test_cli_stereo_mp3_without_server_environment(tmp_path):
    source = recording(tmp_path / "stereo source.mp3", "0.1*sin(2*PI*550*t)", 5,
                       "-ar", "48000", "-ac", "2")
    out = tmp_path / "stereo source.wav"
    out.write_bytes(b"old output")
    env = os.environ.copy()
    env.pop("destinations", None)
    cli = [sys.executable, "-m", "talklib.cli", "--clean-audio", source]
    kwargs = dict(cwd=Path(__file__).resolve().parents[2], env=env, text=True, capture_output=True)
    run = subprocess.run(cli, **kwargs)
    assert run.returncode == 0, run.stderr
    assert "Measured output loudness" in run.stdout
    with wave.open(str(out)) as f:
        assert f.getparams()[:3] == (1, 2, 44100)
        assert f.getnframes() == pytest.approx(44100 * 5, abs=50)
    assert list(tmp_path.iterdir()) == [out]


def test_mp3_explicit_destination_removes_source(tmp_path):
    source = recording(tmp_path / "article.MP3", "0.1*sin(2*PI*440*t)", 4)
    out = tmp_path / "custom.wav"
    assert TLAudio(source, out).process().output_file == out
    assert list(tmp_path.iterdir()) == [out]
    with wave.open(str(out)) as f:
        assert f.getparams()[:3] == (1, 2, 44100)


def test_mp3_destination_failure_keeps_source(tmp_path):
    source = recording(tmp_path / "article.mp3", "0.1*sin(2*PI*440*t)", 4)
    original = source.read_bytes()
    source.with_suffix(".wav").mkdir()
    with pytest.raises(OSError):
        TLAudio(source).process()
    assert source.read_bytes() == original


@pytest.mark.parametrize("duration,expected", [(0.2, 0.2), (2, 2), (4, 2)])
def test_silence(tmp_path, duration, expected):
    source = recording(tmp_path / "silence.wav", "0", duration)
    result = TLAudio(source).process()
    assert result.processed_duration == expected
    assert result.loudness_lufs is None
    assert result.pauses_shortened == int(duration > 2)


def test_untouched_short_pauses_and_end_caps(tmp_path):
    source = recording(tmp_path / "edges.wav",
                       r"0.2*sin(2*PI*450*t)*(between(t\,3\,4)+between(t\,6\,7))", 10)
    out = tmp_path / "separate.wav"
    out.write_bytes(b"old output")
    result = TLAudio(source, out, normalization=False, noise_reduction=False).process()
    assert result.output_file == out
    assert result.pauses_shortened == 2
    assert result.silence_removed == pytest.approx(2)
    with wave.open(str(result.output_file)) as f, wave.open(str(source)) as src:
        src.setpos(44100)
        assert f.readframes(8*44100) == src.readframes(8*44100)


@pytest.mark.parametrize("hz", [50, 60])
def test_hum_is_reduced(tmp_path, hz):
    source = recording(tmp_path / "hum.wav", f"0.1*sin(2*PI*{hz}*t)", 6)
    result = TLAudio(source, normalization=False).process()
    assert f"{hz} Hz" in result.summary()
    with wave.open(str(result.output_file)) as wav:
        wav.setpos(44100)
        assert max(memoryview(wav.readframes(44100)).cast("h")) < 100


def test_invalid_files_preserve_input(tmp_path):
    source = tmp_path / "broken.wav"
    source.write_bytes(b"invalid")
    with pytest.raises(ValueError):
        TLAudio(source, tmp_path / "out.mp3").process()
    with pytest.raises(RuntimeError):
        TLAudio(source).process()
    assert source.read_bytes() == b"invalid"
    assert list(tmp_path.iterdir()) == [source]


def test_denoise_preserves_both_edges(tmp_path):
    # Quiet background between tones triggers the broadband filter.
    source = recording(tmp_path / "edges.wav",
                       r"0.002*sin(2*PI*310*t)+0.3*cos(2*PI*510*t)*(lt(t\,2)+gt(t\,3.5))", 6)
    result = TLAudio(source, normalization=False).process()
    assert "light background noise reduction" in result.summary()
    assert result.original_duration == result.processed_duration == 6
    with wave.open(str(result.output_file)) as f:
        assert max(memoryview(f.readframes(100)).cast("h")) > 1000
        f.setpos(f.getnframes() - 100)
        assert max(memoryview(f.readframes(100)).cast("h")) > 1000


def test_noisy_room_with_quiet_speech(tmp_path):
    source = recording(tmp_path / "quiet.wav",
                       r"0.001*sin(2*PI*330*t)+0.06*sin(2*PI*610*t)*(lt(t\,2)+gt(t\,7))", 9)
    result = TLAudio(source, noise_reduction=False).process()
    assert result.pauses_shortened == 1
    assert result.silence_removed == pytest.approx(3, abs=0.02)
    assert result.loudness_lufs == pytest.approx(-22, abs=0.5)


@pytest.mark.parametrize("filename", ["input.wav", "input.mp3"])
def test_no_publish_on_verification_failure(tmp_path, monkeypatch, filename):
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
