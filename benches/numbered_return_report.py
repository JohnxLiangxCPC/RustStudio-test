"""Compare the source order of a rejected repeat with its independent mixer history."""
import argparse
import json
from pathlib import Path

from capture_slice_xruns import number, repeat_samples, post_start
from numbered_returns import FRAMES, PACKET


def signal(labels):
    """Intersect source labels, not mix timestamps. Every result is local."""
    prior, returned, rejected, following = labels
    for label in labels:
        if label is not None and number(label)+PACKET > FRAMES:
            raise ValueError("outside numbered recording")

    def step(a, b):
        return None if a is None or b is None else b-a

    def overlap(a, b):
        distance = step(a, b)
        return None if distance is None else max(0, PACKET-abs(distance))

    # The next 128 labels after the prior packet need not be in either
    # delivery. Never extend this reference range by the rejected duration.
    expected = prior + PACKET if prior is not None else None
    a, b = overlap(expected, returned), overlap(expected, rejected)
    distinct = None
    if a is not None and b is not None:
        both = max(0, min(expected, returned, rejected)+PACKET-max(expected, returned, rejected))
        distinct = b-both
    return dict(steps=[step(prior, returned), step(returned, rejected), step(rejected, following)],
                return_to_following=step(returned, following),
                pair_overlap=overlap(returned, rejected),
                next_labels=dict(returned=a, rejected=b, rejected_only_in_pair=distinct))


def compare(take):
    stats = take["input_sizes"]["system"]
    data = take["numbered_returns"]
    checked = repeat_samples(take, "system")
    if (not 0 < number(data["verified"]) <= number(data["packets"]) == number(stats["packets"])
            or len(data["events"]) > 64 or checked["events"] and checked["positions"] is None):
        raise ValueError("inconsistent system numbering or missing repeat trace")
    rejected = {r["packet"] for r in take["rejections"]["system"]["rows"]}
    events = []
    known = {}
    for event, row in zip(checked["events"], data["events"], strict=True):
        packet = number(row["packet"])
        if packet != event["packet"]:
            raise ValueError("numbered event does not match rejected packet")
        labels = row["labels"]
        if not isinstance(labels, list) or len(labels) != 4:
            raise ValueError("invalid numbered event")
        for i, value in enumerate(labels, packet-2):
            if i > packet and (i in rejected or i == data["packets"]):
                if value is not None:
                    raise ValueError("unexpected following label")
                continue
            if known.setdefault(i, value) != value:
                raise ValueError("conflicting labels for one delivery")
        events.append(dict(**event, labels=labels, **signal(labels)))
    verified = sum(label is not None for label in known.values())
    if verified > data["verified"] or len(known)-verified > data["packets"]-data["verified"]:
        raise ValueError("label counts disagree with event history")
    out = dict(verified=data["verified"], packets=data["packets"], positions=checked["positions"], events=events)
    if "windows" in checked:
        out["windows"] = checked["windows"]
    if "zero_error" in data or "zero_reads" in data and "channels" not in data:
        raise ValueError("incomplete zero delivery evidence")
    if "channels" in data:
        from numbered_channels import summarize
        out["channels"] = summarize(data, rejected)
        if "zero_reads" in data:
            from numbered_zero_reads import mix_window, summarize as read_summary
            rows = take["rejections"]["system"]["rows"]
            out["zero_reads"] = read_summary(data, {r["packet"]: r for r in rows})
            tracks = take["packets"] if "packets" in take else take["cycles"]
            out["zero_reads"]["window"] = mix_window(
                data["zero_reads"], tracks["system"], take["capture"]["system"])
    if "runs" in data:
        from numbered_coverage import coverage
        out["coverage"] = coverage(data, rejected)
        if "gap_packets" in data:
            from numbered_gaps import gap_report
            out["source_edges"] = gap_report(take)
    if "aac_silence" in data:
        from numbered_aac import verify
        out["aac_silence"] = verify(take)
    if "route_error" in data or "route" in data and "zero_reads" not in data:
        raise ValueError("incomplete route counters")
    if "route" in data:
        from numbered_route import summarize as route_summary
        from numbered_silence import link_returns, summarize as silent_runs
        out["route"] = route_summary(take, out["source_edges"]["gaps"])
        out["silence"] = silent_runs(data, rejected, out["route"])
        link_returns(out["silence"], data, out["source_edges"]["gaps"], tracks)
    return out


def report(takes):
    results = []
    for take, row in zip(takes, post_start(takes), strict=True):
        counts = (dict(zip(("system", "microphone"), take["worker"]["xruns"], strict=True))
                  if row["continuous_clock"] else row.get("interval_xruns"))
        base = {k: row[k] for k in ("take", "mode", "continuous_clock", "missing", "shared", "rates")}
        results.append(dict(**base, interval_xruns=counts, **compare(take)))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(report(json.loads(args.report.read_bytes())["takes"]), indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
