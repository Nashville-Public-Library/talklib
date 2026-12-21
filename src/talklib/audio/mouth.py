"""Remove isolated, impulsive mouth sounds by splicing between quiet frames."""
from array import array
from dataclasses import dataclass
import math
from statistics import median

from .silence import Cut, FRAME, RATE

# Silero consumes 32 ms of 16 kHz float PCM at a time.
_HOP = 512 * 4


@dataclass(frozen=True)
class Window:
    rms: float
    peak: float
    speech: float

    @property
    def impulse(self):
        return self.peak - self.rms >= 13 and self.peak >= -44


def scan_windows(count, read_window):
    try:
        from silero_vad_lite import SileroVAD
    except ImportError as exc:
        raise RuntimeError(f"Could not load talklib's speech detector: {exc}") from exc

    vad = SileroVAD(16000)
    # 64 seconds = 2000 frames. Preserve the detector's state across chunks.
    block = 64 * RATE
    for left in range(0, count, block):
        pcm = read_window(left, min(count - left, block))
        for pos in range(0, len(pcm) - _HOP + 1, _HOP):
            data = pcm[pos:pos + _HOP]
            samples = array("f", data)
            power = sum(x*x for x in samples) / len(samples)
            peak = max(max(samples), -min(samples))
            yield Window(10*math.log10(power + 1e-12), 20*math.log10(peak + 1e-6),
                         vad.process(data))


def _burst_end(windows, k, quiet):
    """A loud click can raise RMS above the speech threshold all by itself.

    Require a quiet lead-in, a sharp attack and a return to low energy
    before permitting a cut. A plosive followed by a vowel must stay intact.
    """
    first = windows[k]
    before = windows[k-4:k]
    if (first.speech > .35 or first.peak - first.rms < 15
            or first.peak - median(w.peak for w in before) < 17
            or any(w.speech >= .4 or w.rms > quiet for w in before)):
        return None

    # A click can straddle two analysis frames. A second one often follows
    # within 100 ms, sometimes with a quiet frame in between.
    last = k
    for j in range(k + 1, k + 4):
        w = windows[j]
        if w.speech >= .65 or (w.rms > quiet and not w.impulse):
            return None
        if w.impulse:
            last = j
    after = windows[last+1:last+4]
    if len(after) < 3 or any(w.rms > quiet or w.speech >= .65 for w in after):
        return None
    if min(w.rms for w in after) > quiet - 6:
        return None
    return last


def _paired_click_end(windows, k, quiet):
    """Catch softer ticks in a group, including clicks immediately before a breath."""
    # Multiple brief transients give stronger evidence than a single spike.
    # Require quiet before them, and a drop in level after them. An inhale
    # can score highly as speech, so protect its audio and cut only the ticks.
    first = windows[k]
    if first.peak < -50 or first.peak - first.rms < 13 or first.speech > .35:
        return None
    before = windows[k-4:k]
    if any(w.speech >= .4 or w.rms > quiet - 6 for w in before):
        return None
    group = windows[k:k+4]
    spikes = [i for i, w in enumerate(group) if w.peak >= -50 and w.peak - w.rms >= 13]
    if len(spikes) < 2:
        return None
    loudest = max(group[i].peak for i in spikes)
    if loudest < -42 or loudest - median(w.peak for w in before) < 17:
        return None
    last = k + spikes[-1]
    if any(w.speech > .8 or (w.rms > quiet and not w.impulse)
           for w in windows[k:last+1]):
        return None
    after = windows[last+1:last+4]
    if len(after) < 3 or after[0].rms > quiet - 7:
        return None
    if any(w.rms > quiet - 2 or w.speech >= .95 for w in after):
        return None
    return last


def _regions(windows):
    """Find short, prominent spikes flanked by quiet, non-speech audio."""
    if len(windows) < 16:
        return
    levels = sorted(w.rms for w in windows)
    quiet = min(-38, levels[int(.95 * len(levels))] - 16)
    protected = [
        w.rms > quiet or w.speech >= .85 or (w.speech >= .45 and not w.impulse)
        for w in windows
    ]
    i = 5
    while i < len(windows) - 5:
        w = windows[i]
        i += 1
        k = i - 1
        pair_end = _paired_click_end(windows, k, quiet)
        if pair_end is None and not w.impulse:
            continue
        background = median(v.peak for v in windows[k-4:k] + windows[k+1:k+5])
        burst_end = pair_end if pair_end is not None else _burst_end(windows, k, quiet)
        if burst_end is None and w.peak - background < 14:
            continue
        if burst_end is None and any(protected[k-4:k+5]):
            # Only suggest particularly sharp, isolated spikes near words.
            if w.peak - w.rms >= 18 and w.peak - background >= 23:
                yield k, None
            continue

        # Group neighbouring clicks. Leave at least 96 ms beside speech.
        last = k if burst_end is None else burst_end
        for j in range(last+1, min(last+7, len(windows)-4)):
            if protected[j] or any(protected[j+1:j+5]):
                break
            candidate = windows[j]
            # A soft final tick can trail a confirmed pair. Only extend
            # through quiet audio with no indication of a new word.
            trailing = (pair_end is not None and candidate.peak >= -54
                        and candidate.peak - candidate.rms >= 12
                        and candidate.speech < .15
                        and all(v.speech < .45 and v.rms < quiet - 9
                                for v in windows[pair_end+1:j+3]))
            if candidate.impulse or trailing:
                last = j
        left, right = k - 1, last + 2
        # Include an immediately attached inhale only if it returns to room
        # tone well before the next word. Never chase a sound into speech.
        floor = median(v.rms for v in windows[k-5:k])
        limit = min(-48, floor + 9)
        for j in range(right, min(last+26, len(windows)-3)):
            if any(protected[j:j+4]) or windows[j].speech > .3:
                break
            if j >= last + 5 and windows[j].rms <= limit and windows[j+1].rms <= limit:
                if sum(v.rms > limit for v in windows[right:j]) >= 3:
                    right = j
                break
        yield left, right
        i = right + 2


def mouth_cuts(count, read_window, start, end):
    cuts, review = [], []
    for first, last in _regions(list(scan_windows(count, read_window))):
        left = round(first * .032 * RATE)
        if last is None:
            if start < left < end:
                review.append(left)
            continue
        right = round(last * .032 * RATE)
        if start <= left - FRAME and right + FRAME <= end:
            # The crossfade uses only material outside [left, right).
            cuts.append(Cut(left - FRAME, right - left + FRAME))
    return cuts, review
