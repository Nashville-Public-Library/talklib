"""Conservative estimates from a short 2 kHz mono analysis copy."""
import math
from array import array

PROFILE_RATE = 2000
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
    if seconds < 4:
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
        for hz, count in hits.items() if count >= 0.7 * seconds
    ]

    # A strong tonal floor is not evidence of broadband hiss.
    if not filters:
        step = PROFILE_RATE // 20
        powers = sorted(
            sum(x*x for x in samples[i:i + step]) / step
            for i in range(0, len(samples) - step + 1, step)
        )
        floor = 10 * math.log10(max(powers[len(powers) // 10], 1e-12))
        voice = 10 * math.log10(max(powers[95 * len(powers) // 100], 1e-12))
        if -66 <= floor <= -40 and voice - floor >= 20:
            # At 44.1 kHz afftdn delays audio by two 551-sample hops.
            # Flush the last syllable and remove the matching leading delay.
            filters += [
                "apad=pad_len=1102", f"afftdn=nr=6:nf={floor:.1f}:gs=5",
                "atrim=start_sample=1102", "asetpts=PTS-STARTPTS",
            ]
    return filters
