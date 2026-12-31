"""Compare known tones on the decoded mix clock before and after packet size changes."""
from cmath import exp, phase
from math import isfinite, tau

from recording_content import LEAD_IN, MARKER_LIMIT

# Both test tones complete an integer number of periods in 50 ms.
RATE = 48000
WINDOW = RATE // 20
OFFSETS = (-3, -2, 1, 2)
BINS = {name: tuple(exp(-1j * tau * hz * i / RATE) for i in range(WINDOW))
        for name, hz in (("system", 660), ("microphone", 440))}


def measure(pcm, origin, frames, source, losses):
    """Return signed cycles modulo one turn. Omit comparisons with contaminated references."""
    starts = [origin + n * WINDOW for n in OFFSETS]
    if (starts[0] < 0 or starts[-1] + WINDOW > frames or len(pcm) % 2
            or len(pcm) // 2 < LEAD_IN + frames):
        raise ValueError("incomplete phase references")
    overlaps = [any(row["start"] < start + WINDOW and start < row["start"] + row["frames"]
                    for row in losses) for start in starts]
    channels = []
    for channel in (0, 1):
        vectors = []
        for start in starts:
            pos = 2 * (LEAD_IN + start) + channel
            samples = pcm[pos:pos + 2 * WINDOW:2]
            vectors.append(sum(x * w for x, w in zip(samples, BINS[source], strict=True)) * (2 / WINDOW))
        levels = [abs(z) for z in vectors]
        if not all(map(isfinite, levels)):
            raise ValueError("nonfinite tone reference")
        shifts = [round(phase(b * a.conjugate()) / tau, 6) if not (overlaps[i] or overlaps[i+1])
                  and min(levels[i:i+2]) >= MARKER_LIMIT else None
                  for i, (a, b) in enumerate(zip(vectors, vectors[1:]))]
        channels.append(dict(levels=[round(v, 6) for v in levels], cycles=shifts))
    return dict(origin=origin, overlaps=overlaps, channels=channels)


def compare(report, pcm, tracks, frames):
    """Use nominal times only in the unchanged-period control."""
    for source in BINS:
        changes = [b["start"] for b in report[source]["boundaries"] if not b.get("startup")]
        if len(set(report["switch"])) == 1:
            if changes:
                raise ValueError("unexpected packet change in steady control")
            changes = [15 * RATE, 45 * RATE]
        if len(changes) != 2:
            raise ValueError("expected a pair of transitions")
        report[source]["phase"] = [measure(pcm, start, frames, source, tracks[source]["losses"])
                                   for start in changes]
