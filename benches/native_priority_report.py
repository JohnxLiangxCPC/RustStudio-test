"""Reconcile the full two-second mix with each native encoder's peak 12-picture window."""
import argparse
import json
import math
from pathlib import Path

from native_capture import period_for
from native_priority import cases, driver_cases, references


def counters(*values):
    if any(type(n) is not int or n < 0 for n in values):
        raise ValueError("invalid native recording counter")


def losses(section, length):
    system, mic, both, union = (section[k] for k in ("system", "microphone", "both", "any_missing"))
    counters(system, mic, both, union)
    if both > min(system, mic) or system + mic - both != union or union > length:
        raise ValueError("impossible input loss")
    # Disjoint counts allow a separate check of the complement.
    return system - both, mic - both, both, length - union


def components(parts, total, keys=("video", "audio", "output")):
    if (set(parts) != set(keys)
            or any(type(x) not in (int, float) or not math.isfinite(x) or x < 0 for x in [*parts.values(), total])
            or abs(sum(parts.values()) - total) > .0021):
        raise ValueError("inconsistent stage durations")


def validate_details(row, frames, full, subset):
    w, peak = row["peak_work"], row["residence"]
    # Previous captures have neither the three-way partition nor same-frame stages.
    present = ("before" in w, "after" in w, "slowest" in row, "stages_ms" in peak,
               "window_stages_ms" in row, "finalization" in row)
    if not any(present):
        return
    if not all(present):
        raise ValueError("partial recording details")
    before = losses(w["before"], w["start"])
    after = losses(w["after"], 96000 - w["end"])
    if tuple(map(sum, zip(before, subset, after, strict=True))) != full:
        raise ValueError("inconsistent mixer partition")
    slow, window = row["slowest"], row["window_stages_ms"]
    counters(slow["index"])
    components(window, row["work_ms"])
    for frame in (slow, peak):
        parts = frame["stages_ms"]
        components(parts, frame["work_ms"])
        if w["first"] <= frame["index"] <= w["last"] and any(parts[k] > window[k] for k in parts):
            raise ValueError("frame exceeds window stages")
    if (slow["index"] >= frames or not peak["work_ms"] <= slow["work_ms"] <= min(row["work_ms"], peak["peak_ms"])
            or (slow["index"] == peak["index"] and
                (slow["stages_ms"] != peak["stages_ms"] or slow["work_ms"] != peak["work_ms"]))):
        raise ValueError("inconsistent slowest frame")
    # A final flush can happen outside frame processing. Never add it to a frame.
    final = row["finalization"]
    if final is not None:
        counters(final["segment"])
        if not 1 <= final["segment"] <= 3:
            raise ValueError("unknown finalized segment")
        keys = ("trailer_ms", "sync_ms", "publication_ms")
        components({k: final[k] for k in keys}, final["total_ms"], keys)


def validate(row):
    fps = row["fps"]
    frames = fps * 2
    w = row["peak_work"]
    step = 48000 // fps
    counters(row["verified_pictures"], row["repeats"], row["over"], row["over_budget"],
             row["capture_wait_ns"], row["measured_ns"], w["first"], w["last"], w["start"], w["end"])
    if (row["stage"] != "complete" or row["verified_pictures"] != frames + fps // 30
            or row["repeats"] >= frames or max(row["over"], row["over_budget"]) > frames
            or not row["measured_ns"] or len(row["xruns"]) != 2):
        raise ValueError("invalid recording duration or timing counts")
    counters(*row["xruns"])
    if row["encoder_wait_ns"] is not None:
        counters(row["encoder_wait_ns"])
    if (w["last"] != w["first"] + 11 or w["last"] >= frames
            or w["start"] != w["first"] * step or w["end"] != (w["last"] + 1) * step):
        raise ValueError("incorrect presentation interval")
    full = losses(row, 96000)
    subset = losses(w, w["end"] - w["start"])
    if any(n > total for n, total in zip(subset, full, strict=True)):
        raise ValueError("peak work losses contradict the rest of the take")
    for mode in ("continuous", "independent"):
        channels = row["weak"][mode]
        if len(channels) != 2 or any(len(pair) != 2 for pair in channels):
            raise ValueError("incomplete stereo window counts")
        for pair in channels:
            counters(*pair)
            if max(pair) > 200:
                raise ValueError("too many weak windows")
    residence = row["residence"]
    counters(residence["index"], residence["over_100_ms"])
    peak, queue, work = (residence[key] for key in ("peak_ms", "queue_ms", "work_ms"))
    p95 = row["p95_ms"]["residence"]
    if (any(type(x) not in (int, float) or not math.isfinite(x) or x < 0
            for x in (peak, queue, work, p95, row["peak_ms"], row["work_ms"]))
            or residence["index"] >= frames or residence["over_100_ms"] > frames
            or abs(peak - queue - work) > .0011 or p95 > peak + .0011
            or (residence["over_100_ms"] == 0 and peak > 100)
            or (residence["over_100_ms"] and peak < 100)):
        raise ValueError("inconsistent encoder residence")
    validate_details(row, frames, full, subset)
    if "cycles" in row:
        from native_cycle_report import check_cycles
        check_cycles(row)
    if "capture" in row:
        from native_capture import reconcile
        reconcile(row)
    if "dispatch" in row:
        from native_dispatch import summarize
        summarize(row)


def compare_references(rows, fps):
    for row, expected in zip(rows, references(fps), strict=True):
        if "secondary_period" in row or "driver_mode" in row or any(
                type(row[k]) is not int or row[k] != value for k, value in expected.items()):
            raise ValueError("unexpected pause reference order")
        if "error" in row:
            if set(row) != expected.keys() | {"stage", "error", "reason"}:
                raise ValueError("contradictory failed reference")
            continue
        validate(row)
        if "cycles" not in row:
            raise ValueError("missing reference observations")
        pause = row["pause"]
        if row["reference_ms"]:
            counters(pause["request_ms"], pause["confirmation_ns"], pause["observed_ns"])
            if (pause["request_ms"] != row["reference_ms"] or pause["observed_ns"] < 55_000_000
                    or pause["confirmation_ns"] + pause["observed_ns"] >= 200_000_000):
                raise ValueError("invalid observed recorder pause")
        elif pause is not None:
            raise ValueError("unexpected pause in control")

    result = []
    for a, b in zip(rows[::2], rows[1::2], strict=True):
        control, paused = sorted((a, b), key=lambda row: row["reference_ms"])
        pair = dict(period=a["period"], control=control["number"], paused=paused["number"])
        if failed := [r["number"] for r in (a, b) if "error" in r]:
            pair["failed"] = failed
        else:
            pair["missing_delta"] = paused["any_missing"] - control["any_missing"]
            pair["xrun_deltas"] = [x-y for x, y in zip(paused["xruns"], control["xruns"], strict=True)]
        result.append(pair)
    return result


def compare(rows, fps):
    """A failed take stays with its original partner and never supplies zeroes."""
    result = []
    planned = cases(fps)
    for row, expected in zip(rows, planned, strict=True):
        if "secondary_period" in row or "driver_mode" in row or "reference_ms" in row or "pause" in row or any(
                type(row[k]) is not int or row[k] != value for k, value in expected.items()):
            raise ValueError("unexpected native priority trial order")
        if "error" in row:
            if (not isinstance(row["error"], str) or not row["error"].isidentifier()
                    or set(row) != expected.keys() | {"stage", "error", "reason"}):
                raise ValueError("contradictory failed recording")
        else:
            validate(row)
    for first, second in zip(rows[::2], rows[1::2], strict=True):
        pair = dict(period=first["period"], numbers=[first["number"], second["number"]])
        result.append(pair)
        failures = [r["number"] for r in (first, second) if "error" in r]
        if failures:
            pair["failed"] = failures
            continue
        base, low = sorted((first, second), key=lambda r: r["nice"])
        delta = {key: low[key] - base[key] for key in ("any_missing", "over_budget", "over", "repeats")}
        delta["xruns"] = [a-b for a, b in zip(low["xruns"], base["xruns"], strict=True)]
        delta["p95_residence_ms"] = round(low["p95_ms"]["residence"] - base["p95_ms"]["residence"], 3)
        delta["peak_work_missing"] = low["peak_work"]["any_missing"] - base["peak_work"]["any_missing"]
        pair["nice5_minus_0"] = delta
    return result


def compare_drivers(rows, fps, *, periods=False):
    """Keep the original pairs and subtract the shared or equal-period baseline."""
    for row, expected in zip(rows, driver_cases(fps, periods=periods), strict=True):
        if (("secondary_period" in row) != periods
                or any(type(row.get(k)) is not type(v) or row[k] != v for k, v in expected.items())):
            raise ValueError("unexpected driver comparison order")
        if "error" in row:
            if set(row) != expected.keys() | {"stage", "error", "reason"}:
                raise ValueError("contradictory failed driver comparison")
            continue
        if "pause" in row or "reference_ms" in row or not {"capture", "cycles", "dispatch"} <= row.keys():
            raise ValueError("expected continuous driver observations")
        validate(row)
        roles = [int(row["driver_mode"] == name) for name in ("system", "microphone")]
        for field in ("driver_roles", "irregular", "driver_steps"):
            if type(row[field]) is not list or len(row[field]) != 2:
                raise ValueError("missing driver observation")
            counters(*row[field])
        steps = [period_for(row, name) for name in ("system", "microphone")]
        if row["driver_roles"] != roles or row["driver_steps"] != steps:
            raise ValueError("incorrect driver assignment or period")
        for n, name in enumerate(("system", "microphone")):
            if 2 * row["irregular"][n] >= row["cycles"][name]["cycles"] - 1:
                raise ValueError("unstable driver cadence")
    result = []
    for a, b in zip(rows[::2], rows[1::2], strict=True):
        if periods:
            base, changed = (a, b) if a["secondary_period"] == 128 else (b, a)
            pair = dict(equal=base["number"], mixed=changed["number"], separate=changed["driver_mode"])
        else:
            base, changed = (a, b) if a["driver_mode"] == "shared" else (b, a)
            pair = dict(shared=base["number"], split=changed["number"], separate=changed["driver_mode"])
        failed = [r["number"] for r in (a, b) if "error" in r]
        if failed:
            pair["failed"] = failed
        else:
            delta = {key: changed[key] - base[key] for key in ("system", "microphone", "both", "any_missing",
                                                              "capture_wait_ns", "measured_ns", "over_budget")}
            delta["xruns"] = [x-y for x, y in zip(changed["xruns"], base["xruns"], strict=True)]
            pair["mixed_minus_equal" if periods else "split_minus_shared"] = delta
        result.append(pair)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--fps", type=int, choices=(30, 60), required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--pause-reference", action="store_true")
    modes.add_argument("--compare-periods", action="store_true")
    modes.add_argument("--compare-drivers", action="store_true")
    parser.add_argument("--wakes", action="store_true", help="include per-input wake comparisons on each take")
    args = parser.parse_args()
    try:
        with args.path.open() as stream:
            rows = [json.loads(line) for line in stream]
        if args.compare_drivers or args.compare_periods:
            result = compare_drivers(rows, args.fps, periods=args.compare_periods)
        else:
            result = compare_references(rows, args.fps) if args.pause_reference else compare(rows, args.fps)
        output = result
        if args.wakes:
            from native_cycle_report import wake_summary
            output = dict(pairs=result, wakes=wake_summary(rows))
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(output, separators=(",", ":")))
    return int(any("failed" in p for p in result))


if __name__ == "__main__":
    raise SystemExit(main())
