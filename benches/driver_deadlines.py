"""Audit a single 128-frame Dummy-Driver without substituting for profiler clocks."""
from collections import Counter
import re

from pipewire_cycles import ticks

SECOND = 10**9
WRAP = 100000 * SECOND
LIMIT = 64
TIMEOUT = re.compile(
    r"\[T\]\[(\d{5})\.(\d{6})\] spa\.driver\s+\| "
    r"\[\s*node-driver\.c:\s*\d+ set_timeout\(\)\] set timeout (\d+)"
)


def logging_env(env, *, trace_nodes=False):
    topics = "1,spa.driver:5" + (",pw.node:4" if trace_nodes else "")
    child = dict(env, PIPEWIRE_DEBUG=topics, PIPEWIRE_LOG_COLOR="false", PIPEWIRE_LOG_TIMESTAMP="monotonic")
    child.pop("PIPEWIRE_LOG", None)
    return child


def requests(lines, lower, upper):
    # PipeWire 1.4 logs truncated microseconds and only five seconds digits.
    # The trace is for one short capture on CLOCK_MONOTONIC, not a wall clock.
    if not 0 <= lower < upper < (1 << 29)*SECOND or upper-lower > 120*SECOND:
        raise ValueError("invalid timer observation interval")
    result = {}
    last = None
    for line in lines:
        if "spa.driver" not in line or "set timeout" not in line:
            continue
        match = TIMEOUT.fullmatch(line.rstrip())
        if not match:
            raise ValueError("unexpected driver timer format")
        seconds, micros, target = map(int, match.groups())
        if not lower <= target <= upper:
            continue
        logged = seconds*SECOND + micros*1000
        logged += ((target-logged+WRAP//2)//WRAP)*WRAP
        if abs(logged-target) > SECOND:
            raise ValueError("driver log timestamp outside local range")
        if last is not None:
            if ticks(target)-ticks(last) != 128 or not 2666665 <= target-last <= 2666668:
                raise ValueError("non-contiguous driver requests")
            if logged < result[last]:
                raise ValueError("reversed driver logging time")
        result[target] = logged
        last = target
    if len(result) < 3 or next(iter(result))-lower > 2666668 or upper-last > 2666668:
        raise ValueError("incomplete driver timer window")
    return result


def profile(records, driver, lower, upper):
    """Read each driver block with its own clock, including recovery submissions."""
    events = {}
    previous = None
    for i, row in enumerate(records):
        if row.get("type") != "clock":
            continue
        stamp = row["nsec"]
        if type(stamp) is not int:
            raise ValueError("invalid profiler time")
        if lower <= stamp <= upper:
            if (row["id"] != driver or row["rate"] != "1/48000" or type(row["duration"]) is not int
                    or row["duration"] != 128 or previous is not None and stamp < previous):
                raise ValueError("unexpected driver clock")
            previous = stamp
            if i+1 == len(records) or records[i+1].get("type") != "driver":
                raise ValueError("missing driver block")
            block = records[i+1]
            flags, cycle, status = row["flags"], row["cycle"], block["status"]
            if (block["id"] != driver or type(flags) is not int or not 0 <= flags < 2**32
                    or type(cycle) is not int or not 0 <= cycle < 2**32
                    or status not in ("not-triggered", "triggered", "awake", "finished", "inactive", "unknown")):
                raise ValueError("invalid driver recovery observation")
            # SPA_IO_CLOCK_FLAG_XRUN_RECOVER applies to the graph, not a follower.
            events.setdefault(stamp, []).append((bool(flags & 2), status, cycle))
    if not events or next(iter(events))-lower > 5333336 or upper-previous > 5333336:
        raise ValueError("incomplete profiler window")
    return events


def recovery(events):
    """Preserve observed flags independently of status and follower counters."""
    total = repeated = paired = 0
    statuses = Counter()
    for rows in events.values():
        for i, (recovering, status, cycle) in enumerate(rows):
            if recovering:
                total += 1
                statuses[status] += 1
                repeated += len(rows) > 1
                # Check the immediate predecessor within this exact timestamp.
                if i and rows[i-1] == (False, "triggered", cycle) and status == "finished":
                    paired += 1
    return dict(flagged=total, on_repeated_time=repeated, triggered_then_recovered=paired,
                flagged_status=dict(statuses))


def inspect(lines, records, driver, lower, upper, pause=None, *, graph=None):
    """Export relative timings only. A log precedes timerfd_settime, not a wakeup."""
    timers = requests(lines, lower, upper)
    events = profile(records, driver, lower, upper)
    counts = Counter({t: len(items) for t, items in events.items()})
    clocks = sum(counts.values())
    targets = list(timers)
    delta = [timers[t]-t for t in targets]
    repeats = [t for t in counts if counts[t] > 1]
    missing = [t for t in timers if not counts[t]]
    unmatched = [t for t in counts if t not in timers]
    report = dict(requests=len(timers), clocks=clocks, timer_only=len(missing),
                  profiler_only=len(unmatched), duplicate_rows=clocks-len(counts),
                  recovery=recovery(events),
                  repeat_groups=len(repeats), overdue=sum(d >= 0 for d in delta),
                  uncertain=sum(-999 <= d < 0 for d in delta), max_log_minus_target_ns=max(delta))
    # The next set_timeout is logged after spa_node_call_ready for this
    # target. Neither timestamp establishes when a client received a packet.
    indices = {t: i for i, t in enumerate(targets)}

    def detail(t):
        item = dict(offset_ns=t-lower, copies=counts[t])
        if counts[t]:
            rows = events[t]
            item["events"] = [dict(recover=flag, status=status, cycle_delta=c-rows[0][2])
                              for flag, status, c in rows[:12]]
        if t in timers:
            i = indices[t]
            item["log_minus_target_ns"] = delta[i]
            if i+1 < len(targets):
                item["next_log_minus_target_ns"] = timers[targets[i+1]]-t
            if i:
                item["previous_copies"] = counts[targets[i-1]]
        return item

    report["repeats"] = [detail(t) for t in repeats[:LIMIT]]
    report["absent"] = [detail(t) for t in missing[:LIMIT]]
    # Recovery may be the sole observation at a target, including the
    # unique boundary shared by two rejected windows.
    single = [t for t, rows in events.items() if len(rows) == 1 and rows[0][0]]
    report["single_recoveries"] = [detail(t) for t in single[:LIMIT]]
    if graph is not None:
        from driver_recovery import timeline
        report["timeline"] = timeline(records, graph, timers, lower, upper, LIMIT)
    if pause is not None:
        start = lower+pause["offset_ns"]
        end = start+pause["observed_ns"]
        if not lower <= start < end <= upper:
            raise ValueError("pause outside timer observation")
        held = [t for t in timers if start <= t < end]
        if not held:
            raise ValueError("no timer deadline inside pause")
        report["pause"] = dict(targets=len(held), logged_before=sum(timers[t]+999 < start for t in held),
                               logged_after=sum(timers[t] >= end for t in held),
                               logged_during=sum(start <= s and s+999 < end for s in timers.values()),
                               deadlines=[detail(t) for t in held[:LIMIT]])
    return report
