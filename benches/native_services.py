"""Compare chosen media service trees before and during a visible workload."""
import argparse
import json
import sys

from native_idle import measure_groups


def compare(services, get_target, *, baseline=60, warmup=60, seconds=300):
    if warmup < 0 or seconds < 1:
        raise ValueError("invalid workload duration")
    idle, before = measure_groups(services, 0, baseline)
    app = get_target()
    active, after = measure_groups([app, *services], warmup, seconds, visible=app)
    results = []
    for pid in services:
        if before[pid] != after[pid]:
            raise RuntimeError("service restarted between phases")
        old, new = idle[pid], active[pid]
        if old["logical_cpus"] != new["logical_cpus"] or old["metric"] != new["metric"]:
            raise RuntimeError("host capacity or memory metric changed between phases")
        results.append(dict(baseline=old, active=new,
                            cpu_percentage_points=round(new["cpu_host_percent"] - old["cpu_host_percent"], 6),
                            memory_p95_delta_bytes=new["memory_p95_bytes"] - old["memory_p95_bytes"]))
    # Preserve input order without storing system PIDs or program names.
    return dict(app=active[app], services=results)


def target():
    print("Start the workload, then enter the visible application PID:", file=sys.stderr, flush=True)
    return int(input())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("services", type=int, nargs="+", help="one or more disjoint service PIDs")
    parser.add_argument("--baseline", type=int, default=60)
    parser.add_argument("--warmup", type=int, default=60)
    parser.add_argument("--seconds", type=int, default=300)
    args = parser.parse_args()
    try:
        result = compare(args.services, target, baseline=args.baseline, warmup=args.warmup, seconds=args.seconds)
    except (OSError, ValueError, RuntimeError, EOFError) as error:
        parser.error(str(error))
    print(json.dumps(result))
