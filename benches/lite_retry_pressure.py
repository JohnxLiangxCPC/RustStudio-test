"""Compare paired Lite interruptions under controlled external encoder load."""
from collections import defaultdict
import argparse
import json
from pathlib import Path
from statistics import median

MODES = ("idle", "separate", "shared")
ORDER = MODES + MODES[::-1]
SAVED = 29 * 1600  # 30 fps with one black picture before audio starts
WINDOWS = SAVED // 480


def compact(row):
    """Keep relative counters and mix positions. Omit process IDs and paths."""
    schedule = row["schedule"]
    inputs = [schedule[k] for k in ("system", "microphone")]
    return dict(attempt=row["attempt"], nice=row["nice"], delay=row["delay_ms"],
                pressure=row["pressure"], terminal=row["gap_start"], saved_gap=row["saved_gap"],
                loss=[row["system_loss"], row["other_mic_loss"]], weak=row["weak"],
                worker=schedule["worker"]["connected"], total_xruns=[x["xruns"] for x in inputs],
                connected=[x["phases"]["connected"] for x in inputs],
                skips=inputs[0]["skipped_cycles"], irregular=inputs[0]["irregular"],
                absent=inputs[1]["phases"]["disconnected"]["absent"])


def read_pairs(lines):
    pending = None
    for line in lines:
        line = line.strip()
        if line.startswith("::notice::LITE "):
            row = compact(json.loads(line.removeprefix("::notice::LITE ")))
            if pending is None:
                pending = row
            else:
                yield [pending, row]
                pending = None
        elif line.startswith("["):
            if pending is not None:
                raise ValueError("incomplete Lite pair")
            yield json.loads(line)
        elif line:
            raise ValueError("expected one compact pair or Lite notice per line")
    if pending is not None:
        raise ValueError("incomplete Lite pair")


def counts(*values):
    if any(type(v) is not int or v < 0 for v in values):
        raise ValueError("expected nonnegative integer counters")


def validate(row):
    p = row["pressure"]
    pair, mode, cpu = p["pair"], p["mode"], p["capture_cpu"]
    worker = row["worker"]
    counts(row["attempt"], row["delay"], row["nice"], pair, cpu, row["terminal"], row["saved_gap"],
           row["skips"], row["irregular"], row["absent"], *row["loss"],
           *(worker[k] for k in ("wait_ns", "elapsed_ns", "cpu_ns", "slices")))
    if (not 1 <= pair <= 6 or mode != ORDER[pair-1] or not worker["elapsed_ns"]
            or not row["terminal"] or not row["saved_gap"] or row["terminal"]+row["saved_gap"] != SAVED
            or len(row["loss"]) != 2 or row["loss"][1] > row["terminal"]):
        raise ValueError("invalid pressure take or published terminal gap")
    if mode == "idle":
        if p["frames"] is not None or p["encoder_cpu"] is not None:
            raise ValueError("encoder on idle control")
    else:
        counts(p["encoder_cpu"], p["frames"])
        if not p["frames"] or (p["encoder_cpu"] == cpu) != (mode == "shared"):
            raise ValueError("missing progress or incorrect encoder placement")
    system, mic = row["connected"]
    if (system["visible"], system["edges"]) != (mic["visible"], mic["edges"]):
        raise ValueError("unmatched connected observations")
    for phase, total in zip((system, mic), row["total_xruns"], strict=True):
        counts(total, phase["visible"], phase["absent"], phase["edges"])
        if (phase["absent"] or phase["visible"] < 2 or phase["edges"] >= phase["visible"]
                or phase["visible"] - 1 - phase["edges"] > row["skips"]):
            raise ValueError("inconsistent connected driver coverage")
        if phase["edges"]:
            counts(phase["xruns"])
            if phase["xruns"] > total:
                raise ValueError("connected increments exceed the full observation")
        elif phase["xruns"] is not None:
            raise ValueError("unobserved xrun increments must stay unknown")
    for source in ("system", "microphone"):
        for side in ("left", "right"):
            before, boundary, after = row["weak"][source][side]
            counts(before, boundary, after)
            start = row["terminal"]
            if (before > start//480 or boundary > int(start % 480 != 0 and start < WINDOWS*480)
                    or after > max(0, WINDOWS - (start+479)//480)):
                raise ValueError("weak windows outside saved mix")


def wait_rate(row):
    w = row["worker"]
    return w["wait_ns"] * 1000 / w["elapsed_ns"]


def summarize(rows):
    waits = [wait_rate(r) for r in rows]
    phases = [r["connected"] for r in rows]
    # An unknown phase never contributes a zero to the observed totals.
    observed = [p for p in phases if p[0]["edges"]]
    return dict(takes=len(rows), median_wait_ms_per_s=median(waits), max_wait_ms_per_s=max(waits),
                edges=sum(p[0]["edges"] for p in phases), unknown_takes=len(rows)-len(observed),
                xruns=[sum(p[i]["xruns"] for p in observed) if observed else None for i in range(2)],
                skips=sum(r["skips"] for r in rows), absent=sum(r["absent"] for r in rows),
                loss=[sum(r["loss"][i] for r in rows) for i in range(2)],
                affected=sum(any(r["loss"]) for r in rows),
                weak_before=[sum(r["weak"][src][side][0] for r in rows for side in ("left", "right"))
                             for src in ("system", "microphone")])


def compare(pairs):
    groups = defaultdict(dict)
    cpus = [set(), set()]
    for a, b in pairs:
        if ([a["attempt"], b["attempt"]] != [1, 2] or {a["nice"], b["nice"]} != {0, 19}
                or {a["delay"], b["delay"]} != {550, 680}
                or a["pressure"]["pair"] != b["pressure"]["pair"]):
            raise ValueError("unmatched first take and retry")
        for row in (a, b):
            validate(row)
            p = row["pressure"]
            block = int(p["pair"] > 3)
            cpus[block].add(p["capture_cpu"])
            if p["mode"] == "separate":
                cpus[1-block].add(p["encoder_cpu"])
            group = groups[block, row["attempt"], row["nice"], row["delay"]]
            if p["mode"] in group:
                raise ValueError("duplicate measurement")
            group[p["mode"]] = row
    if (len(groups) != 16 or any(len(g) != 3 for g in groups.values())
            or any(len(c) != 1 for c in cpus) or cpus[0] == cpus[1]):
        raise ValueError("expected complete mirrored CPU controls")
    out = {}
    for nice in (0, 19):
        matched = [g for k, g in groups.items() if k[2] == nice]
        result = {mode: summarize([g[mode] for g in matched]) for mode in MODES}
        delta = [wait_rate(g["shared"])-wait_rate(g["separate"]) for g in matched]
        result["shared_minus_separate"] = dict(median_ms_per_s=median(delta),
                                               positive=sum(d > 0 for d in delta))
        out[str(nice)] = result
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    with args.report.open() as stream:
        print(json.dumps(compare(read_pairs(stream)), indent=2))
