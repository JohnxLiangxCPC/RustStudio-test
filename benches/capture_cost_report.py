"""Compare CPU time across six matched one-minute recordings on one runner."""
import argparse
import json
from pathlib import Path

from capture_slice_report import check_counts, ordinary_schedule, recording_conditions
from capture_slice_waits import coverage, driver_comparison, table
from driver_service_report import analyze
from full_hd_wake import worker_waits


def process_times(cost):
    hz, inner, outer = (cost[k] for k in ("ticks_per_second", "inner_ns", "outer_ns"))
    if (any(type(v) is not int for v in (hz, inner, outer)) or hz <= 0
            or not 56_000_000_000 <= inner <= outer <= 58_000_000_000):
        raise ValueError("invalid process counter window")
    seconds = {}
    for key in ("recorder", "audio_server"):
        ticks = cost[key]
        check_counts(ticks)
        total = ticks["user_ticks"] + ticks["system_ticks"]
        if total <= 0:
            raise ValueError("inactive capture process")
        # Process time includes all threads and can exceed wall time.
        seconds[key] = total / hz
    return seconds


def observation(take):
    if take["gap_trace"] is False:
        if take["stage"] != "complete" or "discontinuity" in take or "driver_deadlines" in take:
            raise ValueError("invalid ordinary capture")
        return "ordinary", ordinary_schedule(take), dict(continuous_clock=None)
    if take["gap_trace"] is not True or "capture_schedule" in take or take.get("profiler") is False:
        raise ValueError("conflicting profiler settings")
    paired = take["paired_workers"]
    sampler = paired["sampler"]
    delay, cpu = sampler["delay_us"], sampler["cpu_ns"]
    low, high = paired["total"]["span_ns"]
    samples = paired["samples"]
    if (any(type(v) is not int for v in (delay, cpu, low, high, samples)) or delay not in (100, 1000)
            or samples < 12 or samples != paired["total"]["intervals"]+1
            or not 57_000_000_000 <= low <= high <= 60_000_000_000 or not 0 < cpu <= high):
        raise ValueError("invalid paired sampling")
    proof = analyze(take)
    if not proof["observed"]:
        raise ValueError("missing timer observation")
    trace = dict(continuous_clock=proof["continuous_clock"], repeats=len(proof["windows"]),
                 sampler_cpu_s=cpu/1e9, samples=samples,
                 mean_step_us=round((low+high)/2/(samples-1)/1000, 3))
    read = worker_waits(take)
    if read["continuous_clock"] != proof["continuous_clock"]:
        raise ValueError("conflicting clock status")
    trace["unmatched_shared"] = read["unmatched"]
    if proof["continuous_clock"]:
        # Classify a shared hole only once, even if both follower counters
        # increase on return. No per-gap attribution after a repeated clock.
        trace["shared_waits"] = table(coverage(read))
        trace["intervals"] = [driver_comparison(event) for event in read["events"]]
        worker = take["worker"]
        if (worker["periods"] != [dict(frames=128, cycles=worker["cycles"])]
                or worker["cycles"] <= 0 or worker["period_changes"]
                or worker["xruns"] != [take["cycles"][k]["worker_xruns"] for k in ("system", "microphone")]):
            raise ValueError("inconsistent driver cycles")
        trace["worker_xruns"] = worker["xruns"]
        schedule = dict(inner_ns=worker["span_us"]*1000, cpu_ns=worker["cpu_us"]*1000,
                        wait_ns=worker["wait_us"]*1000, slices=worker["slices"])
    else:
        # schedstat remains usable without a valid per-cycle mapping.
        schedule = take["discontinuity"]["schedule"]
    return str(delay), schedule, trace


def compare(takes):
    if len(takes) != 6:
        raise ValueError("need exactly six unpaused recordings")
    rows = []
    settings = set()
    for index, take in enumerate(takes, 1):
        mode, config, media = recording_conditions(take)
        if mode != "inherited":
            raise ValueError("changed capture time slice")
        cost = take["process_cost"]
        seconds = process_times(cost)
        # Timer logs belong only to the two traced modes.
        settings.add((*config[:-1], cost["ticks_per_second"]))
        label, worker, trace = observation(take)
        check_counts(worker)
        span = worker["inner_ns"]
        if (not 56_000_000_000 <= span <= cost["outer_ns"] or worker["slices"] <= 0
                or worker["cpu_ns"] > cost["outer_ns"]):
            raise ValueError("invalid capture worker interval")
        rows.append(dict(take=index, mode=label, process_cpu_s=seconds,
                         worker_cpu_s=worker["cpu_ns"]/1e9, worker_wait_s=worker["wait_ns"]/1e9,
                         media=media, **trace))
    order = [r["mode"] for r in rows]
    if len(settings) != 1 or order != order[::-1] or len(set(order)) != 3:
        raise ValueError("unmatched settings or unbalanced mode order")
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.report.read_bytes())["takes"]
        if len(data) == 7 and data[-1].get("audio_server_pause"):
            data = data[:-1]
        print(json.dumps(compare(data), indent=2))
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        parser.error(str(exc))
