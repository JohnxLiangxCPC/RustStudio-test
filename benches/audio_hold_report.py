"""Compare confirmed test holds to packet boundaries and actual driver entry."""
import argparse
import json
from pathlib import Path

from full_hd_repeat_report import audit, count


def overlap(pause, tracks):
    """Compare 48 kHz packet *brackets*, not inferred mixer loss intervals."""
    span = count(pause["confirmed_ticks"])
    elapsed = count(pause["observed_ns"])
    requested = count(pause["requested_ms"])
    if (not 1 <= requested <= 100 or elapsed < requested*10**6
            or abs(span*10**9-elapsed*48000) >= 10**9):
        raise ValueError("invalid confirmed pause duration")
    result = {}
    for name in ("system", "microphone"):
        edges = pause["packet_offsets"][name]
        gaps = tracks[name]["gaps"]
        hits = result[name] = []
        for i, ((a, b), gap) in enumerate(zip(edges, gaps, strict=True)):
            if type(a) is not int or type(b) is not int or b+span-a != count(gap["driver_step"]) or b+span <= a:
                raise ValueError("packet boundaries and driver distance disagree")
            ticks = min(span, b+span)-max(0, a)
            if ticks > 0:
                hits.append(dict(index=i, ticks=ticks, gap_frames=count(gap["frames"])))
    return result


def relative_to_hold(pause, start, end):
    """Only label observations entirely clear of the stop and resume commands."""
    lower = count(pause["offset_ns"])
    upper = lower + count(pause["observed_ns"])
    sent = lower - count(pause["confirmation_ns"])
    resumed = upper + count(pause["resume_ns"])
    if sent < 0 or type(start) is not int or type(end) is not int or end < start:
        raise ValueError("invalid hold or observation boundaries")
    if end < sent:
        return "before_stop_request"
    if start >= resumed:
        return "after_resume"
    if lower <= start and end < upper:
        return "confirmed_hold"
    return "boundary"


def locate_reads(pause, paired, coverage):
    """Keep each edge intact even when it covers several recovery entries."""
    by_index = {r["index"]: r for group in paired["recovery_reads"] if group for r in group}
    for edge in coverage["edges"]:
        a, b = by_index[edge["left"]], by_index[edge["left"]+1]
        edge["location"] = relative_to_hold(pause, a["start_ns"], b["end_ns"])
    return coverage


def shared_flat(take, tracks, regions):
    """Count a shared mix position once, only with two flat counters and short waits."""
    from empty_mix import shared_parts
    from full_hd_empty_returns import packet_counter_range, waited_period

    broken = take.get("discontinuity", {})
    bounds = broken.get("uninterrupted", broken.get("unaligned", {})).get("gap_bounds")
    result = {}
    total = 0
    for loss in take["aac_losses"]:
        inputs = loss["inputs"]
        if len(inputs) != 2:
            continue
        total += loss["frames"]
        places = set()
        for name, indices in inputs.items():
            if len(indices) != 1:
                break
            i, = indices
            gap = tracks[name]["gaps"][i]
            bound = bounds[name][i] if bounds is not None else None
            if packet_counter_range(take, gap, bound) != [0, 0] or waited_period(gap) is not False:
                break
            places.add(regions[name][i])
        else:
            region = places.pop() if len(places) == 1 else "mixed"
            group = result.setdefault(region, dict(frames=0, empty={}))
            start = loss["start"]
            for kind, first, end in shared_parts(tracks, start, start+loss["frames"], inputs):
                group["frames"] += end-first
                group["empty"][kind] = group["empty"].get(kind, 0)+end-first
    if total != take["capture"]["both"]:
        raise ValueError("incomplete shared losses")
    return result


def loss_regions(take):
    """Group decoded losses by the driver bracket of their unique raw gap."""
    from full_hd_empty_returns import counter_coverage

    continuous = take["stage"] == "complete"
    if (not continuous and take["stage"] != "profile") or continuous == ("discontinuity" in take):
        raise ValueError("inconsistent profile state")
    tracks = take["cycles" if continuous else "packets"]
    modes = [m for m in ("player", "server") if "audio_"+m+"_pause" in take]
    if len(modes) > 1:
        raise ValueError("conflicting test pauses")
    names = ("system", "microphone")
    if not modes:
        regions = {n: ["control"]*len(tracks[n]["gaps"]) for n in names}
    else:
        pause = take["audio_"+modes[0]+"_pause"]
        hits = overlap(pause, tracks)
        stop = count(pause["confirmation_ns"])*48000
        resume = count(pause["resume_ns"])*48000
        regions = {}
        for name in names:
            touched = {h["index"] for h in hits[name]}
            rows = regions[name] = []
            for i, (a, b) in enumerate(pause["packet_offsets"][name]):
                # Positions are differences between independently rounded
                # 48 kHz ticks. Allow one tick at each command boundary.
                if i in touched:
                    rows.append("overlap")
                elif (b+pause["confirmed_ticks"]+1)*10**9 < -stop:
                    rows.append("before")
                elif (a-pause["confirmed_ticks"]-1)*10**9 > resume:
                    rows.append("after")
                else:
                    rows.append("boundary")
    return dict(continuous_clock=continuous, child=modes[0] if modes else None,
                frames=counter_coverage(take, tracks, regions=regions),
                shared_flat=shared_flat(take, tracks, regions))


def compare(take):
    continuous = take["stage"] == "complete"
    if continuous:
        if "discontinuity" in take:
            raise ValueError("conflicting profile state")
    else:
        audit(take)
    trace = take["driver_deadlines"]
    events = trace["timeline"]
    if len(events) != count(trace["recovery"]["flagged"]):
        raise ValueError("incomplete recovery timeline")
    result = dict(continuous_clock=continuous, recoveries=len(events))
    modes = [m for m in ("player", "server") if "audio_"+m+"_pause" in take]
    if len(modes) > 1 or ("server" in modes) != ("pause" in trace):
        raise ValueError("conflicting test pauses")
    if not modes:
        return result
    mode, = modes
    pause = take["audio_"+mode+"_pause"]
    gaps = overlap(pause, take["cycles" if continuous else "packets"])
    start = count(pause["offset_ns"])
    end = start+pause["observed_ns"]
    targets, ready, unknown = [], [], []
    for i, event in enumerate(events):
        t = count(event["offset_ns"])
        if start <= t < end:
            targets.append(i)
        if "ready_ns" not in event:
            unknown.append(i)
            continue
        delta = event["ready_ns"]
        if type(delta) is not int or not event["start_ns"] <= delta <= event["finish_ns"]:
            raise ValueError("inconsistent driver entry time")
        if start <= t+delta < end:
            ready.append(i)
    if "recovery_reads" in take.get("paired_workers", {}):
        from driver_service_report import analyze

        proof = analyze(take)
        result["read_coverage"] = locate_reads(pause, take["paired_workers"], proof["read_coverage"])
        result["repeat_windows"] = [
            dict(location=relative_to_hold(pause, w["offset_ns"], w["offset_ns"]+w["span_ns"]),
                 offset_ns=w["offset_ns"], overlap=w["overlap"], xruns=w["xruns"])
            for w in proof["windows"]]
    return dict(**result, child=mode, confirmed_ticks=pause["confirmed_ticks"], packet_brackets=gaps,
                targets_inside=targets, ready_inside=ready, ready_unknown=unknown)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--losses", action="store_true", help="partition decoded losses by packet brackets")
    args = parser.parse_args()
    try:
        analyze = loss_regions if args.losses else compare
        print(json.dumps([analyze(t) for t in json.loads(args.report.read_bytes())["takes"]], indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
