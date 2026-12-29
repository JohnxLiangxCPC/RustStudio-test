"""Summarize matched seconds from two reversed pairs of fixed-input probes."""
import argparse
import json
from pathlib import Path
import re
from statistics import median

from probe_schedule import COLUMNS, RATE, interleaved


def read_take(line):
    if not line.startswith("SCHEDULE "):
        raise ValueError("expected a schedule record")
    return json.loads(line.removeprefix("SCHEDULE "))


def decode(line):
    return validate(read_take(line))


def validate(take):
    slot, shared, quantum = (take[k] for k in ("slot", "shared_cpu", "pressure_quantum"))
    if (type(slot) is not int or slot not in (0, 1) or type(shared) is not bool
            or type(quantum) is not int or quantum not in (128, 256)):
        raise ValueError("invalid placement or graph period")
    m = re.fullmatch(r"cpus=(\d+)/(\d+) encoded=(\d+) load_us=(\d+)", take["load"])
    if not m or min(int(m[3]), int(m[4])) <= 0 or (int(m[1]) == int(m[2])) != shared:
        raise ValueError("missing or misplaced external load")
    if len(take["series"]) != 60:
        raise ValueError("expected 60 mixer seconds")
    rows = []
    pending = total_wait = confirmed = losses = 0
    for i, values in enumerate(take["series"]):
        row = dict(zip(COLUMNS, values, strict=True))
        if (any(type(n) is not int or n < 0 for n in values[:7])
                or any(n is not None and (type(n) is not int or n < 0) for n in values[7:])
                or any(sum(n is None for n in group) not in (0, len(group))
                       for group in (values[7:9], values[9:]))
                or (row["system_xruns"] is not None and (not i or row["cycles"] < 2))
                or (row["thread_us"] is not None and not 980000 <= row["thread_us"] <= 1000000)):
            raise ValueError("incomplete scheduler or xrun observation")
        a, b, both, starts, closed, wait = values[:6]
        lost = a + b - both
        pending += starts - closed
        losses += lost
        total_wait += wait
        confirmed += closed
        if (both > min(a, b) or lost > RATE or starts > lost or pending not in (0, 1)
                or bool(wait) != bool(closed) or wait < closed
                or max(total_wait + pending, losses) + 480 * confirmed > (i+1)*RATE
                or (not pending and total_wait < losses)):
            raise ValueError("inconsistent interruption history")
        row["lost"] = lost
        rows.append(row)
    return (slot, shared), (int(m[1]), int(m[2])), quantum, rows


def aggregate(rows, paired):
    def total(group, key):
        return sum(row[key] for row in group)

    def events(row):
        return bool(row["system_xruns"] or row["mic_xruns"])

    return dict(full_loss=total(rows, "lost"), starts=total(rows, "starts"),
                confirmed=total(rows, "confirmed"), return_wait=total(rows, "wait_frames"),
                matched_loss=total(paired, "lost"), shared_loss=total(paired, "both"),
                xruns=[total(paired, key) for key in ("system_xruns", "mic_xruns")],
                # Seconds with neither, xrun only, loss only, and both.
                seconds=[sum(2*bool(r["lost"]) + events(r) == mask for r in paired) for mask in range(4)],
                median_wait_us=median(r["wait_us"] for r in paired))


def summarize(lines):
    data = {}
    cpus = {}
    periods = set()
    for line in lines:
        key, placement, quantum, rows = decode(line)
        if key in data:
            raise ValueError("duplicate placement")
        data[key] = rows
        cpus[key] = placement
        periods.add(quantum)
    if len(data) != 4 or len(periods) != 1:
        raise ValueError("expected two pairs at one graph period")
    pair = cpus[0, False]
    results = []
    for slot in (0, 1):
        if (cpus[slot, False] != (pair[slot], pair[1-slot]) or cpus[slot, True] != (pair[slot],)*2):
            raise ValueError("CPU pair changed")
        separate, shared = data[slot, False], data[slot, True]
        indexes = [i for i in range(60) if None not in separate[i].values() and None not in shared[i].values()]
        if not indexes:
            raise ValueError("no comparable seconds")
        deltas = [shared[i]["wait_us"]-separate[i]["wait_us"] for i in indexes]
        results.append(dict(slot=slot, matched=len(indexes), longer=sum(d > 0 for d in deltas),
                            median_delta_us=median(deltas),
                            separate=aggregate(separate, [separate[i] for i in indexes]),
                            shared=aggregate(shared, [shared[i] for i in indexes])))
    return dict(quantum=periods.pop(), pairs=results)


def compare_periods(lines):
    """Compare 128 vs 256 on the same complete seconds of each four-way block."""
    order = list(interleaved())
    data = {}
    batch = cpus = None
    for line in lines:
        take = read_take(line)
        key, placement, quantum, rows = validate(take)
        tag, index = take.get("batch"), take.get("index")
        if (not isinstance(tag, str) or not re.fullmatch("[0-9a-f]{32}", tag)
                or (batch is not None and batch != tag)):
            raise ValueError("expected a single interleaved batch")
        batch = tag
        if (type(index) is not int or not 0 <= index < len(order)
                or order[index] != (*key, quantum) or (*key, quantum) in data):
            raise ValueError("duplicate or unexpected interleaved condition")
        if not key[1]:
            pair = placement[::-1] if key[0] else placement
            if cpus is not None and pair != cpus:
                raise ValueError("capture or encoder CPU changed between periods")
            cpus = pair
        data[(*key, quantum)] = (placement, rows, take["load"])
    if len(data) != len(order):
        raise ValueError("incomplete interleaved batch")

    results = []
    for slot in (0, 1):
        group = {key[1:]: value for key, value in data.items() if key[0] == slot}
        indexes = [i for i in range(60)
                   if all(None not in rows[i].values() for _, rows, _ in group.values())]
        if not indexes:
            raise ValueError("no common seconds across periods and CPU placements")
        item = dict(slot=slot, matched=len(indexes), excluded=sorted(set(range(60))-set(indexes)))
        for shared in (False, True):
            stats = {}
            paired = []
            for period in (128, 256):
                placement, rows, load = group[shared, period]
                if placement[0] != cpus[slot]:
                    raise ValueError("capture CPU changed within a block")
                observed = [rows[i] for i in indexes]
                paired.append(observed)
                summary = aggregate(rows, observed)
                summary["load"] = load
                summary["median_cpu_us"] = median(r["cpu_us"] for r in observed)
                summary["median_slices"] = median(r["slices"] for r in observed)
                stats[str(period)] = summary
            # Positive values indicate a larger observation at the shorter period.
            for metric in ("lost", "wait_us", "cpu_us"):
                delta = [a[metric] - b[metric] for a, b in zip(*paired, strict=True)]
                stats[metric] = dict(median_delta=median(delta), higher=sum(d > 0 for d in delta),
                                     lower=sum(d < 0 for d in delta))
            item["shared" if shared else "separate"] = stats
        results.append(item)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--interleave", action="store_true",
                        help="require a complete batch with both graph periods")
    args = parser.parse_args()
    analyze = compare_periods if args.interleave else summarize
    print(json.dumps(analyze(args.results.read_text().splitlines()), indent=2))
