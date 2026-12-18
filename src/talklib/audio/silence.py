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
class Pause:
    start: int
    length: int
    removed: int


def pauses(levels: Path, count: int, limit: int) -> list[Pause]:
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

    gaps = []
    first = 0
    for index in range(len(peaks) + 1):
        if index < len(peaks) and peaks[index] <= threshold:
            continue
        end = min(count, index * FRAME)
        if end - first > limit:
            gaps.append(Pause(first, end - first, end - first - limit))
        first = end + FRAME
    return gaps


def _copy_until(source: BinaryIO, dest: BinaryIO, end: int):
    remaining = end * WIDTH - source.tell()
    while remaining > 0:
        chunk = source.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise ValueError("Incomplete working audio.")
        dest.write(chunk)
        remaining -= len(chunk)


def shorten(path: Path, gaps: list[Pause]) -> Path:
    if not gaps:
        return path
    edited = path.with_name("shortened.pcm")
    with path.open("rb") as source, edited.open("xb") as dest:
        for gap in gaps:
            # Both sides of the splice are inside the quiet run. The 10 ms
            # overlap is included in the number of samples being removed.
            cut = gap.start + (gap.length - gap.removed) // 2 - FRAME
            _copy_until(source, dest, cut)
            left = array("f", source.read(FRAME * WIDTH))
            source.seek((cut + gap.removed) * WIDTH)
            right = array("f", source.read(FRAME * WIDTH))
            for i in range(FRAME):
                left[i] += (right[i] - left[i]) * (i / (FRAME - 1))
            dest.write(left.tobytes())
        _copy_until(source, dest, path.stat().st_size // WIDTH)
    return edited
