"""Audit rejected captures without turning repeated driver stamps into a valid clock."""
import argparse
from collections import Counter
import json
from pathlib import Path

from full_hd_empty_schedule import bounds


NAMES = ("system", "microphone")


def count(n):
    if type(n) is not int or n < 0:
        raise ValueError("invalid observation count")
    return n


def overlap(take, window, name):
    index = window["exact"][name]
    partial = window["partial"][name]
    gaps = take["packets"][name]["gaps"]
    if (len(partial) != len(set(partial)) or any(count(i) >= len(gaps) for i in partial)):
        raise ValueError("invalid partial gap references")
    if index is None:
        return "partial" if partial else "none"
    if partial or count(index) >= len(gaps) or window["unique"] is not True:
        raise ValueError("invalid exact gap reference")
    gap = gaps[index]
    if not window["position"] == window["span"] == gap["driver_step"] == gap["prior_frames"] + gap["frames"]:
        raise ValueError("gap does not span the repeated clock window")
    return "exact"


def timer_windows(trace, data, sampled, pause):
    """Match driver requests by exact offset, keeping all failed clock edges."""
    clocks = count(trace["clocks"])
    repeated = count(trace["duplicate_rows"])
    missing = count(trace["timer_only"])
    if (count(trace["profiler_only"]) or clocks != data["observations"] or repeated != data["repeated_edges"]
            or count(trace["requests"]) != clocks-repeated+missing
            or len(trace["repeats"]) != count(trace["repeat_groups"]) or len(trace["absent"]) != missing):
        raise ValueError("incomplete driver timer coverage")
    evidence = {}
    for rows, absent in ((trace["absent"], True), (trace["repeats"], False)):
        prev = -1
        for row in rows:
            stamp = count(row["offset_ns"])
            copies = count(row["copies"])
            if (stamp <= prev or stamp in evidence or copies == 1 or (copies == 0) != absent
                    or type(row["log_minus_target_ns"]) is not int):
                raise ValueError("inconsistent driver timer detail")
            evidence[stamp] = row
            prev = stamp
    if sum(max(0, r["copies"]-1) for r in evidence.values()) != repeated:
        raise ValueError("unaccounted repeated driver times")
    result = []
    for w, timing in zip(data["repeat_details"], sampled, strict=True):
        start = t = w["offset_ns"]
        end = start+w["span_ns"]
        counts = Counter()
        for step in w["steps"]:
            t += step["elapsed_ns"]
            if step["duration"] != 128 or step["clock"] % 128:
                raise ValueError("expected short-period repeat evidence")
            if t < end:
                counts[t] += 1
        stamps = sorted(x for x in evidence if start < x < end)
        # Both endpoints are unique profiler times. Every interior target
        # must be either missing from the profiler or repeated there.
        if ({x: evidence[x]["copies"] for x in stamps if evidence[x]["copies"]} != counts
                or any(x in evidence for x in (start, end))
                or any(not 2666665 <= b-a <= 2666668 for a, b in zip([start]+stamps, stamps+[end]))):
            raise ValueError("timer requests do not bracket the repeated clocks")
        previous = 1
        late = []
        for i, x in enumerate(stamps):
            item = evidence[x]
            if count(item["previous_copies"]) != previous:
                raise ValueError("inconsistent previous clock count")
            previous = item["copies"]
            lag = item["log_minus_target_ns"]
            next_lag = item["next_log_minus_target_ns"]
            if type(next_lag) is not int or next_lag < lag or (i+1 < len(stamps) and
                    next_lag+x != evidence[stamps[i+1]]["log_minus_target_ns"]+stamps[i+1]):
                raise ValueError("inconsistent adjacent log times")
            if lag >= 0:
                late.append(x)
        whole = timing["whole"]
        result.append(dict(offset_ns=start, span_ns=end-start,
                           copies=[evidence[x]["copies"] for x in stamps],
                           overdue=len(late), latest_log_minus_target_ns=max(evidence[x]["log_minus_target_ns"]
                                                                            for x in stamps),
                           in_pause=sum(pause["offset_ns"] <= x < pause["offset_ns"]+pause["observed_ns"]
                                        for x in stamps) if pause else 0,
                           waits=whole["pair"] if whole else "unknown_unknown",
                           xruns=w["xruns"], exact=w["exact"]))
    if sum(r["overdue"] for r in result) > count(trace["overdue"]):
        raise ValueError("inconsistent total overdue deadlines")
    return result


def audit(take):
    if take["stage"] != "profile" or "cycles" in take or take["discontinuity"]["clock_step_ns"] != 0:
        raise ValueError("expected a rejected repeated-clock recording")
    data = take["discontinuity"]["unaligned"]
    windows = data["repeat_details"]
    totals = data["repeat_windows"]
    if count(data["omitted_windows"]) or not windows or len(windows) != count(totals["count"]):
        raise ValueError("need complete repeat windows")
    previous = edges = span = repeats = 0
    inside = Counter()
    groups = Counter()
    cycle_only = take.get("slice_cycles_only") is True
    if cycle_only:
        if "paired_workers" in take or "driver_deadlines" in take:
            raise ValueError("unexpected continuous sampling in cycle control")
        samples = [None]*len(windows)
    else:
        samples = take["paired_workers"]["repeats"]
    for window, timing in zip(windows, samples, strict=True):
        steps = window["steps"]
        start = count(window["offset_ns"])
        duration = count(window["span_ns"])
        if (start < previous or not duration or count(window["omitted"]) or len(steps) != count(window["edges"])
                or sum(count(s["elapsed_ns"]) for s in steps) != duration
                or sum(count(s["clock"]) for s in steps) != window["span"]
                or not steps[0]["elapsed_ns"] or not steps[-1]["elapsed_ns"]):
            raise ValueError("invalid or incomplete repeated clock steps")
        duplicates = sum(s["elapsed_ns"] == 0 for s in steps)
        if not duplicates:
            raise ValueError("missing repeated edge")
        previous = start + duration
        edges += len(steps)
        span += duration
        repeats += duplicates
        period = count(steps[0]["duration"])
        if not period or any(s["duration"] != period for s in steps):
            raise ValueError("changing period inside repeat window")
        sample = None if cycle_only else timing["whole"]
        waits = sample["pair"] if bounds(sample, period) else "unknown_unknown"
        match = tuple(overlap(take, window, name) for name in NAMES)
        rises = tuple(count(window["xruns"][name]) for name in NAMES)
        for name, delta in zip(NAMES, rises):
            inside[name] += delta
        groups[match, waits, tuple(n > 0 for n in rises)] += 1
    if ((edges, span, repeats) != (count(totals["edges"]), count(totals["span_ns"]), count(data["repeated_edges"]))
            or edges >= count(data["observations"]) or span > count(data["span_ns"])):
        raise ValueError("inconsistent repeated clock coverage")
    for name in NAMES:
        if (inside[name] != count(totals["xruns"][name])
                or inside[name]+count(data["outside_xruns"][name]) != count(data["xruns"][name])):
            raise ValueError("inconsistent xrun partition")
    local = data["local"]["mix_frames"]
    if (set(local) != {"flat", "two_rises", "other", "unknown"}
            or sum(map(count, local.values())) != count(take["capture"]["missing"])):
        raise ValueError("inconsistent mix coverage")
    extra = {}
    if "driver_deadlines" in take:
        extra["timer_windows"] = timer_windows(take["driver_deadlines"], data, take["paired_workers"]["repeats"],
                                               take.get("audio_server_pause"))
    return dict(**extra, continuous_clock=False, repeated_edges=repeats, windows=len(windows),
                inside=dict(inside), outside=data["outside_xruns"], mix_frames=local,
                groups=[dict(overlap=dict(zip(NAMES, match)), waits=pair, rise=dict(zip(NAMES, rises)), windows=n)
                        for (match, pair, rises), n in sorted(groups.items())])


def rejected(takes):
    result = []
    for i, take in enumerate(takes, 1):
        if take["stage"] == "complete" and "discontinuity" not in take:
            continue
        result.append(dict(take=i, **audit(take)))
    if not result:
        raise ValueError("no rejected captures with repeated timestamps")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(rejected(json.loads(args.report.read_bytes())["takes"]), indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
