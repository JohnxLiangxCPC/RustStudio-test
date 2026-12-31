"""Compare final SPA waits with driver spacing at fully shared one-packet losses."""
import argparse
import json
from pathlib import Path

from full_hd_return_order import INPUTS, bounds, summarize as shared_order

RATE = 48_000
NS = 1_000_000_000


def offsets(values, reference):
    return [x-reference for x in values]


def both_inside(exit_time, duration, a, b):
    """Use strict boundaries for both signals and retain uncertain endpoints."""
    if a < exit_time[0]-duration or b > exit_time[1]:
        return False
    if exit_time[1]-duration < a and b < exit_time[0]:
        return True
    return None


def earlier_ready(dispatch, exit_time, a, b):
    """Bound the only callback-free ready poll, allowing callbacks on either side."""
    other = (dispatch.get("earlier") or {}).get("other") or {}
    ready = other.get("ready") or {}
    if other.get("count") != 1 or ready.get("count") != 1 or other.get("interrupted") != 0:
        return None
    parts = dispatch["poll_ns"]
    times = [other.get(key) for key in ("before_ns", "wait_ns", "after_ns", "wall_ns")]
    times += [parts.get(key) for key in ("intervening", "between_polls", "before", "wait")]
    if None in times or ready.get("wait_ns") is None:
        return None
    before, wait, after, wall, total, between, setup, final = times
    if (any(type(t) is not int or t < 0 for t in times)
            or before+wait+after != wall or ready["wall_ns"] != wall
            or wait != ready["wait_ns"] or total < wall):
        raise ValueError("inconsistent earlier ready duration")
    # Do not assume the order of accumulated callback and ready polls.
    # All remaining poll and loop time could precede or follow this wait.
    tail = after+setup+final
    slack = total-wall+between
    end = [exit_time[0]-tail-slack, exit_time[1]-tail]
    known = bounds(dispatch["order"], "ready_exit_ns")
    if known is not None and known != end:
        raise ValueError("inconsistent earlier ready exit")
    return dict(wait_ns=wait, exit_minus_return_ns=offsets(end, b),
                both_inside=both_inside(end, wait, a, b))


def delivery(gap, exit_time, dequeue):
    """Separate the follower's awake timestamp from the polling thread's wait exit."""
    dispatch = gap["dispatch"]
    signal = dispatch["order"].get("return_input_ns")
    sample = dispatch["signals"].get("returning")
    if signal is None and sample is None:
        return dict(state="no_signal")
    if type(signal) is not int or not sample or sample["cycle"] != gap["returning"]:
        raise ValueError("inconsistent returning notification")
    relative = offsets(exit_time, signal)
    if relative != sample["exit_minus_signal_ns"]:
        raise ValueError("return signal and wait exit disagree")
    wake = sample.get("wake_ns")
    if wake is None:
        return dict(state="no_wake", exit_minus_signal_ns=relative)
    observed = sample["observed"]
    if (type(wake) is not int or not 0 <= wake < 2**64 or type(observed) is not int
            or observed not in (gap["returning"], gap["returning"]+1)):
        raise ValueError("invalid returning wake")
    awake = signal+wake
    # The first callback may belong to the other input. Only the split
    # measurement identifies this node's callback relative to dequeue.
    parts = dispatch["poll_ns"]
    input_delay = parts.get("input_to_dequeue")
    if input_delay is not None:
        first = parts["first_to_input"]
        if (any(type(x) is not int or x < 0 for x in (first, input_delay))
                or offsets(dequeue, first+input_delay) != dispatch["callback_cycle_ns"]):
            raise ValueError("invalid returning callback timing")
    result = dict(signal_to_awake_ns=wake, exit_minus_signal_ns=relative,
                  awake_minus_exit_ns=[awake-exit_time[1], awake-exit_time[0]],
                  dequeue_minus_awake_ns=offsets(dequeue, awake))
    if input_delay is None:
        return dict(state="unsplit", **result)
    callback = offsets(dequeue, input_delay)
    result["callback_minus_awake_ns"] = offsets(callback, awake)
    result["callback_to_dequeue_ns"] = input_delay
    # Keep signed observations for a mismatched cycle or for overlapping
    # calibration bounds. Do not clamp either to a zero-latency delivery.
    if awake < exit_time[0] or awake > callback[1]:
        state = "outside"
    elif exit_time[1] <= awake <= callback[0]:
        state = "ordered"
    else:
        state = "uncertain"
    return dict(state=state, **result)


def read_timing(gap, packet, *, require_pair=True):
    """Validate the worker interval independently of driver signal placement."""
    dispatch = gap["dispatch"]
    order = dispatch["order"]
    exit_time = bounds(order, "exit_ns")
    dequeue = bounds(order, "dequeue_ns")
    wait = gap["wait_ns"]
    paired = packet is not None and packet["read"] is not None
    if None in (exit_time, dequeue, wait) or (require_pair and not paired):
        return None
    size = gap["prior_frames"]
    if type(wait) is not int or wait < 0 or dispatch["waited_period"] != (wait*RATE >= size*NS):
        raise ValueError("inconsistent recorder wait")
    if packet is not None and dequeue != bounds(packet, "returning_ns"):
        raise ValueError("dequeue anchor changed")
    parts = dispatch["poll_ns"]
    delay = parts.get("callback_to_dequeue")
    if delay is None:
        delay = parts["first_to_input"]+parts["input_to_dequeue"]
    if (offsets(dequeue, delay) != bounds(dispatch, "callback_cycle_ns")
            or offsets(dequeue, delay+parts["after"]) != exit_time):
        raise ValueError("event exit and packet clocks disagree")
    result = dict(wait_ns=wait, long=dispatch["waited_period"], after_driver_min_ns=None,
                  dequeue_minus_exit_ns=delay+parts["after"])
    if not paired:
        return result
    lo, hi = packet["read"]["capture"]
    if (lo is not None and wait < lo) or (hi is not None and wait > hi):
        raise ValueError("worker wait outside measurement")
    after = packet.get("after_driver_min_ns")
    limit = packet.get("through_driver_max_ns")
    if (limit is None) != (after is None) or limit is not None and (
            limit < 0 or after != max(0, wait-limit)):
        raise ValueError("inconsistent later charge")

    result["after_driver_min_ns"] = after
    return result


def timing(gap, packet, *, require_pair=True):
    """Only accept signals demonstrably inside adjacent cycles of the rounded clock."""
    dispatch = gap["dispatch"]
    order = dispatch["order"]
    a, b = order.get("prior_driver_ns"), order.get("return_driver_ns")
    if a is None or b is None:
        return None
    row = read_timing(gap, packet, require_pair=require_pair)
    if row is None:
        return None
    if type(a) is not int or type(b) is not int or a >= b:
        raise ValueError("invalid driver order")
    size = gap["prior_frames"]
    # Each edge may be half a 48 kHz tick away from its rounded reference.
    if not (a < order["scheduled_ns"] <= b and max(-a, b)*RATE < size*NS-500_024_000):
        return None
    exit_time = order["exit_ns"]
    dequeue = order["dequeue_ns"]
    wait = row["wait_ns"]
    span = b-a
    row.update(spacing_ns=span, return_driver_ns=b, compressed=2*span*RATE < size*NS,
               both_inside=both_inside(exit_time, dispatch["poll_ns"]["wait"], a, b),
               exit_minus_return_ns=offsets(exit_time, b), driver_residual_ns=offsets(exit_time, a+wait))
    row["delivery"] = delivery(gap, exit_time, dequeue)
    ready = earlier_ready(dispatch, exit_time, a, b)
    if ready is not None:
        row["earlier_ready"] = ready
    # These signed differences describe durations, not the start of a
    # kernel scheduling interval. Do not assign an absent signal to a peer.
    signal = order.get("prior_input_ns")
    if signal is not None:
        earlier = dispatch["signals"]["preceding"]
        if (earlier is None or earlier["cycle"] != gap["returning"]-1
                or earlier["exit_minus_signal_ns"] != offsets(exit_time, signal)):
            raise ValueError("prior input signal disagrees")
        row["input_residual_ns"] = offsets(exit_time, signal+wait)
        # Use only independently validated adjacent notifications. This
        # interval is specific to one input, even for a shared missing packet.
        pair = (dispatch.get("spacing") or {}).get("gap")
        if pair is not None:
            returned = order.get("return_input_ns")
            if (any(type(t) is not int for t in (signal, returned, pair["driver_ns"], pair["input_ns"]))
                    or pair["driver_ns"] != span or not 0 < pair["input_ns"] == returned-signal):
                raise ValueError("inconsistent adjacent input signals")
            row["input_spacing_ns"] = returned-signal
            final_wait = dispatch["poll_ns"]["wait"]
            row["inputs_inside"] = both_inside(exit_time, final_wait, signal, returned)
            row["return_in_final"] = both_inside(exit_time, final_wait, returned, returned)
            if ready is not None:
                # The earlier exit was expressed relative to the returning
                # driver signal, not the returning follower notification.
                end = [x+b for x in ready["exit_minus_return_ns"]]
                row["prior_in_ready"] = both_inside(end, ready["wait_ns"], signal, signal)
    return row


def summarize(take, *, include_reads=False, require_pair=True):
    linked = shared_order(take)
    result = dict(shared=linked["shared"], unmatched=linked["shared"], events=[])
    if not linked["matched"]:
        return result
    by_start = {}
    for name in INPUTS:
        track = take["cycles"][name]
        packets = take.get("paired_workers", {}).get("packets")
        if packets is None and require_pair:
            raise ValueError("missing paired observations")
        pairs = packets[name] if packets is not None else [None]*len(track["gaps"])
        lookups = {}
        for index, (gap, packet) in enumerate(zip(track["gaps"], pairs, strict=True)):
            if gap["shared_frames"] != gap["frames"]:
                continue
            key = gap["start"], gap["frames"]
            if key in lookups:
                raise ValueError("duplicate shared loss")
            lookups[key] = index, gap, packet
        by_start[name] = lookups
    for item in linked["matched"]:
        start, width = item["start"], item["frames"]
        event = dict(start=start, frames=width)
        for name in INPUTS:
            index, gap, packet = by_start[name][start, width]
            row = timing(gap, packet, require_pair=require_pair)
            if row is None and include_reads:
                row = read_timing(gap, packet)
            if row is None:
                break
            event[name] = dict(index=index, **row)
            if not require_pair:
                event[name]["paired_read"] = packet is not None and packet["read"] is not None
        else:
            if all("spacing_ns" in event[n] for n in INPUTS):
                if any(event["system"][k] != event["microphone"][k] for k in ("spacing_ns", "return_driver_ns")):
                    raise ValueError("shared driver signals disagree")
            elif include_reads:
                # A missing signal on one route cannot be inferred from its peer.
                for name in INPUTS:
                    event[name].pop("both_inside", None)
                    event[name].pop("input_residual_ns", None)
                    event[name].pop("input_spacing_ns", None)
                    event[name].pop("inputs_inside", None)
                    event[name].pop("return_in_final", None)
                    event[name].pop("prior_in_ready", None)
            result["events"].append(event)
            result["unmatched"] -= width
    return result


def driver_delay(order, frames, measured=None):
    """Bound driver signal lateness against each cycle's own scheduled timestamp."""
    prior, current = order["prior_driver_ns"], order["return_driver_ns"]
    scheduled = order["scheduled_ns"]
    # The prior clock rounded to exactly one packet before the returned
    # tick. Allow half a tick plus half a nanosecond for its reference.
    tolerance = NS//2 + RATE//2
    if (type(scheduled) is not int or abs(scheduled)*RATE > tolerance
            or not prior < scheduled <= current):
        raise ValueError("invalid driver schedule")
    lo = prior + (frames*NS-tolerance)//RATE
    hi = prior + (frames*NS+tolerance+RATE-1)//RATE
    if measured is not None:
        if type(measured) is not int or not 0 <= measured or not lo <= measured <= hi:
            raise ValueError("prior signal outside scheduled bounds")
        lo = hi = measured
    delay = current-scheduled
    return dict(prior_ns=[lo, hi], return_ns=delay, prior_minus_return_ns=[lo-delay, hi-delay])


def control_spacing(spacing):
    """Only a complete pair of flat controls can establish a local minimum."""
    if not spacing or any(spacing.get(k) is None for k in ("before", "gap", "after")):
        return None
    result = {}
    for key in ("driver_ns", "input_ns"):
        left, center, right = (spacing[k][key] for k in ("before", "gap", "after"))
        if any(type(x) is not int or x <= 0 for x in (left, center, right)):
            raise ValueError("invalid control signal spacing")
        result[key] = min(left, right)-center
    return result


def peer_poll(dispatch):
    """Locate a sole intervening poll that delivered PCM only on the other route."""
    cb = (dispatch.get("earlier") or {}).get("callback") or {}
    if (dispatch.get("intervening") != 1 or cb.get("count") != 1
            or cb.get("routes") != ["peer_pcm"]):
        return None
    parts, order = dispatch["poll_ns"], dispatch["order"]
    times = [parts.get(k) for k in ("intervening", "between_polls", "before", "wait")]
    if None in times:
        return None
    if any(type(t) is not int or t < 0 for t in times):
        raise ValueError("inconsistent peer poll")
    total, slack, before, final = times
    peer = peer_window(cb, total, slack, offsets(bounds(order, "exit_ns"), before+final))
    if peer is None:
        return None
    end, first = peer
    wait = cb["wait_ns"]

    def contains(key):
        signal = order.get(key)
        return None if signal is None else both_inside(end, wait, signal, signal)

    return dict(wait_ns=wait, exit_ns=end, first_callback_ns=first,
                prior_input_inside=contains("prior_input_ns"), return_input_inside=contains("return_input_ns"),
                return_tick_inside=contains("scheduled_ns"), return_driver_inside=contains("return_driver_ns"))


def peer_window(cb, total, slack, poll_end):
    times = [cb.get(k) for k in ("before_ns", "wait_ns", "after_ns", "wall_ns", "before_first_ns")]
    if None in times:
        return None
    setup, wait, after, wall, prefix = times
    if (any(type(t) is not int or t < 0 for t in times) or "last_route" in cb
            or wall != total or setup+wait+after != wall or not setup+wait <= prefix <= wall):
        raise ValueError("inconsistent peer poll")
    # Loop work may occur on either side of the earlier iteration.
    end = [poll_end[0]-after-slack, poll_end[1]-after]
    return end, [t+(prefix-setup-wait) for t in end]


def recorder_peer_polls(dispatch, frames):
    """Locate a peer-only PCM iteration without assuming the order of a ready poll."""
    from full_hd_dispatch import wait_cycle
    from full_hd_schedule import ROUNDING_NS
    from pipewire_cycles import cycle_reference_ns

    earlier = dispatch.get("earlier") or {}
    cb = earlier.get("callback") or {}
    parts = dispatch.get("poll_ns") or {}
    if (cb.get("routes") != ["peer_pcm"] or cb.get("count") != 1
            or set(earlier) not in ({"callback"}, {"callback", "other"})
            or len(earlier) != dispatch.get("intervening")
            or parts.get("first_to_input") is None or parts.get("input_to_dequeue") is None
            or bounds(dispatch, "callback_cycle_ns") is None):
        return None
    for key in ("before", "wait", "after", "first_to_input", "input_to_dequeue",
                "between_polls", "intervening"):
        if parts.get(key) is None:
            return None
        if type(parts[key]) is not int or parts[key] < 0:
            raise ValueError("invalid final poll")
    final = wait_cycle(dispatch)
    if final != dispatch.get("wait_cycle", final):
        raise ValueError("stored wait cycle disagrees")
    other = earlier.get("other")
    if other is not None:
        ready = other.get("ready") or {}
        if other.get("count") != 1 or other.get("interrupted") != 0 or ready.get("count") != 1:
            return None
        times = [other.get(k) for k in ("before_ns", "wait_ns", "after_ns", "wall_ns")]
        if None in times:
            return None
        if (any(type(t) is not int or t < 0 for t in times) or sum(times[:3]) != times[3]
                or any(ready.get(k) != other[k] for k in ("wall_ns", "wait_ns"))):
            raise ValueError("inconsistent intervening ready poll")
    extra = other["wall_ns"] if other else 0
    # Both loop slack and the extra iteration have to fit exactly once.
    total = parts["intervening"]-extra
    origin = final["exit_ns"]
    delay = parts["wait"] + parts["before"]
    end = offsets(origin, delay)
    missing = -cycle_reference_ns(frames)

    def window(exit_ns, wait):
        def inside(t):
            error = ROUNDING_NS + int(t != 0)
            # One uncertain instant, not a pair of observed signals.
            lo, hi = exit_ns
            if hi-wait < t-error and t+error < lo:
                return True
            if t+error < lo-wait or t-error > hi:
                return False
            return None
        return dict(exit_ns=exit_ns, wait_ns=wait, missing_inside=inside(missing), return_inside=inside(0))

    cases = []
    orders = [False, True] if other else [None]
    if other and "before_callback" in ready:
        if type(ready["before_callback"]) is not bool:
            raise ValueError("invalid ready order")
        orders = [ready["before_callback"]]
    for ready_first in orders:
        following = 0 if ready_first else extra
        peer = peer_window(cb, total, parts["between_polls"], offsets(end, following))
        if peer is None:
            return None
        exit_ns, callback = peer
        # The shared timestamp uncertainty cancels when subtracting callback times.
        delta = following + total - cb["before_first_ns"] + delay + parts["after"] + parts["first_to_input"]
        row = dict(peer=window(exit_ns, cb["wait_ns"]), peer_callback_ns=callback,
                   callback_delay_ns=[delta, delta+parts["between_polls"]])
        if other:
            tail = other["after_ns"] + (total if ready_first else 0)
            ready_exit = [end[0]-tail-parts["between_polls"], end[1]-tail]
            row.update(ready_first=ready_first, ready=window(ready_exit, other["wait_ns"]))
        cases.append(row)
    return dict(final=window(origin, parts["wait"]), cases=cases)


def recorder_peer_returns(take):
    """Require an exact, isolated mixer loss and a two-period graph advance."""
    if (take["stage"] != "complete" or take.get("profiler") is not False
            or take.get("gap_trace") is not True or "cycles" in take or "discontinuity" in take):
        raise ValueError("need a complete recorder-only trace")
    events = []
    for name, peer in zip(INPUTS, reversed(INPUTS)):
        track = take["packets"][name]
        seen = set()
        for loss in track["losses"]:
            if "gap" not in loss:
                continue
            index = loss["gap"]
            if type(index) is not int or not 0 <= index < len(track["gaps"]):
                raise ValueError("invalid mixer gap index")
            gap = track["gaps"][index]
            start, size = loss["start"], loss["frames"]
            offset = gap.get("driver_minus_raw_start")
            if (size <= 0 or start != gap["start"] or size != gap["frames"] or size != gap["prior_frames"]
                    or gap["shared_frames"] or gap["empty"] != "none" or gap["driver_step"] != 2*size
                    or type(offset) is not int or gap.get("driver_minus_raw_end") != offset):
                continue
            if index in seen or any(p["start"] < start+size and start < p["start"]+p["frames"]
                                    for p in take["packets"][peer]["losses"]):
                raise ValueError("duplicate or shared single-input loss")
            seen.add(index)
            result = recorder_peer_polls(gap["dispatch"], size)
            if result:
                events.append(dict(input=name, index=index, start=start, frames=size,
                                   runnable_ns=gap["wait_ns"], **result))
    return events


def single_peer_returns(take):
    """Require a full decoded single-input loss and an unambiguous returning cycle."""
    events = []
    if "discontinuity" in take:
        return events
    from full_hd_dispatch import wait_cycle
    packets = take.get("paired_workers", {}).get("packets")
    seen = set()
    for loss in take.get("aac_losses", []):
        if len(loss["inputs"]) != 1:
            continue
        name, indices = next(iter(loss["inputs"].items()))
        if len(indices) != 1 or name not in INPUTS:
            continue
        index, = indices
        track = take["cycles"][name]
        if type(index) is not int or not 0 <= index < len(track["gaps"]):
            raise ValueError("invalid single input gap index")
        gap = track["gaps"][index]
        size = loss["frames"]
        if (not gap.get("aligned") or gap["shared_frames"] or size <= 0 or gap["start"] != loss["start"]
                or gap["frames"] != size or gap["prior_frames"] != size or gap["driver_step"] != 2*size
                or gap["returning"] != gap["before"]+2 or not gap["dispatch"].get("order")):
            continue
        if (name, index) in seen:
            raise ValueError("duplicate single input loss")
        seen.add((name, index))
        dispatch = gap["dispatch"]
        packet = packets[name][index] if packets is not None else None
        row = timing(gap, packet, require_pair=False)
        if row is None or (prior := peer_poll(dispatch)) is None:
            continue
        cycle = wait_cycle(dispatch)
        if "wait_cycle" in dispatch and cycle != dispatch["wait_cycle"]:
            raise ValueError("stored wait cycle disagrees")
        delta = gap.get("xrun_delta")
        if delta is not None and (type(delta) is not int or delta < 0):
            raise ValueError("invalid xrun increment")
        events.append(dict(input=name, index=index, start=loss["start"], frames=size,
                           xrun_delta=delta, peer_poll=prior, wait_cycle=cycle,
                           driver_delay=driver_delay(dispatch["order"], size),
                           shorter_than_controls_ns=control_spacing(dispatch.get("spacing")), **row))
    return events


def signal_windows(take):
    """Compare local worker timing with actual notifications even without external counters."""
    from full_hd_dispatch import wait_cycle

    if "discontinuity" in take and (take["stage"] != "profile" or "cycles" in take):
        raise ValueError("inconsistent rejected capture")
    result = summarize(take, require_pair=False)
    result.update(continuous_clock="discontinuity" not in take, single_peer_returns=single_peer_returns(take),
                  paired_frames=0,
                  shorter_than_period_frames=0, reaches_signal_spacing_frames=0)
    measured = {}
    for sample in take.get("one_packet", []):
        center = (sample.get("driver") or {}).get("gap")
        if sample["matched"] and center is not None:
            key = sample["start"], sample["frames"]
            if key in measured:
                raise ValueError("duplicate driver interval")
            measured[key] = sample
    for event in result["events"]:
        sample = measured.get((event["start"], event["frames"]))
        if sample and sample["indices"] != {n: event[n]["index"] for n in INPUTS}:
            raise ValueError("driver interval has different input gaps")
        observed = sample["driver"]["gap"]["offset_ns"] if sample else None
        rows = []
        for name in INPUTS:
            row = event[name]
            gap = take["cycles"][name]["gaps"][row["index"]]
            dispatch = gap["dispatch"]
            cycle = wait_cycle(dispatch)
            if "wait_cycle" in dispatch and dispatch["wait_cycle"] != cycle:
                raise ValueError("stored wait cycle disagrees")
            delta = gap.get("xrun_delta")
            if delta is not None and (type(delta) is not int or delta < 0):
                raise ValueError("invalid xrun increment")
            spacing = row.get("input_spacing_ns")
            row.update(xrun_delta=delta, cycle_position=cycle["position"],
                       wait_minus_input_spacing_ns=None if spacing is None else row["wait_ns"]-spacing)
            row["shorter_than_controls_ns"] = control_spacing(dispatch.get("spacing"))
            delay = driver_delay(dispatch["order"], event["frames"], observed)
            if event.setdefault("driver_delay", delay) != delay:
                raise ValueError("driver schedules disagree")
            rows.append(row)
        # A shared loss occupies one mix interval. Neither timing nor xrun
        # counters are summed across the two views of the capture thread.
        width = event["frames"]
        if all(r["paired_read"] for r in rows):
            result["paired_frames"] += width
        if all(not r["long"] for r in rows):
            result["shorter_than_period_frames"] += width
            if all(r.get("inputs_inside") is True and r["wait_minus_input_spacing_ns"] >= 0 for r in rows):
                result["reaches_signal_spacing_frames"] += width
    return result


def delivery_summary(take):
    """Group return observations by recorder wait without treating missing wakes as zeros."""
    from collections import Counter

    measured = summarize(take)
    result = dict(shared=measured["shared"], unmatched=measured["unmatched"])
    if "discontinuity" in take:
        if take["stage"] != "profile" or "cycles" in take:
            raise ValueError("inconsistent rejected capture")
        return dict(continuous_clock=False, **result)
    result["continuous_clock"] = True
    for name in INPUTS:
        groups = []
        for long in (False, True):
            rows = [e[name] for e in measured["events"] if e[name]["long"] is long]
            if not rows:
                continue
            states = Counter(r["delivery"]["state"] for r in rows)
            ordered = [r["delivery"] for r in rows if r["delivery"]["state"] == "ordered"]
            group = dict(waited_period=long, events=len(rows), states=dict(states),
                         both_driver_signals_inside=sum(r["both_inside"] is True for r in rows),
                         unknown_driver_overlap=sum(r["both_inside"] is None for r in rows),
                         max_exit_to_dequeue_ns=max(r["dequeue_minus_exit_ns"] for r in rows))
            if ordered:
                group["min_awake_to_dequeue_ns"] = min(r["dequeue_minus_awake_ns"][0] for r in ordered)
                group["max_awake_to_dequeue_ns"] = max(r["dequeue_minus_awake_ns"][1] for r in ordered)
            groups.append(group)
        if sum(g["events"] for g in groups) != len(measured["events"]):
            raise ValueError("unclassified scheduling observation")
        result[name] = groups
    return result


def worker_waits(take):
    """Compare wait *charges* over the recorder's own read intervals, per input."""
    measured = summarize(take, include_reads=True)
    continuous = "discontinuity" not in take
    if not continuous and (take["stage"] != "profile" or "cycles" in take):
        raise ValueError("conflicting clock status")
    result = dict(continuous_clock=continuous, shared=measured["shared"], unmatched=measured["unmatched"],
                  events=[], capture_excess_frames=0)
    for event in measured["events"]:
        size = event["frames"]
        if type(size) is not int or size <= 0:
            raise ValueError("invalid shared packet period")
        row = dict(start=event["start"], frames=size)
        # summarize has checked identical spacing and return time whenever
        # both signals belong to unambiguous adjacent cycles on both routes.
        if all("spacing_ns" in event[n] for n in INPUTS):
            row["driver_spacing_ns"] = event["system"]["spacing_ns"]
        for name in INPUTS:
            sample = event[name]
            i = sample["index"]
            gap = take["cycles"][name]["gaps"][i]
            packet = take["paired_workers"]["packets"][name][i]
            (a, b), (c, d) = packet["samples_ns"]
            if any(type(n) is not int for n in (a, b, c, d)) or not a <= b < c <= d:
                raise ValueError("invalid recorder read boundaries")

            def label(worker):
                lo, hi = packet["read"][worker]
                if (any(type(n) is not int or n < 0 for n in (lo, hi) if n is not None)
                        or None not in (lo, hi) and lo > hi):
                    raise ValueError("invalid paired wait bounds")
                if lo is not None and lo*RATE >= size*NS:
                    return "long"
                if hi is not None and hi*RATE < size*NS:
                    return "short"
                return "unknown"

            if packet["read"]["pair"] != label("server")+"_"+label("capture"):
                raise ValueError("inconsistent paired read classification")
            lo, hi = packet["read"]["server"]
            wait = sample["wait_ns"]
            minimum = None if hi is None else wait-hi
            maximum = None if lo is None else wait-lo
            xrun = gap["xrun_delta"]
            if xrun is not None and (type(xrun) is not int or xrun < 0):
                raise ValueError("invalid xrun observation")
            row[name] = dict(capture_ns=wait, server_ns=[lo, hi], capture_minus_server_ns=[minimum, maximum],
                             xrun_delta=xrun, after_driver_min_ns=sample["after_driver_min_ns"],
                             both_driver_signals_inside=sample.get("both_inside"),
                             input_residual_ns=sample.get("input_residual_ns"),
                             input_spacing_ns=sample.get("input_spacing_ns"),
                             both_input_signals_inside=sample.get("inputs_inside"),
                             prior_in_ready=sample.get("prior_in_ready"),
                             return_in_final=sample.get("return_in_final"),
                             exit_to_dequeue_ns=sample["dequeue_minus_exit_ns"])
        # A shared worker can service both routes in a single poll. Never
        # add waits or count the same mix frames twice.
        minima = [row[n]["capture_minus_server_ns"][0] for n in INPUTS]
        if all(n is not None and n*RATE >= size*NS for n in minima):
            result["capture_excess_frames"] += size
        result["events"].append(row)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--summary", action="store_true",
                         help="group each input by wait length and keep unmatched observations separate")
    options.add_argument("--worker-waits", action="store_true",
                         help="bound the worker wait difference over each recorder read interval")
    options.add_argument("--recorder-peers", action="store_true",
                         help="locate single-input losses and peer PCM using only the recorder clock")
    options.add_argument("--signal-windows", action="store_true",
                         help="compare notifications even where the external counter reader missed the interval")
    args = parser.parse_args()
    data = json.loads(args.report.read_text(encoding="utf-8"))
    analyze = (recorder_peer_returns if args.recorder_peers else
               signal_windows if args.signal_windows else worker_waits if args.worker_waits
               else delivery_summary if args.summary else summarize)
    print(json.dumps([analyze(take) for take in data["takes"]], separators=(",", ":")))
