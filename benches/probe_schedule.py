"""Match fixed-input mixer seconds with Linux scheduler and PipeWire observations."""
import argparse
import json
from pathlib import Path
import re
import time

from worker_trace_pair import NODES, sample

RATE = 48000
NS = 10**9
COLUMNS = ("system", "microphone", "both", "starts", "confirmed", "wait_frames",
           "cycles", "system_xruns", "mic_xruns", "thread_us", "cpu_us", "wait_us", "slices")


def observe(cli, load, seconds):
    """Sample the capture task externally. Leave time to drain the completed CLI."""
    task, = [p.parent for p in Path(f"/proc/{cli.pid}/task").glob("*/comm")
             if p.read_bytes().strip() == b"pipewire-audio"]
    load.begin(cli, task)
    readings = []
    end = time.monotonic() + seconds - .5
    with (task / "schedstat").open("rb") as handle:
        while time.monotonic() < end:
            readings.append(sample(handle))
            time.sleep(.005)
    load.end(cli, task)
    return readings


def mix_rows(text, epoch, row):
    headers = [line for line in text.splitlines() if line.startswith("Mix series")]
    if len(headers) != 1:
        raise ValueError("expected one mix series")
    m = re.fullmatch(r"Mix series: (\d+) seconds, origin (-?\d+) frames from reference", headers[0])
    if not m or int(m[1]) != row["seconds"]:
        raise ValueError("incorrect mix duration")
    start = (epoch * RATE + NS//2)//NS + int(m[2])
    series = []
    pending = 0
    for line in text.splitlines():
        if not line.startswith("Mix second"):
            continue
        m = re.fullmatch(r"Mix second (\d+): (\d+) system, (\d+) microphone, (\d+) both missing, "
                         r"(\d+) starts, (\d+) confirmed, (\d+) wait frames", line)
        if not m or int(m[1]) != len(series):
            raise ValueError("missing or repeated mixer second")
        a, b, both, opened, closed, wait = map(int, m.groups()[1:])
        lost = a + b - both
        pending += opened - closed
        if (both > min(a, b) or lost > RATE or opened > lost or pending not in (0, 1)
                or bool(closed) != bool(wait) or wait < closed):
            raise ValueError("invalid mixer second")
        series.append([a, b, both, opened, closed, wait])
    totals = [sum(col) for col in zip(*series)]
    summary = row.get("interruptions", {})
    confirmed = summary.get("confirmed", 0)
    if (len(series) != row["seconds"] or start < 0 or
            totals != [row["system"]["missing"], row["microphone"]["missing"], row["shared"],
                       confirmed + summary.get("unconfirmed", 0), confirmed, summary.get("wait_frames", 0)]):
        raise ValueError("mixer seconds disagree with full probe")
    return start, series


def followers(records, start, seconds, graph, quantum):
    """Assign each delta to its later clock. Mark broken coverage as unknown."""
    rows = [[] for _ in range(seconds)]
    count = active = None
    for item in records:
        kind = item.get("type")
        if kind == "info":
            count, active = item["count"], None
        elif kind == "clock":
            active = None
            index = (item["nsec"] * RATE - start * NS) // (RATE * NS)
            if 0 <= index < seconds:
                if (type(count) is not int or count < 0 or item["rate"] != "1/48000"
                        or item["duration"] != quantum or item["id"] != graph["Dummy-Driver"][0]):
                    raise ValueError("wrong driver or clock")
                active = {}
                rows[index].append((item["nsec"], count, active))
            count = None
        elif kind == "follower" and active is not None and item["name"] in NODES:
            name = item["name"]
            if (item["id"] != graph[name][0] or name in active
                    or type(item["xrun_count"]) is not int or item["xrun_count"] < 0):
                raise ValueError("invalid capture follower")
            active[name] = item["xrun_count"]
    result = []
    previous = None
    for i, clocks in enumerate(rows):
        sequence = ([previous] if previous else []) + clocks
        valid = (i > 0 and previous is not None and len(clocks) > 1
                 and all(len(node) == 2 for _, _, node in sequence))
        for (t, n, a), (u, m, b) in zip(sequence, sequence[1:]):
            if any(b[name] < a[name] for name in a.keys() & b.keys()):
                raise ValueError("xrun counter reset")
            if u <= t or m != n + 1:
                valid = False
        if valid:
            result.append([len(clocks), *(clocks[-1][2][name] - previous[2][name] for name in NODES)])
        else:
            result.append([len(clocks), None, None])
        previous = clocks[-1] if clocks else None
    return result


def scheduling(samples, start, seconds):
    """Use only reads wholly inside a second, without prorating runnable time."""
    buckets = [[] for _ in range(seconds)]
    last = None
    for a, b, values in samples:
        if (a > b or (last and (a < last[0] or any(x < y for x, y in zip(values, last[1], strict=True))))):
            raise ValueError("worker clock or counters went backwards")
        last = b, values
        index = (a * RATE - start * NS) // (RATE * NS)
        if 0 <= index < seconds and b * RATE < (start + (index+1)*RATE) * NS:
            buckets[index].append((a, b, values))
    result = []
    for group in buckets:
        if len(group) < 2 or (span := group[-1][0] - group[0][1]) < 980_000_000:
            result.append([None]*4)
            continue
        cpu, wait, slices = (b-a for a, b in zip(group[0][2], group[-1][2], strict=True))
        result.append([span//1000, cpu//1000, wait//1000, slices])
    return result


def match(text, epoch, row, samples, records, graph):
    start, series = mix_rows(text, epoch, row)
    xruns = followers(records, start, len(series), graph, row["pressure_quantum"])
    waits = scheduling(samples, start, len(series))
    row["series"] = [a+b+c for a, b, c in zip(series, xruns, waits, strict=True)]
    if not any(None not in values for values in row["series"]):
        raise ValueError("no matched mixer seconds")


def interleaved():
    """Reverse the four conditions on the second CPU to balance order."""
    first = [(False, 128), (False, 256), (True, 256), (True, 128)]
    for slot, conditions in enumerate((first, reversed(first))):
        for shared, quantum in conditions:
            yield slot, shared, quantum


def collect(binary, trial, *, batch=None, slot=0, quantum=256):
    if batch is not None:
        cases = interleaved()
    else:
        cases = ((slot, shared, quantum) for shared in (bool(slot), not slot))
    for index, (cpu, shared, period) in enumerate(cases):
        row = dict(seconds=60, fixed=True, trace_fixed=True, cut=None, stall="series",
                   pressure_quantum=period, slot=cpu, shared_cpu=shared)
        trial(binary, row)
        result = {k: row[k] for k in ("slot", "shared_cpu", "pressure_quantum", "load", "series")}
        if batch is not None:
            result.update(batch=batch, index=index)
        yield result


def main():
    from probe_relink import trial
    from uuid import uuid4
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--slot", type=int, choices=(0, 1))
    parser.add_argument("--quantum", type=int, choices=(128, 256))
    parser.add_argument("--interleave", action="store_true",
                        help="run both periods and both placements on each capture CPU")
    args = parser.parse_args()
    if args.interleave and (args.slot is not None or args.quantum is not None):
        parser.error("--interleave determines both --slot and --quantum")
    batch = uuid4().hex if args.interleave else None
    for result in collect(args.binary.resolve(strict=True), trial, batch=batch,
                          slot=args.slot or 0, quantum=args.quantum or 256):
        print("SCHEDULE", json.dumps(result, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
