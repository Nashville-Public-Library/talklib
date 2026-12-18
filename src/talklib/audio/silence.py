"""Find quiet runs in fixed 10 ms frames. All cut positions use sample indices."""
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

RATE = 44_100
FRAME = RATE // 100
WIDTH = 4  # native float PCM working file
LEVEL_FILTER = (
    f"asetnsamples=n={FRAME}:p=0,"
    "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=Peak_level,"
    "ametadata=mode=print:key=lavfi.astats.Overall.Peak_level:file=levels.txt"
)


@dataclass(frozen=True)
class Cut:
    start: int
    removed: int


@dataclass(frozen=True)
class Pause:
    start: int
    length: int
    removed: int

    def cut(self):
        return Cut(self.start + (self.length - self.removed) // 2 - FRAME, self.removed)


def _speech_gaps(windows, limit):
    """Find breaks between spoken passages even when the room is audible."""
    previous = None
    for i, w in enumerate(windows):
        if w.speech < .5:
            continue
        # Ignore an isolated low-confidence blip in otherwise continuous room tone.
        if (w.speech < .75 and 0 < i < len(windows)-1
                and max(windows[i-1].speech, windows[i+1].speech) < .5):
            continue
        if previous is not None and i > previous + 1:
            # Classifier confidence often trails the end of a word. Include
            # up to four low-energy frames of that tail in the measurement.
            left = previous + 1
            while left > max(0, previous - 3) and windows[left-1].rms < -45:
                left -= 1
            start = round(left * .032 * RATE)
            end = round(i * .032 * RATE)
            if end - start > limit:
                yield start, end
        previous = i


def pauses(levels: Path, count: int, limit: int, windows) -> list[Pause]:
    with levels.open("rb") as stream:
        peaks = [float(line.split(b"=")[1]) for line in stream if line.startswith(b"lavfi.")]
    if not count or len(peaks) != (count + FRAME - 1) // FRAME:
        raise ValueError("Missing audio or incomplete level measurements.")

    ordered = sorted(peaks)
    floor, voice = ordered[len(peaks) // 10], ordered[len(peaks) * 95 // 100]
    # Use peaks to protect word edges. Never treat normal speech levels as quiet.
    threshold = min(-42, max(-65, floor + 7))
    if voice != float("-inf"):
        threshold = min(threshold, voice - 20)

    spans = []
    first = 0
    for index in range(len(peaks) + 1):
        if index < len(peaks) and peaks[index] <= threshold:
            continue
        end = min(count, index * FRAME)
        if end - first > limit and first > 0 and end < count:
            spans.append((first, end, limit))
        first = end + FRAME

    # Allow one 32 ms analysis frame at each edge for timing uncertainty.
    # Merge overlaps before cutting so a quiet speech break is only edited once.
    target = limit - min(round(.064 * RATE), limit // 10)
    spans.extend((a, b, target) for a, b in _speech_gaps(windows, limit)
                 if 0 < a < b < count)
    merged = []
    for a, b, keep in sorted(spans):
        if merged and a < merged[-1][1]:
            left, right, old_keep = merged.pop()
            a, b, keep = left, max(b, right), min(keep, old_keep)
        merged.append((a, b, keep))
    return [Pause(a, b - a, b - a - keep) for a, b, keep in merged]


def _copy_until(source: BinaryIO, dest: BinaryIO, end: int):
    remaining = end * WIDTH - source.tell()
    while remaining > 0:
        chunk = source.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise ValueError("Incomplete working audio.")
        dest.write(chunk)
        remaining -= len(chunk)


def shorten(path: Path, cuts: list[Cut], start: int, end: int) -> Path:
    if not cuts and start == 0 and end * WIDTH == path.stat().st_size:
        return path
    edited = path.with_suffix(".cut.pcm")
    with path.open("rb") as source, edited.open("xb") as dest:
        source.seek(start * WIDTH)
        for edit in cuts:
            # Both sides of the splice are inside the quiet run. The 10 ms
            # overlap is included in the number of samples being removed.
            cut = edit.start
            if cut * WIDTH < source.tell() or cut + edit.removed + FRAME > end:
                raise ValueError("Conflicting audio cuts. Source left unchanged.")
            _copy_until(source, dest, cut)
            left = array("f", source.read(FRAME * WIDTH))
            source.seek((cut + edit.removed) * WIDTH)
            right = array("f", source.read(FRAME * WIDTH))
            for i in range(FRAME):
                left[i] += (right[i] - left[i]) * (i / (FRAME - 1))
            dest.write(left.tobytes())
        _copy_until(source, dest, end)
    return edited
