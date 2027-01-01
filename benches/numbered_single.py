"""Two consecutive input notifications at a shared one-packet recording gap."""
from full_hd_dispatch import wait_cycle
from full_hd_return_order import INPUTS, bounds
from full_hd_schedule import ROUNDING_NS
from full_hd_wake import both_inside, offsets, timing
from numbered_returns import PACKET


def snapshots(event, role):
    """Recover only a previous-cycle signal observed at the next unique tick."""
    groups = {p["offset"]: p["samples"] for p in (event or {}).get("timing", [])}
    if not all(len(groups.get(t, [])) == 1 for t in (-PACKET, 0, PACKET)):
        return None
    a, b = (groups[t][0][role] for t in (0, PACKET))
    if a["signal_state"] != "previous" or b["signal_state"] != "previous":
        return None
    # Both times are relative to the actual stamp of the returning driver.
    return a["signal_ns"], b["signal_in_cycle_ns"], b["wake_ns"]


def input_window(gap, event, role):
    dispatch = gap["dispatch"]
    parts = dispatch.get("poll_ns") or {}
    fields = ("wait", "after", "first_to_input", "input_to_dequeue")
    wait = gap.get("wait_ns")
    if (wait is None or bounds(dispatch, "callback_cycle_ns") is None
            or any(parts.get(k) is None for k in fields)):
        return None
    if any(type(t) is not int or t < 0 for t in (wait, *(parts[k] for k in fields))):
        raise ValueError("invalid single-packet wait")
    cycle = wait_cycle(dispatch)
    if "wait_cycle" in dispatch and cycle != dispatch["wait_cycle"]:
        raise ValueError("inconsistent single-packet poll exit")
    observed = snapshots(event, role)
    order = dispatch.get("order")
    continuous = timing(gap, None, require_pair=False) if order else None
    if continuous and "input_spacing_ns" in continuous:
        a, b = order["prior_input_ns"], order["return_input_ns"]
        wake = continuous["delivery"].get("signal_to_awake_ns")
        origin = order["scheduled_ns"]
        if observed and observed != (a-origin, b-origin, wake):
            raise ValueError("local and continuous notifications disagree")
        source = "both" if observed else "continuous"
        exit_time = cycle["exit_ns"]
    elif observed:
        a, b, wake = observed
        source = "local"
        # Poll exit uses rounded 48 kHz ticks, not the original profiler clock.
        lo, hi = cycle["exit_ns"]
        exit_time = [lo-ROUNDING_NS, hi+ROUNDING_NS]
    else:
        return None
    if (any(type(x) is not int for x in (a, b)) or a >= b
            or wake is not None and (type(wake) is not int or wake < 0)):
        raise ValueError("invalid adjacent input timing")
    callback = parts["after"]+parts["first_to_input"]
    return dict(source=source, spacing_ns=b-a, runnable_minus_spacing_ns=wait-(b-a),
                both_inside=both_inside(exit_time, parts["wait"], a, b),
                exit_minus_prior_minus_runnable_ns=offsets(exit_time, a+wait),
                exit_minus_return_ns=offsets(exit_time, b),
                awake_minus_exit_ns=None if wake is None else [b+wake-t for t in reversed(exit_time)],
                callback_minus_awake_ns=None if wake is None else offsets(exit_time, b+wake-callback),
                first_to_input_ns=parts["first_to_input"], input_to_dequeue_ns=parts["input_to_dequeue"])


def single_window(system, peers, event):
    """Only compare exactly matched raw and driver spans. Allow partial evidence."""
    if len(peers) != 1:
        return None
    shift = system.get("driver_minus_raw_start")
    pair = (system, peers[0])
    if type(shift) is not int or not all(
            g["frames"] == g.get("shared_frames") == g.get("prior_frames") == PACKET
            and g["start"] == system["start"] and g.get("driver_step") == 2*PACKET
            and g.get("driver_minus_raw_start") == g.get("driver_minus_raw_end") == shift
            for g in pair):
        return None
    return {role: input_window(g, event, role) for role, g in zip(INPUTS, pair, strict=True)}
