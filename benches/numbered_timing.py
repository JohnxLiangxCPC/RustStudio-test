"""Event-local PipeWire wake observations on the private numbered graph."""
from collections import defaultdict

from numbered_returns import PACKET, RATE
from pipewire_cycles import ticks
from recording_xruns import observe_wake, profile_cycles


def offsets(step):
    """Relative to the delivery. Include inner ticks of one- and two-packet gaps."""
    if type(step) is not int or abs(step) >= 2**64:
        raise ValueError("invalid timing step")
    points = {-step-PACKET, -step, 0, PACKET}
    if PACKET < step <= 3*PACKET:
        points.update(range(PACKET-step, 0, PACKET))
    return sorted(points)


def attach(records, rows, lower, upper, edges, events, roles):
    """Qualify signals using the full history, retaining only selected ticks."""
    left, right = ticks(lower), ticks(upper)
    wanted = {b+d for _, (a, b) in edges for d in offsets(b-a) if left < b+d < right}
    if not wanted:
        for event in events:
            event["timing"] = []
        return
    selected = defaultdict(list)
    latest = dict.fromkeys(roles, 0)
    streams = profile_cycles(records, nodes=tuple(roles.values()))
    observed = ((driver, c) for driver, c in streams if lower <= c["stamp"] <= upper)
    previous = None
    for (stamp, _, clock, counts), (driver, cycle) in zip(rows, observed, strict=True):
        if (driver != clock or cycle["driver"] != clock or stamp != cycle["stamp"]
                or cycle["duration"] != PACKET or cycle["rate"] != "1/48000"):
            raise ValueError("inconsistent numbered driver timing")
        tick = ticks(stamp)
        snapshot = {}
        for role, node in roles.items():
            if cycle["inputs"][node] != counts[node][1]:
                raise ValueError("inconsistent numbered follower count")
            sample, _, latest[role] = observe_wake(cycle, previous, node, latest[role])
            if tick in wanted:
                sample["xruns"] = counts[node][1]-rows[0][3][node][1]
                snapshot[role] = sample
        if tick in wanted:
            if len(selected[tick]) >= 8:
                raise ValueError("too many observations at one driver tick")
            selected[tick].append(snapshot)
        previous = cycle
    for event, (packet, (a, b)) in zip(events, edges, strict=True):
        if event["packet"] != packet or event["step"] != b-a:
            raise ValueError("incorrect delivery timing reference")
        event["timing"] = [dict(offset=d, samples=selected[b+d]) for d in offsets(b-a) if b+d in selected]


def qualify(sample):
    """Only calculate a finish offset for an observed completion on this signal."""
    state, kind = sample["state"], sample["signal_state"]
    finished = sample["finished"]
    signal, offset = sample["signal_ns"], sample["signal_in_cycle_ns"]
    wake, work = sample["wake_ns"], sample["work_ns"]
    if (state not in ("unknown", "not_triggered", "wake_before_signal", "finish_before_wake", "ordered")
            or kind not in ("unknown", "repeated", "reversed", "early", "previous", "current", "late")
            or finished is not None and type(finished) is not bool
            or any(v is not None and type(v) is not int for v in (signal, offset, wake, work))
            or (kind == "unknown") != (signal is None)
            or signal is not None and finished is None):
        raise ValueError("invalid follower timing")
    timed = kind in ("previous", "current")
    awake = timed and state in ("ordered", "finish_before_wake")
    done = timed and state == "ordered" and finished is True
    if (finished is None and state not in ("not_triggered", "unknown")
            or state == "not_triggered" and finished is not None
            or state not in ("unknown", "not_triggered") and signal is None
            or timed != (offset is not None) or awake != (wake is not None) or done != (work is not None)
            or timed and not 0 <= offset*RATE < PACKET*10**9
            or kind == "current" and signal != offset
            or kind in ("early", "previous") and signal >= 0
            or kind == "previous" and abs((offset-signal)*RATE-PACKET*10**9) >= 10**9
            or kind == "late" and signal*RATE < PACKET*10**9
            or any(v is not None and v < 0 for v in (wake, work))):
        raise ValueError("unsupported wake or completion")
    result = dict(sample)
    if done:
        result["finish_in_cycle_ns"] = offset+wake+work
        result["past_period"] = result["finish_in_cycle_ns"]*RATE >= PACKET*10**9
    return result


def check(event, totals, roles):
    """Reconstruct every xrun range using all snapshots on both sides."""
    step = event["step"]
    wanted = offsets(step)
    groups = {}
    last = dict.fromkeys(roles, 0)
    for point in event["timing"]:
        d, samples = point["offset"], point["samples"]
        if (type(d) is not int or d not in wanted or groups and d <= next(reversed(groups))
                or not isinstance(samples, list) or not 1 <= len(samples) <= 8):
            raise ValueError("invalid snapshot order")
        groups[d] = []
        for sample in samples:
            if set(sample) != set(roles):
                raise ValueError("missing route timing")
            row = {}
            for role in roles:
                value = sample[role]["xruns"]
                if type(value) is not int or not last[role] <= value <= totals[role]:
                    raise ValueError("invalid local xrun count")
                last[role] = value
                row[role] = qualify(sample[role])
            groups[d].append(row)
    for i, (a, b) in enumerate(((-step-PACKET, -step), (-step, 0), (0, PACKET))):
        for role in roles:
            expected = None
            if a < b and a in groups and b in groups:
                left, right = groups[a], groups[b]
                expected = dict(minimum=right[0][role]["xruns"]-left[-1][role]["xruns"],
                                maximum=right[-1][role]["xruns"]-left[0][role]["xruns"],
                                observations=[len(left), len(right)])
            if event["counts"][role][i] != expected:
                raise ValueError("timing and xrun bracket disagree")
    return [dict(offset=d, samples=s) for d, s in groups.items()]
