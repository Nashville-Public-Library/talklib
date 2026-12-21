"""Conservative estimates from a short 2 kHz mono analysis copy."""
import math
from array import array

PROFILE_RATE = 2000
NOISE_REDUCTION_DB = 11.7
_TONES = (50, 60, 100, 120, 150, 180, 200, 240)


def _power(samples, hz):
    """Goertzel power in one frequency bin for a one-second window."""
    coeff = 2 * math.cos(2 * math.pi * hz / PROFILE_RATE)
    a = b = 0.0
    for x in samples:
        a, b = x + coeff * a - b, a
    return 2 * (a * a + b * b - coeff * a * b) / PROFILE_RATE**2


def noise_filters(profile: bytes) -> list[str]:
    """Require persistent narrow tones, or a measurable floor well below speech."""
    samples = array("f", profile)
    seconds = len(samples) // PROFILE_RATE
    if not samples:
        return []

    hits = dict.fromkeys(_TONES, 0)
    for start in range(0, seconds * PROFILE_RATE, PROFILE_RATE):
        window = samples[start:start + PROFILE_RATE]
        for hz in hits:
            power = _power(window, hz)
            if power > 1e-7 and power > 16 * max(_power(window, hz - 6), _power(window, hz + 6)):
                hits[hz] += 1
    filters = [
        f"bandreject=f={hz}:width_type=h:width=3"
        for hz, count in hits.items() if seconds >= 4 and count >= 0.7 * seconds
    ]

    step = PROFILE_RATE // 20
    powers = sorted(sum(x*x for x in samples[i:i + step]) / step
                    for i in range(0, len(samples), step))
    floor = 10 * math.log10(max(powers[len(powers) // 10], 1e-12))
    voice = 10 * math.log10(max(powers[95 * len(powers) // 100], 1e-12))
    # Use the quieter windows, but keep both thresholds below the voice.
    # Filtering hum must not disable broadband noise reduction.
    # Leave more low-level treble in speech. Let the gate do more of the
    # work between words instead of suppressing quiet harmonics throughout.
    nf = max(-76, min(-44, voice - 25, floor + 4))
    gate = 10 ** (max(-75, min(-42, voice - 24, floor + 9)) / 20)
    filters += [
        "highpass=f=55", "apad=pad_len=1102",
        f"afftdn=nr={NOISE_REDUCTION_DB:g}:nf={nf:.1f}:gs=5",
        # Compensate afftdn's two 551-sample hops at 44.1 kHz.
        "atrim=start_sample=1102", "asetpts=PTS-STARTPTS",
        f"agate=threshold={gate:.2g}:range=0.28:ratio=2.25:attack=3:release=135",
    ]
    return filters
