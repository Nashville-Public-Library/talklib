"""Single-file processing with a private workspace and verified WAV replacement."""
import json
import math
import subprocess
import sys
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .edges import PAD, finish, speech_bounds
from .intro import SCAN_SECONDS, find_intro, prepend
from .mouth import mouth_cuts, scan_windows
from .noise import NOISE_REDUCTION_DB, PROFILE_RATE, noise_filters
from .silence import LEVEL_FILTER, RATE, WIDTH, pauses, shorten

_FLOAT = "f32le" if sys.byteorder == "little" else "f32be"
_RAW = ["-f", _FLOAT, "-ar", str(RATE), "-ac", "1"]
_AUDIO = ["-map", "0:a:0", "-vn", "-map_metadata", "-1", "-map_chapters", "-1"]


def _run(work: Path, *args, log=False) -> bytes:
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-xerror", "-n",
           "-loglevel", "info" if log else "error", *args]
    try:
        result = subprocess.run(cmd, cwd=work, capture_output=True)
    except FileNotFoundError as exc:
        raise RuntimeError("Install FFmpeg and add it to PATH.") from exc
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace").strip()[-1000:] or "FFmpeg failed.")
    return result.stderr if log else result.stdout


def _measure(work: Path, path: Path, target: str, *, raw: bool) -> dict:
    log = _run(work, *(_RAW if raw else []), "-i", path, "-af", target + ":print_format=json",
               "-f", "null", "-", log=True)
    start, end = log.rfind(b"{"), log.rfind(b"}")
    if not 0 <= start < end:
        raise RuntimeError("FFmpeg did not report loudness measurements.")
    return json.loads(log[start:end + 1])


def _normalize(work: Path, path: Path, target: str) -> list[str]:
    stats = _measure(work, path, target, raw=True)
    values = {
        "measured_I": stats["input_i"], "measured_LRA": stats["input_lra"],
        "measured_TP": stats["input_tp"], "measured_thresh": stats["input_thresh"],
        "offset": stats["target_offset"],
    }
    if not all(math.isfinite(float(v)) for v in values.values()):
        return []  # silence or too short for integrated loudness
    options = ":".join(f"{name}={value}" for name, value in values.items())
    return ["-af", f"{target}:{options}:linear=true"]


def _verify(path: Path, expected: int) -> int:
    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (RATE, 1, 2):
            raise RuntimeError("Expected a 44.1 kHz mono 16-bit WAV.")
        frames = wav.getnframes()
        if not frames or abs(frames - expected) > RATE // 100:
            raise RuntimeError("Unexpected WAV duration.")
        silence = bytes(2 * PAD)
        if wav.readframes(PAD) != silence or wav.readframes(1) == b"\0\0":
            raise RuntimeError("Incorrect opening silence.")
        wav.setpos(frames - PAD - 1)
        if wav.readframes(1) == b"\0\0" or wav.readframes(PAD) != silence:
            raise RuntimeError("Incorrect closing silence.")
    return frames


def _time(seconds: float) -> str:
    minutes, ms = divmod(round(seconds * 1000), 60_000)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{ms / 1000:06.3f}"


@dataclass(frozen=True)
class AudioResult:
    output_file: Path
    original_duration: float
    processed_duration: float
    silence_removed: float
    pauses_shortened: int
    loudness_lufs: float | None
    review_suggestions: tuple[str, ...]
    notes: tuple[str, ...]

    def summary(self) -> str:
        lines = [
            f"Saved {self.output_file}",
            f"44.1 kHz mono 16-bit PCM   {_time(self.original_duration)} -> {_time(self.processed_duration)}",
            f"Shortened {self.pauses_shortened} pause(s), removed {self.silence_removed:.2f} s.",
            *self.notes,
        ]
        if self.loudness_lufs is not None:
            lines.append(f"Measured output loudness {self.loudness_lufs:.2f} LUFS.")
        if self.review_suggestions:
            lines.extend(["Check these times in the cleaned WAV", *self.review_suggestions])
        return "\n".join(lines)


@dataclass
class TLAudio:
    input_file: str | Path
    output_file: str | Path | None = None
    noise_reduction: bool = True
    normalization: bool = True
    max_silence: float = 2.0
    target_lufs: float = -22.0
    remove_mouth_clicks: bool = True
    intro_end: float | None = None

    def process(self, *, progress: Callable[[int, str], None] | None = None) -> AudioResult:
        """Process one file. Optional progress reports completed stages and current work."""
        source = Path(self.input_file).expanduser().absolute()
        if not source.is_file() or source.suffix.lower() not in {".wav", ".mp3"}:
            raise ValueError(f"Choose an existing WAV or MP3 file: {source}")
        output = source if source.suffix.lower() == ".wav" else source.with_suffix(".wav")
        if self.output_file is not None:
            output = Path(self.output_file).expanduser().absolute()
        if output.suffix.lower() != ".wav":
            raise ValueError("The output must have a .wav extension.")
        if not 0.1 <= self.max_silence <= 2:
            raise ValueError("max_silence must be between 0.1 and 2 seconds.")
        if not -70 <= self.target_lufs <= -5:
            raise ValueError("target_lufs must be between -70 and -5.")
        if self.intro_end is not None and (not math.isfinite(self.intro_end) or self.intro_end < 0):
            raise ValueError("--intro-end must be a non-negative number of seconds.")
        with TemporaryDirectory(dir=output.parent, prefix=".talklib-") as folder:
            result = self._process(source, output, Path(folder), progress or (lambda *_: None))
        if source.suffix.lower() == ".mp3":
            try:
                source.unlink()
            except OSError as exc:
                raise RuntimeError(
                    f"Saved {output}, but could not remove the source MP3 {source}: {exc}"
                ) from exc
        return result

    def _process(self, source: Path, output: Path, work: Path,
                 progress: Callable[[int, str], None]) -> AudioResult:
        notes, hints, filters = [], [], []
        split = self.intro_end
        if split is None:
            progress(0, "Checking for intro music")
            opening = _run(work, "-i", source, *_AUDIO, "-t", str(SCAN_SECONDS),
                           "-ar", "16000", "-ac", "1", "-f", _FLOAT, "pipe:1")
            split, number = find_intro(opening)
            del opening
        seek = ["-ss", str(split)] if split else []
        lead = work / "intro.pcm"
        if split:
            _run(work, "-i", source, *_AUDIO, "-t", str(split), *_RAW, lead)
            label = f"{number} bumper(s)" if self.intro_end is None else "opening"
            notes.append(f"Preserved {label} through {_time(split)} in source.")
        progress(0, "Reducing background noise" if self.noise_reduction else "Decoding audio")
        if self.noise_reduction:
            profile = _run(work, *seek, "-i", source, *_AUDIO, "-t", "60", "-ar", str(PROFILE_RATE),
                           "-ac", "1", "-f", _FLOAT, "pipe:1")
            filters = noise_filters(profile)
            for item in filters:
                if item.startswith("bandreject"):
                    frequency = item.removeprefix("bandreject=f=").split(":")[0]
                    notes.append(f"Reduced steady hum at {frequency} Hz.")
                elif item.startswith("afftdn"):
                    notes.append(f"Applied {NOISE_REDUCTION_DB:g} dB noise reduction setting and a gentle noise gate.")

        raw = work / "decoded.pcm"
        chain = ["aformat=sample_fmts=flt:sample_rates=44100:channel_layouts=mono",
                 *filters]
        _run(work, *seek, "-i", source, *_AUDIO, "-af", ",".join(chain), *_RAW, raw)
        count = raw.stat().st_size // WIDTH
        if split and not count:
            raise ValueError("No audio after --intro-end. Choose a time before the reading.")
        def read_window(left, length, path=raw):
            return _run(work, *_RAW, "-ss", str(left / RATE), "-i", path,
                        "-t", str(length / RATE), "-ar", "16000", "-f", _FLOAT, "pipe:1")

        progress(1, "Finding first and last words")
        start, end = speech_bounds(count, read_window)
        notes.append(f"Speech detected from {_time(split + start / RATE)} to {_time(split + end / RATE)} in source.")
        clicks, review = [], []
        progress(2, "Removing mouth clicks" if self.remove_mouth_clicks else "Trimming ends")
        if self.remove_mouth_clicks:
            clicks, review = mouth_cuts(count, read_window, start, end)
            notes.append(f"Cut {len(clicks)} isolated click group(s) between words.")
        speech = shorten(raw, clicks, start, end)
        if speech != raw:
            raw.unlink()

        # Measure on the joined waveform. Clicks and breaths can split a
        # single long pause into several short ones on the original timeline.
        progress(3, "Checking speech pauses")
        length = speech.stat().st_size // WIDTH
        _run(work, *_RAW, "-i", speech, "-af", LEVEL_FILTER, "-f", "null", "-")
        windows = list(scan_windows(length, lambda a, n: read_window(a, n, speech)))
        gaps = pauses(work / "levels.txt", length, round(self.max_silence * RATE), windows)
        cuts = [g.cut() for g in gaps]
        markers = [(g.start, f"Check transition at shortened {g.length / RATE:.1f} s pause.")
                   for g in gaps if g.length >= 8 * RATE]
        for pos in review:
            pos = pos - start - sum(c.removed for c in clicks if c.start + c.removed <= pos)
            if not any(c.start <= pos < c.start + c.removed for c in cuts):
                markers.append((pos, "Possible click near speech. Left intact."))
        edited = shorten(speech, cuts, 0, length)
        if edited != speech:
            speech.unlink()
        prefix = intro_pauses = intro_removed = 0
        if split:
            edited, prefix, intro_pauses, intro_removed = prepend(
                lead, edited, start, round(self.max_silence * RATE))
        for pos, message in sorted(markers):
            offset = sum(c.removed for c in cuts if c.start + c.removed <= pos)
            hints.append(f"{_time((PAD + prefix + pos - offset) / RATE)}  {message}")
        expected = prefix + length - sum(c.removed for c in cuts) + 2 * PAD
        if expected * 2 >= 2**32 - 65536:
            raise ValueError("Recording exceeds the standard WAV size limit. Use a shorter recording.")

        target = f"loudnorm=I={self.target_lufs}:TP=-2:LRA=7"
        if self.normalization:
            progress(4, "Measuring loudness")
        norm = _normalize(work, edited, target) if self.normalization else []
        if self.normalization and not norm:
            notes.append("No measurable loudness. Skipped normalization.")
        progress(5, "Normalizing audio" if norm else "Rendering audio")
        ready = work / "ready.wav"
        rendered = work / "rendered.s16"
        _run(work, *_RAW, "-i", edited, *norm, "-ac", "1", "-ar", str(RATE),
             "-c:a", "pcm_s16le", "-f", "s16le", rendered)
        edited.unlink()
        finish(rendered, ready)
        progress(6, "Verifying output")
        frames = _verify(ready, expected)
        measured = None
        if norm:
            measured = float(_measure(work, ready, target, raw=False)["input_i"])
            if not math.isfinite(measured):
                raise RuntimeError("Could not verify output loudness.")
            if abs(measured - self.target_lufs) > 0.5:
                notes.append(f"Check loudness. Output is more than 0.5 LU from {self.target_lufs:g} LUFS.")
        # The workspace is on the destination filesystem. Replace in one step
        # after all checks so a failed render never truncates the original.
        progress(7, "Saving WAV")
        ready.replace(output)
        silence_removed = (intro_removed + sum(g.removed for g in gaps)) / RATE
        return AudioResult(output, split + count / RATE, frames / RATE, silence_removed,
                           intro_pauses + len(gaps), measured, tuple(hints), tuple(notes))
