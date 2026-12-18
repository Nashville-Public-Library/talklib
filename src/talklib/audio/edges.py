"""Locate narration at each edge and put exact digital silence outside it."""
import math
import sys
import wave
from array import array
from pathlib import Path

from .silence import RATE

PAD = RATE // 2
_VAD_RATE = 16000
_HOP = 512  # 32 ms
_WINDOW = 30 * RATE


def _edge(audio: bytes, tail: bool) -> int | None:
    """Return a sample offset in the 16 kHz analysis signal."""
    try:
        from silero_vad_lite import SileroVAD
    except ImportError as exc:
        raise RuntimeError("Install talklib[audio] to enable speech detection.") from exc

    vad = SileroVAD(_VAD_RATE)
    step = _HOP * 4
    probabilities = [
        vad.process(audio[i:i + step].ljust(step, b"\0"))
        for i in range(0, len(audio), step)
    ]
    # Require a sustained response rather than accepting a breath or a click.
    anchors = [i for i in range(len(probabilities) - 3)
               if min(probabilities[i:i + 4]) >= 0.55]
    if not anchors:
        return None
    index = anchors[-1] + 3 if tail else anchors[0]
    direction = 1 if tail else -1
    while 0 <= index + direction < len(probabilities) and probabilities[index + direction] >= 0.2:
        index += direction

    # VAD frames are coarse and the detector can lag the last syllable.
    # Locate the nearby rise / decay in 2 ms blocks of denoised audio.
    center = (index + int(tail)) * _HOP
    samples = array("f", audio)
    left = max(0, center - 3200)
    right = min(len(samples), center + 2400)
    positions = list(range(left, right, 32))
    levels = [10 * math.log10(1e-12 + sum(x*x for x in samples[p:p+32]) / 32)
              for p in positions]
    peak = max(levels)
    floor = sorted(levels)[len(levels) // 10]
    threshold = min(peak - 20, max(-62, floor + 9, peak - 36))
    # Walk outward from the local speech, stopping at a 16 ms quiet gap.
    active = [p for p, level in zip(positions, levels) if level > threshold]
    boundary = min(active, key=lambda p: abs(p - center))
    for p in active if tail else reversed(active):
        delta = direction * (p - boundary)
        if delta > 8 * 32:
            break
        if delta > 0:
            boundary = p
    return min(len(samples), boundary + 32) if tail else boundary


def speech_bounds(count: int, read_window) -> tuple[int, int]:
    """Scan in overlapping windows, retaining only one window in memory."""
    def locate(tail):
        for distance in range(0, count, _WINDOW - RATE):
            left = max(0, count - distance - _WINDOW) if tail else distance
            length = min(_WINDOW, count - left)
            edge = _edge(read_window(left, length), tail)
            if edge is not None:
                return min(count, left + round(edge * RATE / _VAD_RATE))
            if (tail and left == 0) or (not tail and left + length == count):
                break
        raise ValueError("Could not identify narration. Source left unchanged.")

    start, end = locate(False), locate(True)
    if end <= start:
        raise ValueError("Uncertain speech boundaries. Source left unchanged.")
    return start, end


def _fade(data: bytes, tail: bool) -> bytes:
    samples = array("h", data)
    if sys.byteorder != "little":
        samples.byteswap()
    if tail:
        samples.reverse()
    for i in range(len(samples)):
        samples[i] = round(samples[i] * (i + 1) / len(samples))
    first = next((i for i, sample in enumerate(samples) if sample), None)
    if first is None:
        raise ValueError("No audible signal at detected speech boundary. Source left unchanged.")
    samples = samples[first:]
    if tail:
        samples.reverse()
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def finish(pcm: Path, output: Path) -> None:
    """Fade 2 ms in and 25 ms out, then pad after all filtering/resampling."""
    size = pcm.stat().st_size
    attack, decay = 2 * round(RATE * .002), 2 * round(RATE * .025)
    if size < attack + decay:
        raise ValueError("Narration is too short to finish.")
    with pcm.open("rb") as source, wave.open(str(output), "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframesraw(bytes(PAD * 2))
        wav.writeframesraw(_fade(source.read(attack), False))
        remaining = size - attack - decay
        while remaining:
            block = source.read(min(remaining, 1024 * 1024))
            if not block:
                raise ValueError("Incomplete audio.")
            wav.writeframesraw(block)
            remaining -= len(block)
        wav.writeframesraw(_fade(source.read(decay), True))
        wav.writeframesraw(bytes(PAD * 2))
