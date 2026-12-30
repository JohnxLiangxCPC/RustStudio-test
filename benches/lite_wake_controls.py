"""Compare capture wake times after intact cycles on the same worker placement."""
import argparse
from collections import Counter, defaultdict
import json
from statistics import median

from lite_loss_lead import checked_windows
from lite_loss_onsets import verified_spans
from lite_xrun_context import classify, takes

SOURCES = ("system", "microphone")


def check_snapshot(sample):
    state, wait = sample["state"], sample["wait_ns"]
    if type(sample["xruns"]) is not int or sample["xruns"] < 0:
        raise ValueError("invalid relative xrun counter")
    if state == "ordered":
        if (type(wait) is not int or wait < 0 or type(sample.get("signal_ns")) is not int
                or type(sample.get("work_ns")) is not int or sample["work_ns"] < 0):
            raise ValueError("invalid ordered snapshot")
    elif (state not in ("not_triggered", "unknown", "wake_before_signal", "finish_before_wake")
          or wait is not None or "signal_ns" in sample or "work_ns" in sample):
        raise ValueError("invalid unavailable snapshot")


def checked_edges(mix):
    windows = checked_windows(mix)
    classify(mix)
    tracks = verified_spans(mix)
    cycles = mix.get("capture_cycles")
    if not cycles or len(cycles) < 2:
        raise ValueError("need connected capture cycles including intact intervals")
    events = {e["edge"]: e for e in mix["events"]}
    groups = mix["groups"]
    if (groups["excluded"]["edges"] or cycles[0]["sequence"] != 0
            or any(cycles[0][k]["xruns"] for k in SOURCES)
            or cycles[0]["start"] < windows[0]["start"]
            or cycles[-1]["start"] > windows[-1]["start"]+windows[-1]["frames"]):
        raise ValueError("invalid connected capture bounds")
    for cycle in cycles:
        if any(type(cycle[k]) is not int or cycle[k] < 0 for k in ("start", "period", "sequence")) or not cycle["period"]:
            raise ValueError("invalid capture cycle")
        for name in SOURCES:
            check_snapshot(cycle[name])

    edges = []
    breaks = 0
    for index, (a, b) in enumerate(zip(cycles, cycles[1:])):
        start, stop = a["start"], b["start"]
        advance = b["sequence"]-a["sequence"]
        rises = [b[name]["xruns"]-a[name]["xruns"] for name in SOURCES]
        if start >= stop or advance < 1 or min(rises) < 0:
            raise ValueError("capture cycle or counter reset")
        if advance > 1:
            breaks += 1
            edges.append(None)
            continue
        # Recompute loss even where no event was recorded. A missing event
        # must never turn a truncated observation into an intact control.
        loss = [sum(max(0, min(stop, y)-max(start, x)) for x, y in spans) for spans in tracks]
        if any(rises) or any(loss):
            event = events.pop(index, None)
            if (not event or event["start"] != start or event["frames"] != stop-start
                    or event["xruns"] != rises or event["missing"][:2] != loss):
                raise ValueError("sparse event disagrees with capture interval")
        # Compare equal periods only. Keep the original edge indexes.
        edges.append((rises, loss) if stop-start == a["period"] else None)
    if (events or breaks != mix["breaks"]
            or len(edges)-breaks != groups["within"]["edges"]+groups["boundary"]["edges"]):
        raise ValueError("incomplete cycle or event coverage")
    return edges


def controls(mix):
    edges = checked_edges(mix)
    for j, (prior, current) in enumerate(zip(edges, edges[1:]), 1):
        a, b = mix["capture_cycles"][j-1:j+1]
        if prior is None or current is None or a["period"] != b["period"]:
            continue
        for i, name in enumerate(SOURCES):
            if prior[0][i] or prior[1][i]:
                continue
            rise, lost = current[0][i], current[1][i]
            if lost:
                category = "rise_loss" if rise else "loss_only"
            else:
                category = "rise_only" if rise else "intact"
            # b is the shared endpoint. c's wake data would look ahead.
            snap = b[name]
            yield dict(source=name, edge=j, period=b["period"], category=category,
                       missing=lost, **{k: v for k, v in snap.items() if k != "xruns"}, xruns=rise)


def details(rows):
    for line, row in enumerate(rows, 1):
        for number, (nice, mode, mix) in enumerate(takes(row), 1):
            for item in controls(mix):
                yield dict(row=line, take=number, nice=nice, mode=mode, **item)


def summarize(items):
    groups = defaultdict(list)
    for d in items:
        groups[d["mode"], d["nice"], d["period"], d["source"], d["category"]].append(d)
    for (mode, nice, period, source, category), group in sorted(groups.items()):
        valid = [d for d in group if d["state"] == "ordered"]
        result = dict(mode=mode, nice=nice, period=period, source=source, category=category,
                      edges=len(group), states=Counter(d["state"] for d in group))
        for key in ("wait_ns", "work_ns", "signal_ns"):
            values = sorted(d[key] for d in valid)
            result[key] = (dict(median=median(values), p95=values[(95*len(values)-1)//100],
                                maximum=values[-1]) if values else None)
        yield result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=argparse.FileType("r", encoding="utf-8"))
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    rows = (json.loads(s.removeprefix("::notice::LITE ")) for s in args.observations if s.strip())
    data = details(rows)
    for result in data if args.details else summarize(data):
        print(json.dumps(result, sort_keys=True))
