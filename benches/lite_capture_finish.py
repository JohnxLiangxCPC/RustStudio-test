"""Match both PipeWire capture completions to one Linux worker sampling window."""
import argparse
from collections import Counter, defaultdict
from fractions import Fraction
import json
from statistics import median

from lite_callback_windows import NS, RATE, frame_clock
from lite_wake_controls import SOURCES, checked_edges
from lite_xrun_context import takes


def tick_bounds(frame, first, phase):
    """Inclusive integer ns relative to the first sampling window.

    Both positions were rounded up to 48 kHz. The tick is strictly
    after the preceding frame and at or before the reported one.
    """
    low, high = phase
    delta = (frame - first) * NS
    return (low + delta - NS) // RATE + 1, (high + delta) // RATE


def paired_edges(mix):
    edges = checked_edges(mix)
    windows = mix["windows"]
    phase = frame_clock(windows)
    cycles = mix["capture_cycles"]
    events = {e["edge"]: e for e in mix["events"]}
    for i, (prior, current) in enumerate(zip(edges, edges[1:]), 1):
        a, b = cycles[i-1:i+1]
        if (prior is None or current is None or a["period"] != b["period"]
                or any(prior[0]) or any(prior[1])):
            continue
        rises, loss = current
        both = events[i]["missing"][2] if any(loss) else 0
        if not any(rises) and not any(loss):
            kind = "intact"
        elif all(rises) and both and loss == [both, both]:
            kind = "joint"
        else:
            kind = "other"
        result = dict(edge=i, period=b["period"], kind=kind, joint_frames=both,
                      xruns=rises, window=None, finish_ns=None)
        pair = [b[name] for name in SOURCES]
        if any(p["state"] != "ordered" for p in pair):
            yield result
            continue
        # Both observations belong to the same capture worker. Use the
        # envelope, never a sum of potentially overlapping elapsed times.
        first = min(p["signal_ns"] for p in pair)
        wakes = {name: b[name]["signal_ns"] + b[name]["wait_ns"] for name in SOURCES}
        awake = max(wakes.values())
        last = max(p["signal_ns"] + p["wait_ns"] + p["work_ns"] for p in pair)
        low, high = tick_bounds(b["start"], windows[0]["start"], phase)
        owner = next((j for j, w in enumerate(windows)
                      if w["offset_ns"] <= low + first
                      and high + last < w["offset_ns"] + w["elapsed_ns"]), None)
        yield dict(result, signal_ns=first, awake_ns=awake, finish_ns=last, window=owner,
                   system_wake_ns=wakes["system"], microphone_wake_ns=wakes["microphone"],
                   wake_gap_ns=awake-min(wakes.values()))


def details(rows):
    for line, row in enumerate(rows, 1):
        for take, (nice, mode, mix) in enumerate(takes(row), 1):
            for item in paired_edges(mix):
                owner = item["window"]
                if owner is not None:
                    w = mix["windows"][owner]
                    item.update(wait_ns=w["wait_ns"], elapsed_ns=w["elapsed_ns"])
                yield dict(row=line, take=take, nice=nice, mode=mode, **item)


def summarize(items, *, by_take=False):
    groups = defaultdict(list)
    keys = ("mode", "nice", "period")
    if by_take:
        keys = ("row", "take", *keys)
    for item in items:
        groups[tuple(item[k] for k in keys)].append(item)
    for key, group in sorted(groups.items()):
        counts = defaultdict(Counter)
        finishes = defaultdict(list)
        owners = defaultdict(set)
        samples = {}
        for d in group:
            kind = d["kind"]
            count = counts[kind]
            count["pairs"] += 1
            end = d["finish_ns"]
            if end is None:
                count["unordered"] += 1
                continue
            finishes[kind].append(end)
            count["at_or_after_tick"] += int(end >= 0)
            if d["window"] is None:
                count["unplaced"] += 1
                continue
            index = d["row"], d["take"], d["window"]
            owners[index].add(kind)
            samples[index] = d["wait_ns"], d["elapsed_ns"]
        for kind, values in finishes.items():
            counts[kind]["median_finish_ns"] = median(values)
        # A sample covering several eligible pairs, even across different
        # outcomes, contributes its schedstat delta exactly once.
        windows = defaultdict(Counter)
        for index, outcomes in owners.items():
            label = next(iter(outcomes)) if len(outcomes) == 1 else "mixed"
            wait, elapsed = samples[index]
            windows[label].update(windows=1, wait_ns=wait, elapsed_ns=elapsed)
        yield dict(zip(keys, key, strict=True), outcomes=counts, samples=windows)


def contrasts(items, *, by_take=False):
    """Give one vote to each sample with both intact and joint observations."""
    windows = defaultdict(lambda: defaultdict(list))
    groups = defaultdict(list)
    observed = set()
    for d in items:
        if d["window"] is None:
            continue
        take = d["row"], d["take"]
        identity = (*take, d["edge"])
        if identity in observed:
            raise ValueError("duplicate capture edge within a take")
        observed.add(identity)
        key = d["mode"], d["nice"], d["period"]
        owner = key, take, d["window"]
        windows[owner][d["kind"]].append(d)

    for (key, take, _), samples in windows.items():
        # Nonidentical or one-sided losses cannot serve as either arm.
        if set(samples) != {"joint", "intact"}:
            continue

        def difference(field):
            def mean(kind):
                points = samples[kind]
                return Fraction(sum(p[field] for p in points), len(points))
            return mean("joint") - mean("intact")

        # Take the absolute separation before averaging. A reversal of
        # service order can hide a large separation in a signed average.
        group = groups[(*take, *key) if by_take else key]
        group.append(dict(joint=len(samples["joint"]), intact=len(samples["intact"]),
                          signal=difference("signal_ns"), awake=difference("awake_ns"),
                          finish=difference("finish_ns"), gap=difference("wake_gap_ns"),
                          system=difference("system_wake_ns"), mic=difference("microphone_wake_ns")))

    keys = ("mode", "nice", "period")
    if by_take:
        keys = ("row", "take", *keys)
    for key, values in sorted(groups.items()):
        # Compute signs and differences exactly. Round only the final
        # summaries, so sub-nanosecond differences never become ties.
        result = dict(zip(keys, key, strict=True))
        n = len(values)

        def mean(field):
            return sum(v[field] for v in values) / n

        signal, awake, finish, gap = map(mean, ("signal", "awake", "finish", "gap"))
        direction = Counter()
        for v in values:
            if min(v["system"], v["mic"]) > 0:
                direction["both_later"] += 1
            elif max(v["system"], v["mic"]) < 0:
                direction["both_earlier"] += 1
            elif not v["system"] or not v["mic"]:
                direction["one_or_both_unchanged"] += 1
            else:
                direction["opposite"] += 1
        yield dict(result, windows=n, joint=sum(v["joint"] for v in values),
                   intact=sum(v["intact"] for v in values),
                   later=sum(v["finish"] > 0 for v in values),
                   earlier=sum(v["finish"] < 0 for v in values),
                   tied=sum(v["finish"] == 0 for v in values),
                   median_finish_ns=round(median(v["finish"] for v in values)),
                   mean_finish_ns=round(finish), mean_signal_ns=round(signal),
                   mean_until_awake_ns=round(awake-signal),
                   mean_after_awake_ns=round(finish-awake),
                   mean_span_ns=round(finish-signal),
                   mean_until_first_wake_ns=round(awake-gap-signal),
                   mean_wake_gap_ns=round(gap), mean_system_wake_ns=round(mean("system")),
                   mean_microphone_wake_ns=round(mean("mic")), wake_direction=direction)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=argparse.FileType("r", encoding="utf-8"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--details", action="store_true")
    modes.add_argument("--by-take", action="store_true")
    parser.add_argument("--contrast", action="store_true",
                        help="compare joint and intact pairs within the same sampling window")
    args = parser.parse_args()
    if args.details and args.contrast:
        parser.error("--contrast groups pairs and cannot be used with --details")
    rows = (json.loads(s.removeprefix("::notice::LITE ")) for s in args.observations if s.strip())
    data = details(rows)
    report = contrasts if args.contrast else summarize
    for result in data if args.details else report(data, by_take=args.by_take):
        print(json.dumps(result, sort_keys=True))
