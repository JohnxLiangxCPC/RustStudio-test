"""Compare two PipeWire driver periods across a short, same-stream link change."""
import argparse
import json
import os
from pathlib import Path
import time

from daemon_schedule import worker as server_worker
from probe_drivers import DRIVERS, INPUTS, verify
from probe_schedule import RATE, NS, mix_rows, scheduling
from worker_trace_pair import NODES, sample

UPSTREAM = (("tone-player", "test-output"), ("tone-mic",))


def cases(*, controls=False):
    # Keep the capture and server threads on opposite logical CPUs. Swap
    # the external encoder, reversing the order on the other CPU assignment.
    for slot in (0, 1):
        group = [(source, shared) for source in INPUTS for shared in (False, True)]
        for source, shared in (reversed(group) if slot else group):
            options = dict(seconds=7, fixed=True, trace_fixed=True, separate=source, quantum=256,
                           slot=slot, shared_cpu=shared, stall="dual-load")
            if controls and not slot:
                yield dict(options, cut=None)
            yield dict(options, cut=source)
            if controls and slot:
                yield dict(options, cut=None)


def order_cases():
    """Compare driver registration order without deliberately cutting either source."""
    for case in cases():
        for first in ((512, 256) if not case["slot"] else (256, 512)):
            yield dict(case, cut=None, first_period=first)


def period_cases(secondary="microphone"):
    """Hold route assignment fixed and change just one requested period at a time."""
    if secondary not in INPUTS:
        raise ValueError("unknown secondary driver route")
    pairs = [(256, 256), (256, 512), (512, 512), (512, 256)]
    for case in cases():
        if case["separate"] != secondary:
            continue
        reverse = bool(case["slot"]) != case["shared_cpu"]
        for primary, other in (reversed(pairs) if reverse else pairs):
            yield dict(case, cut=None, primary_quantum=primary, quantum=other)


def priority_cases():
    """Pair both driver assignments and encoder placements at the shorter period."""
    for row in cases():
        reverse = bool(row["slot"]) ^ row["shared_cpu"] ^ (row["separate"] == "system")
        for nice in ((10, 0) if reverse else (0, 10)):
            yield dict(row, cut=None, primary_quantum=256, encoder_nice=nice)


def affinity_cases():
    """Keep each pinned priority pair next to an unpinned pair on the same runner."""
    trials = iter(priority_cases())
    for group, first in enumerate(trials):
        second = next(trials)
        pinned = [dict(r, group=group, inherited=False) for r in (first, second)]
        free = [dict(r, inherited=True, slot=None, shared_cpu=None) for r in reversed(pinned)]
        yield from (free + pinned if first["slot"] ^ first["shared_cpu"] else pinned + free)


def place_server(server, load, slot):
    tid = int(server.name)
    if os.sched_getaffinity(tid) != load.allowed:
        raise ValueError("unexpected initial server placement")
    if load.unpinned:
        if slot is not None or load.capture != load.allowed or load.external != load.allowed:
            raise ValueError("unexpected inherited placement")
        return load.allowed
    target = {sorted(load.allowed)[1-slot]}
    os.sched_setaffinity(tid, target)
    return target


def server_policy(server):
    tid = int(server.name)
    return os.sched_getscheduler(tid), os.getpriority(os.PRIO_PROCESS, tid)


def packet_periods(row):
    """The profiler covers two windows. Preserve full-run packet evidence separately."""
    result = {}
    for name in INPUTS:
        request = row["quantum"] if name == row["separate"] else row["primary_quantum"]
        track = row[name]
        result[name] = dict(requested=request, minimum=track["min_frames"], maximum=track["max_frames"],
                            changes=track["size_changes"], packets=track["packets"])
        if not track["min_frames"] <= request <= track["max_frames"]:
            raise ValueError("driver period outside observed packet sizes")
    return result


def registration(text, first_period):
    """Move the whole driver definition. Its group, priority and followers stay the same."""
    lines = text.splitlines(keepends=True)
    indexes = [i for i, line in enumerate(lines) if "factory.name = support.node.driver" in line]
    if (first_period not in (256, 512) or len(indexes) != 2 or indexes[1] != indexes[0]+1
            or any(f"node.name = {name} " not in lines[i] for name, i in zip(DRIVERS, indexes, strict=True))):
        raise ValueError("unexpected driver definitions")
    if first_period == 256:
        a, b = indexes
        lines[a], lines[b] = lines[b], lines[a]
    return "".join(lines)


def verify_registration(graph, first_period):
    # Registry IDs can be reused. Compare creation serials, never publish the IDs.
    slow, fast = (graph[name][1] for name in DRIVERS)
    if (any(type(n) is not int or n <= 0 for n in (slow, fast)) or slow == fast
            or first_period != (256 if fast < slow else 512)):
        raise ValueError("unexpected driver creation order")


def observe(cli, daemon, load, row, toggle):
    """Change only test children. Keep the same capture and server tasks throughout."""
    task, = [p.parent for p in Path(f"/proc/{cli.pid}/task").glob("*/comm")
             if p.read_bytes().strip() == b"pipewire-audio"]
    server, born = server_worker(daemon.pid)
    target = place_server(server, load, row["slot"])
    load.begin(cli, task)
    if "encoder_nice" in row:
        policy = server_policy(server)
    start = time.monotonic_ns()
    data = [[], []]
    with (task / "schedstat").open("rb") as a, (server / "schedstat").open("rb") as b:
        def collect(deadline):
            while time.monotonic_ns() < deadline:
                data[0].append(sample(a))
                data[1].append(sample(b))
                time.sleep(.005)

        collect(start + 3_300_000_000)
        begin = time.monotonic_ns()
        if row["cut"] is not None:
            toggle(True)
        detached = time.monotonic_ns()
        collect(detached + 180_000_000)
        restoring = time.monotonic_ns()
        if row["cut"] is not None:
            toggle(False)
        end = time.monotonic_ns()
        collect(start + 6_500_000_000)
    load.end(cli, task)
    if (server_worker(daemon.pid) != (server, born) or os.sched_getaffinity(int(server.name)) != target
            or (not load.unpinned and load.capture & target)):
        raise ValueError("server task or placement changed")
    if "encoder_nice" in row:
        if server_policy(server) != policy or load.priority["encoder_nice"] != row["encoder_nice"]:
            raise ValueError("server or encoder scheduling changed")
        row["priority"] = dict(load.priority, server_policy=policy[0], server_nice=policy[1])
        if "inherited" in row:
            row["priority"]["allowed_cpus"] = len(load.allowed)
    row["load"] = load.summary
    return data, (begin, detached, restoring, end)


def phases(start, edges):
    """Use complete seconds only. Refuse to mix a command into a steady window."""
    begin, detached, restoring, end = edges
    if not begin <= detached < restoring <= end:
        raise ValueError("invalid relink times")
    positions = [(t*RATE - start*NS)//NS for t in edges]
    if not 3*RATE <= positions[0] <= positions[-1] < 4*RATE:
        raise ValueError("relink outside the reserved second")
    return positions


def counters(cycles, names):
    """Measure only first-to-last observed increments within this window."""
    if len(cycles) < 2:
        raise ValueError("short driver sample")
    if any(b["sequence"] <= a["sequence"] for a, b in zip(cycles, cycles[1:])):
        raise ValueError("non-advancing driver sequence")
    result = []
    for name in names:
        values = [c["inputs"].get(name) for c in cycles]
        if any(v is None for v in values) or any(a > b for a, b in zip(values, values[1:])):
            raise ValueError("missing follower or reset counter")
        result.append(values[-1] - values[0])
    return dict(xruns=result, cycles=len(cycles), span_ns=cycles[-1]["stamp"]-cycles[0]["stamp"],
                skipped=cycles[-1]["sequence"]-cycles[0]["sequence"]+1-len(cycles))


def match(output, epoch, row, observations, records, graph):
    start, series = mix_rows(output, epoch, row)
    samples, edges = observations
    if len(series) != 7 or row["separate"] not in INPUTS or row["cut"] not in (None, row["separate"]):
        raise ValueError("invalid dual driver setup")
    if "first_period" in row:
        verify_registration(graph, row["first_period"])
    row["change_frames"] = phases(start, edges) if row["cut"] else None
    row["mix"] = [s[:3] for s in series]
    if row["cut"] and not series[3][INPUTS.index(row["cut"])]:
        raise ValueError("missing controlled interruption")
    schedules = [scheduling(values, start, len(series)) for values in samples]
    row["windows"] = []
    if "primary_quantum" in row:
        from dual_driver_bins import timeline, waits
        from probe_continuity import loss_ranges

        _, traces = loss_ranges(output, row) if row["either"] else ([], None)
        if row["either"] and traces is None:
            raise ValueError("need both complete loss traces for 50 ms comparison")
    for first in (1, 4):
        lower = ((start+first*RATE)*NS + RATE-1)//RATE
        options = dict(separate=row["separate"], quantum=row["quantum"],
                       primary_quantum=row.get("primary_quantum", 512))
        ticks = verify(records, lower, lower+2*NS-1, graph, options,
                       sequence=True, repeated=True, upstream=sum(UPSTREAM, ()))
        window = dict(second=first, waits_us=[])
        for schedule in schedules:
            pair = schedule[first:first+2]
            window["waits_us"].append(None if any(v[2] is None for v in pair) else sum(v[2] for v in pair))
        for i, name in enumerate(INPUTS):
            result = counters(ticks[name], (NODES[i], *UPSTREAM[i]))
            result["period"] = options["drivers"][name]["step_frames"]
            result["missing"] = sum(s[i] for s in series[first:first+2])
            window[name] = result
        if "primary_quantum" in row:
            origin = start + first * RATE
            window["wait_bins"] = [waits(values, origin) for values in samples]
            for i, name in enumerate(INPUTS):
                spans = traces[name]["spans"] if traces else []
                window[name]["bins"] = timeline(ticks[name], (NODES[i], *UPSTREAM[i]), origin,
                                                first, spans, window[name]["missing"])
        row["windows"].append(window)


def collect(binary, *, controls=False, driver_order=False, explicit_periods=None, priority=False, affinity=False):
    from probe_relink import trial
    if sum((controls, driver_order, explicit_periods is not None, priority, affinity)) > 1:
        raise ValueError("select only one comparison")
    trials = order_cases() if driver_order else cases(controls=controls)
    if explicit_periods is not None:
        trials = period_cases(explicit_periods)
    if priority:
        trials = priority_cases()
    if affinity:
        trials = affinity_cases()
    for case in trials:
        trial(binary, case)
        result = {k: case.get(k) for k in ("slot", "shared_cpu", "separate", "cut", "load", "change_frames",
                                          "mix", "windows", "interruptions")}
        if driver_order:
            result["first_period"] = case["first_period"]
        if affinity:
            result.update(group=case["group"], inherited=case["inherited"])
        if explicit_periods is not None or priority or affinity:
            result["packets"] = case["packets"]
        if priority or affinity:
            result["priority"] = case["priority"]
        yield result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--controls", action="store_true", help="pair each cut with a continuously linked probe")
    mode.add_argument("--driver-order", action="store_true", help="reverse driver registration on continuous inputs")
    mode.add_argument("--explicit-periods", choices=INPUTS, help="route on the second of two forced drivers")
    mode.add_argument("--priority", action="store_true", help="pair external encoder nice 0 and 10 at 256 frames")
    mode.add_argument("--affinity", action="store_true", help="pair pinned and inherited CPU masks at both priorities")
    args = parser.parse_args()
    for result in collect(args.cli.resolve(), controls=args.controls, driver_order=args.driver_order,
                          explicit_periods=args.explicit_periods, priority=args.priority, affinity=args.affinity):
        print(json.dumps(result), flush=True)
