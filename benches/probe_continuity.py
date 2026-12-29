"""Reconcile fixed dual-input clock coverage with missing and shared mix frames."""
import re


def summarize(output, seconds):
    def numbers(pattern):
        rows = re.findall("^" + pattern, output, re.M)
        if len(rows) != 1:
            raise ValueError("expected one row for " + pattern.split(":")[0])
        return tuple(map(int, rows[0] if isinstance(rows[0], tuple) else [rows[0]]))

    expected = seconds * 48000
    shared, = numbers(r"Both inputs missing: (\d+) stereo frames$")
    data = dict(expected=expected, shared=shared)
    either = -shared
    for name in ("system", "microphone"):
        covered, missing = numbers(rf"{name}: (\d+)/{expected} aligned frames, missing (\d+),")
        runs, longest = numbers(rf"{name}: .*missing runs (\d+), longest (\d+) frames$")
        loss = numbers(rf"{name} missing frames: expired (\d+), holes (\d+), underrun (\d+)$")
        packets, jumps, widest = numbers(rf"{name} input: (\d+) packets, forward gaps (\d+), widest (\d+) frames,")
        raw, rejected = numbers(rf"{name} packet sizes: (\d+) raw frames, (\d+) rejected frames,")
        accepted, measured, interrupted, pending = numbers(
            rf"{name} clock coverage: (\d+) accepted frames, (\d+) measured, (\d+) interrupted, (\d+) pending$")
        if (sum(loss) != missing or covered + missing != expected or shared > missing
                or longest > missing or bool(missing) != bool(runs) or not covered or not packets
                or accepted != measured + interrupted + pending or accepted + rejected != raw):
            raise ValueError(f"inconsistent {name} counters")
        clock = None
        if measured:
            pattern = (rf"^{name} clock: (\d+) windows, (\d+) input frames over (\d+) ticks, "
                       r"mean ([+-]\d+\.\d+) ppm, min ([+-]\d+\.\d+) ppm, max ([+-]\d+\.\d+) ppm, "
                       r"outside correction limit (\d+)$")
            (windows, frames, ticks, mean, low, high, outside), = re.findall(pattern, output, re.M)
            if int(frames) != measured or not int(ticks) or not 0 <= int(outside) <= int(windows):
                raise ValueError("inconsistent clock windows")
            clock = dict(windows=int(windows), ticks=int(ticks), mean_ppm=float(mean),
                         min_ppm=float(low), max_ppm=float(high), outside=int(outside))
        elif output.splitlines().count(f"{name} clock: unavailable") != 1:
            raise ValueError("unexpected clock estimate")
        data[name] = dict(missing=missing, expired=loss[0], holes=loss[1], underrun=loss[2],
                          runs=runs, longest=longest, packets=packets, jumps=jumps, widest=widest,
                          raw=raw, rejected=rejected, measured=measured, interrupted=interrupted,
                          pending=pending, clock=clock)
        either += missing
    if either > expected:
        raise ValueError("inconsistent intersection")
    data.update(either=either, continuous=either == 0)
    return data
