"""Identify produced openings before the speech-only passes."""
from array import array
from pathlib import Path
import shutil

from .mouth import scan_windows
from .silence import FRAME, RATE, WIDTH

SCAN_SECONDS = 120


def find_intro(audio: bytes) -> tuple[float, int]:
    """Return a split in the quiet break after one or two opening bumpers."""
    # 16 kHz mono float. Keep the VAD state across the 64 second read boundary.
    def read(left, length):
        a = round(left * 16000 / RATE)
        b = round((left + length) * 16000 / RATE)
        return audio[a*WIDTH:b*WIDTH]

    frames = list(scan_windows(round(len(audio) / WIDTH * RATE / 16000), read))
    return _detect(frames)


def _detect(frames):
    # Look for sustained, prominent non-speech at the head of each section.
    # This excludes short clicks, low room tone and most opening breaths.
    voiced = [i for i in range(len(frames) - 3)
              if all(w.speech >= .55 for w in frames[i:i+4])]
    if not voiced:
        return 0.0, 0
    split = count = 0
    cursor = 0
    while count < 2:
        voice = next((i for i in voiced if i >= cursor), None)
        if voice is None:
            break
        run = 0
        for i in range(cursor, voice):
            w = frames[i]
            run = run + 1 if w.rms > -36 and w.speech < .45 else 0
            if run >= 20:  # at least 640 ms
                break
        if run < 20:
            break
        # Split inside a quiet break, never at the first word over the music.
        # A music-only opening may finish before the first speech frame.
        quiet = 0
        for j in range(i + 1, len(frames)):
            quiet = quiet + 1 if frames[j].rms < -58 else 0
            if quiet >= 15:
                break
        if quiet < 15 or j >= voiced[-1]:
            # Music runs directly into narration. Preserve the musical lead.
            split = voice
            count += 1
            break
        split = j - quiet + 1 + quiet // 2
        count += 1
        cursor = j + 1
    return split * 32 / 1000, count


def prepend(intro: Path, body: Path, skipped: int, limit: int) -> tuple[Path, int, int, int]:
    """Copy the unfiltered opening, bounding only true silence between sections."""
    joined = intro.with_name("joined.pcm")
    pending = bytearray()
    quiet = shortened = removed = 0
    started = False
    with joined.open("xb") as out, intro.open("rb") as src:
        while block := src.read(FRAME * WIDTH):
            samples = array("f", block)
            if max(map(abs, samples)) < .0002:
                if started:
                    quiet += len(samples)
                    if len(pending) < limit * WIDTH:
                        pending.extend(block[:limit * WIDTH - len(pending)])
                continue
            if not started:
                # Discard only the leading silence. finish() adds the final pad.
                first = next(i for i, x in enumerate(samples) if abs(x) >= .0002)
                block = block[first * WIDTH:]
                started = True
            else:
                out.write(pending)
                if quiet > limit:
                    shortened += 1
                    removed += quiet - limit
            pending.clear()
            quiet = 0
            out.write(block)
        if not started:
            raise ValueError("No audible intro found. Check --intro-end.")
        # The speech trimmer skips the rest of the break after the split.
        # Restore its timing as silence, without putting breaths back in.
        out.write(pending)
        out.write(bytes(min(skipped, max(0, limit - quiet)) * WIDTH))
        if quiet + skipped > limit:
            shortened += 1
            removed += quiet + skipped - limit
        prefix = out.tell() // WIDTH
        with body.open("rb") as audio:
            shutil.copyfileobj(audio, out)
    body.unlink()
    intro.unlink()
    return joined, prefix, shortened, removed
