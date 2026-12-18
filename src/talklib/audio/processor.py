"""Single-file processing with a private workspace and verified WAV replacement."""
import json
import math
import subprocess
import sys
import wave
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .noise import PROFILE_RATE, noise_filters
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
        wav.setpos(frames - 1)
        if len(wav.readframes(1)) != 2:
            raise RuntimeError("Incomplete WAV file.")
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

    def process(self) -> AudioResult:
        """Replace WAVs in place. Remove MP3 inputs after publishing their WAV."""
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
        with TemporaryDirectory(dir=output.parent, prefix=".talklib-") as folder:
            result = self._process(source, output, Path(folder))
        if source.suffix.lower() == ".mp3":
            try:
                source.unlink()
            except OSError as exc:
                raise RuntimeError(
                    f"Saved {output}, but could not remove the source MP3 {source}: {exc}"
                ) from exc
        return result

    def _process(self, source: Path, output: Path, work: Path) -> AudioResult:
        notes, hints, filters = [], [], []
        if self.noise_reduction:
            profile = _run(work, "-i", source, *_AUDIO, "-t", "60", "-ar", str(PROFILE_RATE),
                           "-ac", "1", "-f", _FLOAT, "pipe:1")
            filters = noise_filters(profile)
            for item in filters:
                if item.startswith("bandreject"):
                    frequency = item.removeprefix("bandreject=f=").split(":")[0]
                    notes.append(f"Reduced steady hum at {frequency} Hz.")
                elif item.startswith("afftdn"):
                    notes.append("Applied light background noise reduction.")

        raw = work / "decoded.pcm"
        chain = ["aformat=sample_fmts=flt:sample_rates=44100:channel_layouts=mono",
                 *filters, LEVEL_FILTER]
        _run(work, "-i", source, *_AUDIO, "-af", ",".join(chain), *_RAW, raw)
        count = raw.stat().st_size // WIDTH
        gaps = pauses(work / "levels.txt", count, round(self.max_silence * RATE))
        removed = 0
        for gap in gaps:
            if gap.length >= 8 * RATE:
                at = _time((gap.start - removed) / RATE)
                hints.append(f"{at}  Check transition at shortened {gap.length / RATE:.1f} s pause.")
            removed += gap.removed
        edited = shorten(raw, gaps)
        if edited != raw:
            raw.unlink()
        if (count - removed) * 2 >= 2**32 - 65536:
            raise ValueError("Recording exceeds the standard WAV size limit. Use a shorter recording.")

        target = f"loudnorm=I={self.target_lufs}:TP=-2:LRA=7"
        norm = _normalize(work, edited, target) if self.normalization else []
        if self.normalization and not norm:
            notes.append("No measurable loudness. Skipped normalization.")
        ready = work / "ready.wav"
        _run(work, *_RAW, "-i", edited, *norm, "-ac", "1", "-ar", str(RATE),
             "-c:a", "pcm_s16le", ready)
        frames = _verify(ready, count - removed)
        measured = None
        if norm:
            measured = float(_measure(work, ready, target, raw=False)["input_i"])
            if not math.isfinite(measured):
                raise RuntimeError("Could not verify output loudness.")
            if abs(measured - self.target_lufs) > 0.5:
                notes.append(f"Check loudness. Output is more than 0.5 LU from {self.target_lufs:g} LUFS.")
        # The workspace is on the destination filesystem. Replace in one step
        # after all checks so a failed render never truncates the original.
        ready.replace(output)
        return AudioResult(output, count / RATE, frames / RATE, removed / RATE, len(gaps),
                           measured, tuple(hints), tuple(notes))
