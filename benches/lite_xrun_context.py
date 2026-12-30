"""Compare xrun changes to loss on the same and adjacent connected driver edges."""
import argparse
from collections import Counter
import json


def classify(mix):
    """Return separate counts for each input. Never shift a missing frame to another edge."""
    events = mix["events"]
    groups = mix["groups"]
    inputs = {name: Counter() for name in ("system", "microphone")}
    increments = {kind: [0, 0] for kind in ("within", "boundary")}
    counts = Counter()
    last_end = 0
    last_edge = -1
    for event in events:
        edge, start, frames = event["edge"], event["start"], event["frames"]
        kind = event["kind"]
        system, mic, both = event["missing"]
        if (kind not in increments or edge <= last_edge or start < last_end
                or (last_edge >= 0 and edge == last_edge+1 and start != last_end)):
            raise ValueError("invalid event order or noncontiguous consecutive edges")
        if (len(event["xruns"]) != 2 or min(event["xruns"]) < 0
                or not 0 <= both <= min(system, mic) or system+mic-both > frames):
            raise ValueError("invalid xrun or missing frame counts")
        last_edge, last_end = edge, start+frames
        counts[kind] += 1
        for i, rise in enumerate(event["xruns"]):
            increments[kind][i] += rise
    for kind, values in increments.items():
        if values != groups[kind]["xruns"] or counts[kind] > groups[kind]["edges"]:
            raise ValueError("event totals disagree with connected edge group")

    # Events are sparse. A missing neighbor may be clean, excluded or unobserved.
    # Require explicit loss on an immediately adjacent edge of the same input.
    for j, event in enumerate(events):
        for i, row in enumerate(inputs.values()):
            rise, lost = event["xruns"][i], event["missing"][i]
            if lost:
                label = "same" if rise else "loss_only"
            elif rise:
                prev = (j > 0 and events[j-1]["edge"] == event["edge"]-1
                        and events[j-1]["missing"][i] > 0)
                after = (j+1 < len(events) and events[j+1]["edge"] == event["edge"]+1
                         and events[j+1]["missing"][i] > 0)
                if prev and after:
                    label = "between_losses"
                elif prev:
                    label = "after_loss"
                elif after:
                    label = "before_loss"
                else:
                    label = "unmatched"
            else:
                continue
            row[label+"_edges"] += 1
            row[label+"_xruns"] += rise
            row["missing_frames"] += lost
    return inputs


def takes(row):
    if "attempts" in row:
        for number, take in enumerate(row["attempts"], 1):
            nice = 19 if row["low_priority"] == number else 0
            yield nice, row["mode"], take["connected_mix"]
    else:
        yield row["nice"], row.get("pressure", {}).get("mode", "uncontrolled"), row["connected_mix"]


def summarize(rows):
    """Aggregate only after classifying each take on its own mix clock."""
    totals = {}
    for row in rows:
        for nice, mode, mix in takes(row):
            for name, counts in classify(mix).items():
                key = (nice, mode, name)
                result = totals.setdefault(key, Counter())
                result["takes"] += 1
                result.update(counts)
    return [dict(nice=nice, mode=mode, source=name, **total)
            for (nice, mode, name), total in sorted(totals.items())]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=argparse.FileType("r", encoding="utf-8"))
    args = parser.parse_args()
    for row in summarize(json.loads(line.removeprefix("::notice::LITE "))
                         for line in args.observations if line.strip()):
        print(json.dumps(row, sort_keys=True))
