"""Compare shared single-packet gaps with same-take controls two encoder frames away."""
from collections import Counter

from fixture_cadence import PACKET, RATE, TRACKS, summarize, verify_rejections
from full_hd_one_packet_report import verify_counts


def contrast(center, before, after):
    """Require strict separation from both controls, even under sampling uncertainty."""
    for low, high in (center, before, after):
        if (any(type(v) is not int or v < 0 for v in (low, high) if v is not None)
                or None not in (low, high) and low > high):
            raise ValueError("invalid counter interval")
    (lo, hi), (a, b), (c, d) = center, before, after
    if None not in (lo, b, d) and lo > max(b, d):
        return "higher"
    if None not in (hi, a, c) and hi < min(a, c):
        return "lower"
    if None in (lo, hi, a, b, c, d):
        return "unknown"
    return "equal" if lo == hi == a == b == c == d else "unresolved"


def distance(ns, periods):
    # Subtracting two timestamps rounded separately can lose up to one tick.
    return type(ns) is int and abs(ns*RATE-periods*PACKET*10**9) < 10**9


def measure(entry, fps):
    phase = entry["encoder_phase"]
    shift = phase["shift"]
    center = phase["gap"]
    if (type(shift) is not int or shift*PACKET*fps != 2*RATE or entry["frames"] != PACKET
            or center["offset_ns"] != entry["offset_ns"] or center["workers"] != entry["whole"]):
        raise ValueError("phase and paired gap disagree")
    metrics = dict(encoder=[], capture=[], server=[])
    for key, steps in (("gap", 0), ("before", -shift), ("after", shift)):
        row = phase[key]
        if row is not None and (type(row["offset_ns"]) is not int or row["offset_ns"] < 0
                                or not distance(row["span_ns"], 2)
                                or not distance(row["offset_ns"]-center["offset_ns"], steps)):
            raise ValueError("unexpected phase spacing")
        encoder = row["encoder"] if row else None
        workers = row["workers"] if row else None
        metrics["encoder"].append([encoder["inner_ns"], encoder["outer_ns"]] if encoder else [None, None])
        for name in ("capture", "server"):
            metrics[name].append(workers[name]["wait_ns"] if workers else [None, None])
    verdicts = {k: contrast(*v) for k, v in metrics.items()}
    return dict(start=entry["start"], both_controls=all(phase[k] is not None for k in ("before", "after")),
                change=verdicts, limits_ns=metrics)


def wait_charges(entry, workers, waits):
    """Bound counter charges outside the driver interval, never add the two routes."""
    from full_hd_empty_schedule import read_boundaries

    phase = entry["encoder_phase"]["gap"]
    whole = entry["whole"]
    high = whole["capture"]["wait_ns"][1] if whole else None
    charges = {}
    for name, measured in zip(TRACKS, waits, strict=True):
        if measured is not None and (type(measured) is not int or measured < 0):
            raise ValueError("invalid input wait")
        outside = None if None in (measured, high) else max(0, measured-high)
        packet = workers["packets"][name][entry["indices"][name]]
        edges = read_boundaries(packet, phase["span_ns"], measured, whole)
        later = edges["after_driver_min_ns"] if edges else None
        charges[name] = dict(outside_min_ns=outside, after_min_ns=later)
    return charges


def charge_counts(rows):
    """Count matched gaps, keeping unknown and zero lower bounds distinct."""
    result = {}
    for field in ("outside_min_ns", "after_min_ns"):
        pairs = [[row["charges"][name][field] for name in TRACKS] for row in rows]
        counts = {}
        for i, name in enumerate(TRACKS):
            values = [p[i] for p in pairs]
            counts[name] = dict(unknown=values.count(None), zero_bound=values.count(0),
                                positive=sum(v is not None and v > 0 for v in values))
        # Both routes can read one thread's counter. Count coincidences once.
        counts["both_positive"] = sum(all(v is not None and v > 0 for v in pair) for pair in pairs)
        result[field] = counts
    return result


def review(take):
    fps = take["extra_encoder_fps"]
    if (type(fps) is not int or fps not in (25, 30) or not take["extra_encoder"]
            or take["encoder_activity"]["phase_ns"] != round(2*10**9/fps)
            or take["paired_workers"]["sampler"]["delay_us"] not in (100, 1000)):
        raise ValueError("need paired workers and matching encoder activity")
    events = summarize(take)["rows"]
    rejected = [verify_rejections(take, name) for name in TRACKS]
    windows = {row["start"]: row for row in take["one_packet"]}
    if len(windows) != len(take["one_packet"]):
        raise ValueError("duplicate paired window")
    rows = []
    for event in events:
        entry = windows.get(event["start"])
        if entry is None or not entry["matched"]:
            continue
        gaps = {}
        for name in TRACKS:
            i = entry["indices"][name]
            track = take["cycles"][name]
            if type(i) is not int or not 0 <= i < len(track["gaps"]):
                raise ValueError("invalid paired gap index")
            g = gaps[name] = track["gaps"][i]
            if g["start"] != entry["start"] or g["returning"] != event["returning"]:
                raise ValueError("paired gap moved")
        verify_counts(take, entry, gaps)
        row = measure(entry, fps)
        row.update(xruns=event["xruns"], return_wait_ns=event["waits_ns"],
                   charges=wait_charges(entry, take["paired_workers"], event["waits_ns"]))
        rows.append(row)
    counts = {k: dict(Counter(row["change"][k] for row in rows)) for k in ("encoder", "capture", "server")}
    return dict(fps=fps, shared=len(events), matched=len(rows), both_controls=sum(r["both_controls"] for r in rows),
                nearby_rejections=rejected, changes=counts, charge_counts=charge_counts(rows), rows=rows)


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="one locked labelled Full HD capture report")
    args = parser.parse_args()
    try:
        result = review(json.loads(args.file.read_text()))
    except (KeyError, AttributeError, TypeError, IndexError, ValueError, OSError):
        parser.error("invalid or incomplete paired encoder observation")
    print(json.dumps(result, indent=2))
