"""Join compact recorder gaps to unambiguous follower counters during the worker sample."""
from collections import Counter, defaultdict, namedtuple
import json

from compact_gaps import INPUTS, WAITS, callback_window
from lite_steady_edges import adjacent_returns, scope
from pipewire_cycles import ticks
from probe_drivers import verify
from probe_relink import trace_timing
from worker_trace_pair import NODES


def wait_classes(text, name, edges, detailed):
    from pipewire_cycles import native_poll_timing

    _, timing, spans = trace_timing(text, name, detailed)
    lines = [line for line in text.splitlines() if line.startswith(f"{name} gap poll:")]
    for edge, (prior, dequeue, delivery) in zip(edges[:detailed], timing, strict=True):
        edge["intervals_ns"] = dequeue, delivery
        wait = edge["wait_ns"]
        edge["wait_class"] = "U" if wait is None else "L" if wait*48000 >= prior*10**9 else "S"
    if lines:
        for i, (edge, (prior, _, _), span, line) in enumerate(
                zip(edges[:detailed], timing, spans, lines, strict=True)):
            poll = native_poll_timing(line, name, i, span)
            edge["callback"] = callback_window(poll, prior)
            edge["return_poll"] = poll


def check_return_transfer(edge, prior):
    """The detailed gap and the preceding rejection sample share one delivery."""
    if prior is None:
        return
    if "intervals_ns" in edge:
        if (edge["intervals_ns"] != (prior["dequeue_ns"], prior["delivery_ns"])
                or edge["wait_ns"] != prior["wait_ns"]):
            raise ValueError("return timing disagrees with the gap")
    elif "frames" in edge:
        # Repeat pairs require a gap exactly one packet wide.
        wait = prior["wait_ns"]
        kind = "U" if wait is None else "L" if wait*48000 >= edge["frames"]*10**9 else "S"
        poll = edge.get("return_poll")
        if poll and poll["before_final_poll_ns"]+poll["until_dequeue_ns"] > prior["dequeue_ns"]:
            raise ValueError("return poll exceeds compact dequeue interval")
        if edge["wait_class"] != kind:
            raise ValueError("return wait disagrees with compact gap")
    if "callback" in edge and ((edge["callback"] or {}).get("to_dequeue_ns")
                               != prior["callback_to_dequeue_ns"]):
        raise ValueError("return callback disagrees with the gap")


def rejection_tick(match, observed):
    """The next delivery need not occur on the next scheduled driver tick."""
    if isinstance(match, str) or not observed:
        return "unknown"
    if len(observed) != 1:
        return "ambiguous"
    index, = observed
    _, right = match
    if index == right:
        return "same"
    if index == right+1:
        return "next"
    return "earlier" if index < right else "later"


def route_counters(cycles, peer):
    """The peer shares the driver. An optional driver reading can be absent, never inferred."""
    result = dict(peer=[c["inputs"][peer] for c in cycles], driver=[c.get("driver_xruns") for c in cycles])
    for values in result.values():
        known = [v for v in values if v is not None]
        if any(new < old for old, new in zip(known, known[1:])):
            raise ValueError("counter reset on shared driver")
    return result


def route_window(route, match):
    if isinstance(match, str):
        return None
    first, last = match
    # Check every sample, not just the two endpoints. The next transition
    # can still be intact when an interior driver reading is absent.
    def delta(values, a, b):
        return None if None in values[a:b+1] else values[b]-values[a]

    return {key: dict(during=delta(values, first, last), following=delta(values, last, last+1))
            for key, values in route.items()}


def schedule_repeats(cycles, by_frame, edges, counts, owned, shared, node):
    """Census of equal driver timestamps, independent of packet or mixer loss."""
    from bisect import bisect_left, bisect_right

    starts, frames = [], []
    for i in range(1, len(cycles)):
        if cycles[i-1]["stamp"] == cycles[i]["stamp"]:
            if not starts or cycles[starts[-1]]["stamp"] != cycles[i]["stamp"]:
                starts.append(i-1)
                frames.append(ticks(cycles[i]["stamp"]))
    if not starts:
        return []

    # Multiple observations can round to the same tick. Use an exact stamp
    # for grouping but the packet clock's 48 kHz resolution for matching.
    links = [[] for _ in starts]
    for gap, edge in enumerate(edges):
        low, high = sorted((edge["before"], edge["after"]))
        for k in range(bisect_left(frames, low), bisect_right(frames, high)):
            links[k].append(gap)

    rows = []
    for start, tick, gaps in zip(starts, frames, links, strict=True):
        end = start+1
        while end+1 < len(cycles) and cycles[end+1]["stamp"] == cycles[start]["stamp"]:
            end += 1
        flanked = (start > 0 and end+1 < len(cycles)
                   and cycles[end+1]["sequence"]-cycles[start-1]["sequence"] == end-start+2)
        row = dict(start=start, observations=end-start+1, flanked=flanked,
                   xruns=counts[end]-counts[start], relation="multiple" if gaps else "none")
        if flanked:
            row["triggers"] = trigger_spacing(cycles, start, end, node)
        if len(gaps) == 1:
            gap, = gaps
            edge = edges[gap]
            row["gap"] = gap
            if tick in (edge["before"], edge["after"]):
                row["relation"] = "endpoint"
            else:
                span = endpoint_span(cycles, by_frame, edge)
                if span and span[0] == span[1] and span[2] == span[3]:
                    row.update(relation="inside", wait=WAITS[edge["wait_class"]],
                               loss="shared" if shared[gap] else "input" if owned[gap] else "none")
                else:
                    row["relation"] = "unresolved"
        rows.append(row)
    return rows


def link_repeat_deliveries(groups, cycles, by_frame, edges, events):
    """Associate observed ticks with packet IDs, never with an individual profiler sample."""
    if not events or not groups:
        return
    matches = defaultdict(list)
    for packet, event in events.items():
        gap = event["gap"]
        edge = edges[gap]
        if packet != edge["packet_index"]+1:
            raise ValueError("repeat packet does not follow its return")
        for offset, role, tick in ((-2, "prior", edge["before"]), (-1, "return", edge["after"]),
                                   (0, "rejected", event["cycle"])):
            matches[tick].append(dict(gap=gap, packet=packet+offset, role=role))
    for row in groups:
        tick = ticks(cycles[row["start"]]["stamp"])
        if tick in matches:
            # Other nanosecond stamps can round to the same packet tick.
            row["tick_observations"] = len(by_frame[tick])
            row["deliveries"] = matches[tick]


def compare(name, node, cycles, edges, packets, ranges, events=None, zero_returns=None, route=None):
    by_frame = defaultdict(list)
    for i, cycle in enumerate(cycles):
        by_frame[ticks(cycle["stamp"])].append(i)
        if i and cycle["sequence"] <= cycles[i-1]["sequence"]:
            raise ValueError("unordered profiler sequence")
    counts = [c["inputs"][node] for c in cycles]
    owned = Counter()
    shared = Counter()
    for part in ranges:
        if name in part and len(part[name]["gaps"]) == 1:
            owner, = part[name]["gaps"]
            owned[owner] += part["frames"]
            if all(key in part for key in INPUTS):
                shared[owner] += part["frames"]
    scopes = Counter()
    windows = {}
    pairs = [] if events is not None else None
    zeros = [] if zero_returns is not None else None
    rows = []
    for i, edge in enumerate(edges):
        match = scope(cycles, by_frame, edge["before"], edge["after"])
        row = dict(packet_index=edge["packet_index"])
        rows.append(row)
        if isinstance(match, str):
            row["scope"] = match
            state = "unknown"
        else:
            left, right = match
            during = counts[right]-counts[left]
            after = counts[right+1]-counts[right]
            row.update(scope="matched", ticks=match, xruns=during, next_xruns=after)
            state = ("both" if after else "during") if during else ("after" if after else "neither")
        scopes[row["scope"]] += 1
        wait = WAITS[edge["wait_class"]]
        # Only the first delivery of an accepted stereo zero run belongs
        # to this raw gap. The following tick need not be its next packet.
        if zero_returns and (zero := zero_returns.get(edge["packet_index"])) is not None:
            change, clock = "unknown", None
            if row["scope"] == "matched":
                change = "rise" if row["xruns"] else "flat"
            elif row["scope"] in ("irregular", "ambiguous"):
                change, clock = endpoint_change(cycles, counts, by_frame, edge)
            zeros.append(dict(gap=i, empty=zero["empty"], packets=zero["count"],
                              successor=zero["following"], source=zero["source"],
                              gap_frames=edge["frames"], missing=owned[i], shared=shared[i],
                              wait=wait, wait_ns=edge.get("wait_ns"), scope=row["scope"],
                              during=row.get("xruns"), following=row.get("next_xruns"),
                              change=change, irregularity=clock))
            if route is not None:
                zeros[-1]["route"] = route_window(route, match)
        if events and (event := events.get(edge["packet_index"]+1)) is not None:
            if event["gap"] != i or edge["packet_index"]+1 >= packets:
                raise ValueError("repeat follows a different delivery")
            # The three delivery clocks are available even outside the
            # profiler sample. Equal ticks don't imply a unique graph cycle.
            clock = dict(packet=edge["packet_index"]+1,
                         return_step=edge["after"]-edge["before"],
                         rejected_step=event["cycle"]-edge["after"],
                         observations=[len(by_frame.get(t, ())) for t in
                                       (edge["before"], edge["after"], event["cycle"])])
            pairs.append(dict(gap=i, deliveries=clock, wait=wait, scope=row["scope"], during=row.get("xruns"),
                              following=row.get("next_xruns"), intact=event["intact"],
                              rejection_tick=rejection_tick(match, by_frame.get(event["cycle"])),
                              dispatch=event["dispatch"], channels=event["channels"],
                              alignment=event["alignment"], prior_missing=event["prior"], repeated_missing=event["repeated"]))
            if "clocks" in event:
                pairs[-1]["clocks"] = event["clocks"]
            if "transfers" in event:
                check_return_transfer(edge, event["transfers"]["prior"])
                pairs[-1]["transfers"] = event["transfers"]
            if route is not None:
                pairs[-1]["route"] = route_window(route, match)
            if "source" in event:
                pairs[-1]["source"] = event["source"]
        bucket = windows.setdefault(wait, {})
        item = bucket.setdefault(state, dict(gaps=0, missing=0))
        item["gaps"] += 1
        item["missing"] += owned[i]

    # A following cycle can also be part of another gap. Deduplicate
    # increments separately from the per-gap association counts.
    parts = adjacent_returns(rows, 0, packets, counts)
    changes = {k: parts[k] for k in ("interval_only", "shared", "following_only", "remainder")}
    if sum(changes.values()) != counts[-1]-counts[0]:
        raise ValueError("unaccounted follower xrun delta")
    if events is not None and len(pairs) != len(events):
        raise ValueError("unmatched repeat deliveries")
    if zeros is not None and len(zeros) != len(zero_returns):
        raise ValueError("unmatched zero returns")
    groups = schedule_repeats(cycles, by_frame, edges, counts, owned, shared, node)
    link_repeat_deliveries(groups, cycles, by_frame, edges, events)
    return dict(scopes=dict(scopes), windows=windows, increments=changes, repeat_windows=pairs,
                zero_windows=zeros, schedule_repeats=groups)


def clock_history(records, lower, upper, graph, profile):
    # The worker sample must match its exact slice of the full history,
    # including optional driver state and timing observations.
    return verify(records, lower, upper, graph, profile, sequence=True, repeated=True,
                  driver_counts=True, driver_observations=True, capture_wakes=True)


def observed_clocks(records, graph):
    """Include startup and shutdown only where the same capture followers were observed."""
    stamp = lower = upper = None
    for item in records:
        kind = item.get("type")
        if kind == "info":
            stamp = None
        elif kind == "clock":
            stamp = item.get("nsec")
        elif kind == "follower" and item.get("name") in NODES:
            if type(stamp) is not int or stamp < 0:
                raise ValueError("capture follower without driver time")
            lower = stamp if lower is None else min(lower, stamp)
            upper = stamp if upper is None else max(upper, stamp)
    if lower is None:
        raise ValueError("no capture observations")
    # As in period-switch trials, one node can appear before its peer.
    # Never use cycles without that input to establish an xrun count.
    history = clock_history(records, lower, upper, graph, dict(separate="shared", switch=True))
    return {name: [c for c in history[name] if node in c["inputs"]]
            for name, node in zip(INPUTS, NODES, strict=True)}


def endpoint_span(history, by_frame, edge):
    """Return the outer and inner endpoint pairs only with complete flanking samples."""
    left, right = by_frame.get(edge["before"]), by_frame.get(edge["after"])
    if not left or not right or left[-1] >= right[0]:
        return None
    a, b = left[0], right[-1]
    # Missing observations at either end might round to a boundary tick.
    # Require consecutive samples strictly beyond both endpoints as well.
    if (not a or b+1 == len(history)
            or history[b+1]["sequence"]-history[a-1]["sequence"] != b-a+2):
        return None
    return a, left[-1], right[0], b


def counter_change(counts, span):
    if span is None:
        return "unknown"
    a, start, stop, b = span
    low = counts[stop]-counts[start]
    high = counts[b]-counts[a]
    return "rise" if low else "possible" if high else "flat"


def endpoint_change(history, counts, by_frame, edge):
    """Bound the gap itself, excluding the follow-up cycle used by scope()."""
    span = endpoint_span(history, by_frame, edge)
    if span is None:
        return "unknown", "unbounded"
    a, start, stop, b = span
    state = counter_change(counts, span)
    if a != start or stop != b:
        return state, "repeated_endpoint"
    # Classify timestamp spacing between the endpoints. The first
    # irregular step can also occur only after the return.
    signs = set()
    for i in range(a, b):
        elapsed = ticks(history[i+1]["stamp"])-ticks(history[i]["stamp"])
        difference = elapsed-history[i]["duration"]
        if difference:
            signs.add("wide" if difference > 0 else "short")
    if not signs:
        return state, "following"
    return state, next(iter(signs)) if len(signs) == 1 else "mixed"


DriverRepeat = namedtuple("DriverRepeat", "step same_cycle recovery status signal awake")


FollowerRepeat = namedtuple("FollowerRepeat", "step status signal awake completion")
Completion = namedtuple("Completion", "state steps wake service total")


def follower_report(pair):
    row = pair._asdict()
    if pair.completion is not None:
        row["completion"] = pair.completion._asdict()
    return row


def unsigned_clock(value):
    return type(value) is int and 0 <= value < 2**64

def recovery_flag(cycle):
    flags = cycle.get("flags")
    return bool(flags & 2) if unsigned_clock(flags) else None


def node_observation(cycle, node):
    return inspect_activation(cycle, node)[:5]


def inspect_activation(cycle, node):
    """Return only ordered timestamps and the first reason for rejecting a reading."""
    from driver_recovery import STATES

    row = (cycle.get("driver_observation", {}) if node is None
           else cycle.get("followers", {}).get(node, {}))
    recovery = recovery_flag(cycle)
    status = row.get("status")
    if status not in STATES:
        status = "unknown"
    signal, awake, finish = (row.get(k) for k in ("signal", "awake", "finish"))

    def issue(field, value):
        if value is None or type(value) is int and value == 0:
            return field+"_missing"
        if not unsigned_clock(value):
            return field+"_invalid"
        if abs(value-cycle["stamp"]) > 10**9:
            return field+"_out_of_window"
        return None

    # Pending nodes may still hold a wake or completion from a previous run.
    if status not in ("triggered", "awake", "finished"):
        return recovery, status, None, None, None, None
    problem = issue("signal", signal)
    if problem:
        return recovery, status, None, None, None, problem
    if status == "triggered":
        return recovery, status, signal, None, None, None
    problem = issue("wake", awake)
    if problem or awake < signal:
        return recovery, status, signal, None, None, problem or "wake_before_signal"
    if status == "awake":
        return recovery, status, signal, awake, None, None
    problem = issue("finish", finish)
    if problem or finish < awake:
        return recovery, status, signal, None, None, problem or "finish_before_wake"
    return recovery, status, signal, awake, finish, None


ReturnWake = namedtuple("ReturnWake", "driver_to_callback follower")


def follower_phase(low, high, wake, finish):
    follower = "unavailable"
    if finish is not None:
        if high < wake:
            follower = "before"
        elif low > finish:
            follower = "after"
        elif wake <= low and high <= finish:
            follower = "inside"
        else:
            follower = "uncertain"
    return follower


WakeFollow = namedtuple("WakeFollow", "status signal next_state phase clock_issue")


def follow_return(history, index, node, edge):
    """Look one observation ahead only for the very same pending activation."""
    from pipewire_cycles import cycle_reference_ns

    if index is None:
        return WakeFollow(None, None, "unmatched", None, None)
    current = history[index]
    recovery, status, signal, awake, finish, issue = inspect_activation(current, node)
    if recovery is not False or signal is None:
        return WakeFollow(status, None, "unavailable", None, issue)
    sample = edge.get("callback") or {}
    bounds = sample.get("from_reference_ns", sample.get("from_cycle_ns"))
    relative = None
    if bounds is not None:
        reference = cycle_reference_ns(edge["after"])
        low, high = reference+bounds[0], reference+bounds[1]
        relative = "before" if high < signal else "at_or_after" if low >= signal else "uncertain"

    def result(state, phase=None):
        return WakeFollow(status, relative, state, phase, issue)

    if finish is not None:
        return result("current_finished")
    if status != "triggered" and awake is None:
        return result("invalid")
    if index+1 == len(history) or history[index+1]["sequence"] != current["sequence"]+1:
        return result("disconnected")
    following = history[index+1]
    recovery, state, later, wake, end = node_observation(following, node)
    if recovery is not False or later is None:
        return result("unavailable")
    if later != signal:
        return result("changed")
    if awake is not None and awake != wake:
        return result("conflict")
    if end is None:
        return result("pending" if state == "triggered" or wake is not None else "invalid")
    return result("finished", follower_phase(low, high, wake, end) if bounds is not None else None)


def return_wake(cycle, node, edge):
    """Compare the local return callback with this observation's driver and input wakes."""
    from pipewire_cycles import cycle_reference_ns

    if cycle is None:
        return ReturnWake("unmatched", None)
    if recovery_flag(cycle) is not False:
        # On recovery the driver can carry the forced completion time.
        return ReturnWake("recovery" if recovery_flag(cycle) else "unknown_flags", None)
    callback = edge.get("callback") or {}
    if "from_cycle_ns" not in callback:
        return ReturnWake("no_callback", None)
    prior = callback["prior_frames"]
    lo, hi = callback.get("from_reference_ns", callback["from_cycle_ns"])
    if (type(prior) is not int or prior <= 0 or type(lo) is not int or type(hi) is not int
            or lo > hi or ticks(cycle["stamp"]) != edge["after"]):
        raise ValueError("invalid return callback bounds")
    # Restore the same integer that ClockAnchor.offset subtracted. This
    # cancels the tick rounding, leaving the original clock-read uncertainty.
    reference = cycle_reference_ns(edge["after"])
    low, high = reference+lo, reference+hi
    _, _, _, wake, finish = node_observation(cycle, node)
    follower = follower_phase(low, high, wake, finish)
    _, _, _, driver, _ = node_observation(cycle, None)
    if driver is None:
        delay = "no_wake"
    elif high < driver:
        delay = "early"
    elif low < driver:
        delay = "uncertain"
    elif (low-driver)*48000 >= prior*10**9:
        delay = "reached"
    elif (high-driver)*48000 < prior*10**9:
        delay = "below"
    else:
        delay = "uncertain"
    return ReturnWake(delay, follower)


PriorActivation = namedtuple("PriorActivation", "state phase retained")


def prior_activation(history, index, node, edge):
    """Test overlap with an independently observed earlier activation, not ownership."""
    from pipewire_cycles import cycle_reference_ns

    def unknown(reason):
        return PriorActivation(reason, None, None)

    if index is None or index == 0:
        return unknown("unmatched")
    prior, current = history[index-1:index+1]
    if current["sequence"] != prior["sequence"]+1:
        return unknown("disconnected")
    before, status, old, wake, finish = node_observation(prior, node)
    after, _, new, _, _ = node_observation(current, node)
    if before is not False or after is not False:
        return unknown("unavailable")
    if new is None or old is None:
        return unknown("no_signal")
    if new <= old:
        return unknown("same" if new == old else "reversed")
    if finish is None:
        return unknown("pending" if status in ("triggered", "awake") else "invalid")

    # Even invalid and pending observations can retain the preceding raw fields.
    # Compare them for equality only. Never reuse them to time the new signal.
    row = current["followers"][node]
    def retained(field, value):
        return unsigned_clock(row.get(field)) and row[field] == value

    keep = ("none", "wake", "finish", "both")[retained("awake", wake)+2*retained("finish", finish)]
    sample = edge.get("callback") or {}
    bounds = sample.get("from_reference_ns", sample.get("from_cycle_ns"))
    phase = None
    if bounds is not None:
        base = cycle_reference_ns(edge["after"])
        phase = follower_phase(base+bounds[0], base+bounds[1], wake, finish)
    return PriorActivation("overlap" if finish > new else "ordered", phase, keep)


GapStart = namedtuple("GapStart", "driver input wait_remaining", defaults=[None])


def wait_remaining(low, high, frames):
    """Bound the wall time left inside the SPA wait, not the thread's runnable time."""
    if (any(type(x) is not int for x in (low, high, frames))
            or not 0 < low <= high or frames <= 0):
        raise ValueError("invalid remaining wait bounds")
    threshold = frames*10**9
    if low*48000 >= threshold:
        return "reached"
    return "below" if high*48000 < threshold else "uncertain"


def gap_start(history, span, node, edge):
    """Locate the first missing tick's signals on the prior dispatch to return timeline."""
    from pipewire_cycles import cycle_reference_ns

    def absent(reason):
        return GapStart(reason, reason)

    if span is None:
        return absent("unmatched")
    sample = edge.get("callback")
    poll = edge.get("return_poll")
    if not sample or not poll:
        return absent("no_timing")
    first, _, _, last = span
    start = first+1
    expected = edge["before"]+sample["prior_frames"]
    if (start >= last or ticks(history[start]["stamp"]) != expected
            or ticks(history[start+1]["stamp"]) <= expected):
        return absent("no_start")
    previous, current = history[first], history[start]
    if any(recovery_flag(c) is not False for c in (previous, current)):
        return absent("unavailable")

    # All offsets below are relative to the final poll entry. Intervening
    # iterations belong to the interval before that entry, not the SPA wait.
    low, high = sample["from_reference_ns"]
    until = poll["until_dequeue_ns"]
    first_callback = poll["until_first_process_ns"]
    local = until-sample["to_dequeue_ns"]
    before = poll["before_final_poll_ns"]
    if (low > high or not 0 <= first_callback <= local <= until
            or local-first_callback != sample["after_first_ns"]
            or ("intervals_ns" in edge and before+until > edge["intervals_ns"][0])):
        raise ValueError("inconsistent gap start timeline")
    reference = cycle_reference_ns(edge["after"])+low-local
    phases = poll.get("spa_phases")

    def stage(offset):
        if offset < -before:
            return "before_dispatch"
        if offset < 0:
            return "before_poll"
        if offset < first_callback:
            if phases is None:
                return "in_poll"
            wait = phases["before"]["wall_ns"]
            if offset < wait:
                return "before_wait"
            if offset < wait+phases["wait"]["wall_ns"]:
                return "in_wait"
            return "after_wait"
        if offset < local:
            return "before_input"
        if offset < until:
            return "in_callback"
        return "after_dequeue"

    def locate(route):
        older = node_observation(previous, route)[2]
        signal = node_observation(current, route)[2]
        if older is None or signal is None:
            return "no_signal"
        if signal <= older:
            return "same" if signal == older else "reversed"
        offset = signal-reference
        result = stage(offset)
        return result if stage(offset-(high-low)) == result else "uncertain"

    driver = locate(None)
    remaining = None
    if driver == "in_wait":
        # Both ends of the clock bracket put this signal inside the same
        # wait. Restore its end time using the local input callback anchor.
        end = phases["before"]["wall_ns"]+phases["wait"]["wall_ns"]
        shortest = reference+end-node_observation(current, None)[2]
        remaining = wait_remaining(shortest, shortest+high-low, sample["prior_frames"])
    return GapStart(driver, locate(node), remaining)


NextSignal = namedtuple("NextSignal", "driver input")


def next_signal(history, index, node, edge):
    """Compare one callback and its dequeue with each adjacent advancing signal."""
    from pipewire_cycles import cycle_reference_ns

    def unknown(reason):
        return NextSignal(reason, reason)

    if index is None:
        return unknown("unmatched")
    if index+1 >= len(history):
        return unknown("disconnected")
    current, following = history[index:index+2]
    if following["sequence"] != current["sequence"]+1:
        return unknown("disconnected")
    if any(recovery_flag(c) is not False for c in (current, following)):
        return unknown("unavailable")
    sample = edge.get("callback") or {}
    bounds = sample.get("from_reference_ns", sample.get("from_cycle_ns"))
    delay = sample.get("to_dequeue_ns")
    if bounds is None or delay is None:
        return unknown("no_callback")
    low, high = bounds
    if (type(low) is not int or type(high) is not int or low > high or not unsigned_clock(delay)
            or ticks(current["stamp"]) != edge["after"]):
        raise ValueError("invalid callback to dequeue window")
    base = cycle_reference_ns(edge["after"])

    def compare(name):
        earlier = node_observation(current, name)[2]
        later = node_observation(following, name)[2]
        if earlier is None or later is None:
            return "no_signal"
        if later <= earlier:
            return "same" if later == earlier else "reversed"
        offset = later-base
        if high+delay < offset:
            return "dequeued_before"
        if low >= offset:
            return "callback_at_or_after"
        if high < offset <= low+delay:
            return "during_transfer"
        return "uncertain"

    return NextSignal(compare(None), compare(node))


def rejection_observations(history, by_frame, node, edge, row):
    """Project the callback interval to the rejected delivery's own graph reference."""
    from pipewire_cycles import cycle_reference_ns

    unmatched = (ReturnWake("unmatched", None), PriorActivation("unmatched", None, None),
                 NextSignal("unmatched", "unmatched"))
    step = (row.get("deliveries") or {}).get("rejected_step")
    if step is None or not edge["unique_clock"]:
        return unmatched
    origin = edge["after"]
    target = origin+step
    first, last = by_frame.get(origin, ()), by_frame.get(target, ())
    if len(first) != 1 or len(last) != 1:
        return unmatched
    i, j = first[0], last[0]
    # A repeated packet start may refer to the same graph sample. Do not
    # advance to the next profiler cycle unless its clock actually matches.
    if (j < i or j+1 == len(history)
            or history[j+1]["sequence"]-history[i]["sequence"] != j+1-i):
        return unmatched
    transfers = row.get("transfers") or {}
    elapsed = (transfers.get("steps") or {}).get("callback_ns")
    sample = edge.get("callback")
    if elapsed is None or not sample:
        return (ReturnWake("no_callback", None), prior_activation(history, j, node, {}),
                next_signal(history, j, node, {}))
    prior, current = transfers["prior"], transfers["current"]
    if (not unsigned_clock(elapsed) or prior["callback_to_dequeue_ns"] != sample["to_dequeue_ns"]
            or current["callback_to_dequeue_ns"] is None or current["same_dispatch"]
            or elapsed != current["dequeue_ns"]+sample["to_dequeue_ns"]-current["callback_to_dequeue_ns"]):
        raise ValueError("invalid rejection callback interval")
    offset = elapsed + cycle_reference_ns(origin) - cycle_reference_ns(target)
    bounds = [t+offset for t in sample.get("from_reference_ns", sample["from_cycle_ns"])]
    observation = dict(after=target, callback=dict(from_cycle_ns=bounds, prior_frames=sample["prior_frames"],
                                                   to_dequeue_ns=current["callback_to_dequeue_ns"]))
    return (return_wake(history[j], node, observation), prior_activation(history, j, node, observation),
            next_signal(history, j, node, observation))


def trigger_spacing(cycles, start, end, node):
    """Compare adjacent submissions, without inferring an unobserved completion."""
    last, following = cycles[end], cycles[end+1]
    step = last["duration"]

    def periods(ns):
        if ns < 0:
            return "early"
        return ("below", "one", "multiple")[min(2, ns*48000//(step*10**9))]

    flags = [recovery_flag(row) for row in cycles[start:end+1]]
    recovery = True if any(flags) else None if None in flags else False
    _, _, signal, _, _ = node_observation(last, node)
    _, _, after, _, _ = node_observation(following, node)
    interval = None
    if signal is not None and after is not None:
        interval = "earlier" if after < signal else "same" if after == signal else periods(after-signal)
    return dict(recovery=recovery, step_frames=ticks(following["stamp"])-ticks(last["stamp"]),
                duration=step, offset=periods(signal-last["stamp"]) if signal is not None else None,
                interval=interval)


def repeated_driver(history, first, last, *, node=None):
    """Describe equal scheduled times without exporting clock or signal values."""
    def read(cycle):
        return node_observation(cycle, node)

    def direction(a, b):
        if a is None or b is None:
            return None
        return "same" if a == b else "advanced" if b > a else "earlier"

    def completion(start, signal):
        # Follow one invocation only. Never borrow timestamps from the next
        # signal, or search beyond the packet that closes the gap.
        period = history[start]["duration"]*10**9

        def classify(delay):
            return "reached" if delay*48000 >= period else "below"

        for j in range(start, last+1):
            _, status, current, wake, finish = read(history[j])
            steps = j-start
            change = direction(signal, current)
            if change != "same":
                return Completion(change or "unavailable", steps, None, None, None)
            if status == "finished":
                if finish is None:
                    return Completion("unavailable", steps, None, None, None)
                return Completion("finished", steps, classify(wake-signal),
                                  classify(finish-wake), classify(finish-signal))
        return Completion("pending", last-start, None, None, None)

    rows = []
    for i in range(first, last):
        left, right = history[i], history[i+1]
        if left["stamp"] != right["stamp"]:
            continue
        a, b = left.get("cycle"), right.get("cycle")
        same = a == b if unsigned_clock(a) and unsigned_clock(b) else None
        prior, state, signal, awake, _ = read(left)
        current, next_state, next_signal, next_awake, _ = read(right)
        changes = (state, next_state), direction(signal, next_signal), direction(awake, next_awake)
        if node is None:
            rows.append(DriverRepeat(i-first, same, (prior, current), *changes))
        else:
            end = i+1 == last or history[i+2]["stamp"] != right["stamp"]
            rows.append(FollowerRepeat(i-first, *changes, completion(i+1, next_signal) if end else None))
    return tuple(rows)


WideStep = namedtuple("WideStep", "step frames duration recovery before after")
NodePhase = namedtuple("NodePhase", "status signal awake finish")


def node_phase(cycle, node):
    """Bucket each valid observation relative to this cycle's own scheduled start."""
    _, status, signal, awake, finish = node_observation(cycle, node)

    def offset(value):
        if value is None:
            return None
        elapsed = value-cycle["stamp"]
        if elapsed < 0:
            return "early"
        periods = elapsed*48000//(cycle["duration"]*10**9)
        return ("below", "one", "multiple")[min(2, periods)]

    return NodePhase(status, offset(signal), offset(awake), offset(finish))


def wide_report(step):
    result = step._asdict()
    for key in ("before", "after"):
        result[key] = {name: phase._asdict() for name, phase in
                       zip(("driver", *INPUTS), result[key], strict=True)}
    return result


def wide_steps(history, first, last):
    """Use the same relative step numbers as the exact repeated timestamps."""
    result = []
    for i in range(first, last):
        a, b = history[i], history[i+1]
        distance = ticks(b["stamp"])-ticks(a["stamp"])
        if distance > a["duration"]:
            result.append(WideStep(i-first, distance, a["duration"], (recovery_flag(a), recovery_flag(b)),
                                   tuple(node_phase(a, node) for node in (None, *NODES)),
                                   tuple(node_phase(b, node) for node in (None, *NODES))))
    return tuple(result)


DriverSteps = namedtuple("DriverSteps", "normal repeated rounded short wide xruns")


def driver_steps(history, first, last):
    """Compare consecutive profiler observations, not inferred callback counts."""
    normal = repeated = rounded = short = wide = 0
    for i in range(first, last):
        cycle, following = history[i], history[i+1]
        distance = ticks(following["stamp"])-ticks(cycle["stamp"])
        if following["stamp"] == cycle["stamp"]:
            repeated += 1
        elif not distance:
            rounded += 1
        elif distance < cycle["duration"]:
            short += 1
        elif distance > cycle["duration"]:
            wide += 1
        else:
            normal += 1
    values = [cycle.get("driver_xruns") for cycle in history[first:last+1]]
    known = [v for v in values if v is not None]
    if any(b < a for a, b in zip(known, known[1:])):
        raise ValueError("driver counter reset in shared window")
    delta = None if None in values else values[-1]-values[0]
    return DriverSteps(normal, repeated, rounded, short, wide, delta)


def irregular_progress(history, by_frame, edge):
    """For one unique bracket, compare scheduled ticks with declared period lengths."""
    first, = by_frame[edge["before"]]
    last, = by_frame[edge["after"]]
    nominal = sum(history[i]["duration"] for i in range(first, last))
    net = edge["after"]-edge["before"]-nominal
    if net == 0:
        return "balanced"
    if net == edge["frames"]:
        return "equal_gap"
    return "shorter" if net < 0 else "longer"


def capture_bounds(history, by_frame, edge, start, end, node, peer):
    """Keep full capture evidence separate from the narrower worker interval."""
    span = endpoint_span(history, by_frame, edge)
    if span is None:
        return None
    a, left, right, b = span
    if b <= start:
        phase = "before"
    elif a >= end:
        phase = "after"
    elif start <= a and b <= end:
        phase = "worker"
    else:
        phase = "crossing"

    def bounds(key):
        values = [c["inputs"].get(key) if key else c.get("driver_xruns") for c in history[a:b+1]]
        known = [v for v in values if v is not None]
        if any(y < x for x, y in zip(known, known[1:])):
            raise ValueError("counter reset in capture interval")
        if None in values:
            return None
        return [values[right-a]-values[left-a], values[-1]-values[0]]

    return dict(phase=phase, repeated=a != left or right != b,
                capture=bounds(node), peer=bounds(peer), driver=bounds(None))


def loss_phases(name, node, history, worker, edges, ranges, *, windows=()):
    """Separate observed counter deltas from their possible overlap with mixed loss."""
    by_frame = defaultdict(list)
    counts = []
    for i, cycle in enumerate(history):
        if i and cycle["sequence"] <= history[i-1]["sequence"]:
            raise ValueError("unordered capture history")
        by_frame[ticks(cycle["stamp"])].append(i)
        counts.append(cycle["inputs"][node])
    if any(b < a for a, b in zip(counts, counts[1:])):
        raise ValueError("capture counter reset")
    for edge in edges:
        span = endpoint_span(history, by_frame, edge)
        edge["xrun_change"] = counter_change(counts, span)
        unique = span and span[0] == span[1] and span[2] == span[3]
        edge["unique_clock"] = bool(unique)
        edge["return_wake"] = return_wake(history[span[3]] if unique else None, node, edge)
        edge["wake_follow"] = follow_return(history, span[3] if unique else None, node, edge)
        edge["prior_activation"] = prior_activation(history, span[3] if unique else None, node, edge)
        edge["gap_start"] = gap_start(history, span if unique else None, node, edge)
        edge["next_signal"] = next_signal(history, span[3] if unique else None, node, edge)
        edge["wide_steps"] = wide_steps(history, span[0], span[3]) if unique else None
        edge["repeated_driver"] = repeated_driver(history, span[0], span[3]) if unique else ()
        if edge["repeated_driver"]:
            edge["follower"] = repeated_driver(history, span[0], span[3], node=node)
        if "source_coverage" in edge:
            edge["driver_progress"] = irregular_progress(history, by_frame, edge) if unique else None
            edge["driver_steps"] = driver_steps(history, span[0], span[3]) if unique else None
    start = next((i for i, c in enumerate(history) if c == worker[0]), None)
    if start is None or history[start:start+len(worker)] != worker:
        raise ValueError("worker sample disagrees with capture history")
    end = start+len(worker)-1
    if windows:
        peer, = (other for other in NODES if other != node)
        for row in windows:
            edge = edges[row["gap"]]
            row["capture_bounds"] = capture_bounds(history, by_frame, edge, start, end, node, peer)
            row["callback"] = edge.get("callback")
            if "rejection_tick" in row:
                row["return_wake"] = edge["return_wake"]._asdict()
                rejected, preceding, following = rejection_observations(history, by_frame, node, edge, row)
                row["return_next"] = edge["next_signal"]._asdict()
                row["rejected_next"] = following._asdict()
                row["rejected_wake"] = rejected._asdict()
                row["return_prior"] = edge["prior_activation"]._asdict()
                row["rejected_prior"] = preceding._asdict()
                # None leaves unresolved endpoints distinct from a bounded
                # interval in which no scheduled timestamp was repeated.
                row["wide_steps"] = ([wide_report(r) for r in edge["wide_steps"]]
                                     if edge["unique_clock"] else None)
                row["repeated_driver"] = ([r._asdict() for r in edge["repeated_driver"]]
                                          if edge["unique_clock"] else None)
                if edge["repeated_driver"]:
                    row["follower"] = [follower_report(r) for r in edge["follower"]]
    deltas = dict(before=counts[start]-counts[0], worker=counts[end]-counts[start],
                  after=counts[-1]-counts[end])
    buckets = {}
    changes = {}
    progress = {}
    channels = {}

    def count(item, part):
        item["missing"] += part["frames"]
        if all(key in part for key in INPUTS):
            item["shared"] += part["frames"]

    def charge(table, group, state, part):
        count(table.setdefault(group, {}).setdefault(state, dict(missing=0, shared=0)), part)

    for part in ranges:
        if name not in part:
            continue
        owners = part[name]["gaps"]
        phase = "unassigned"
        state = "multiple" if owners else "no_gap"
        if len(owners) == 1:
            edge = edges[owners[0]]
            period = "other"
            match = scope(history, by_frame, edge["before"], edge["after"])
            if isinstance(match, str):
                state = match
                if match in ("irregular", "ambiguous"):
                    change, kind = endpoint_change(history, counts, by_frame, edge)
                    charge(changes, kind, change, part)
                    if kind == "mixed":
                        period = "mixed"
                        clock = irregular_progress(history, by_frame, edge)
                        key = (change, clock, edge.get("source_step"))
                        item = progress.setdefault(key, dict(change=change, clock=clock, source=key[2],
                                                             missing=0, shared=0))
                        count(item, part)
            else:
                left, right = match
                # Both transitions up to the return and the very next
                # increment belong to this comparison. Split no boundary.
                stop = right+1
                if stop <= start:
                    phase = "before"
                elif left >= end:
                    phase = "after"
                elif start <= left and stop <= end:
                    phase = "worker"
                else:
                    phase = "crossing"
                state = "flat" if counts[left] == counts[stop] else "rise"
            if edge.get("source_step") == "unknown":
                prior, returned = edge["source_channels"]
                key = (period, prior, returned)
                item = channels.setdefault(key, dict(period=period, prior=prior, returned=returned,
                                                      missing=0, shared=0))
                count(item, part)
        charge(buckets, phase, state, part)
    return dict(extra_cycles=dict(before=start, after=len(history)-end-1),
                deltas=deltas, loss=buckets, endpoint_change=changes, progress=list(progress.values()),
                channel_edges=list(channels.values()))


def recovery_packets(track, edge):
    """Use the complete rejection inventory, never infer delivery from a profiler state."""
    if track.get("events") is None:
        return None
    p = edge["packet_index"]
    if not 0 < p < track["packets"]:
        raise ValueError("invalid recovery packet index")
    decisions = []
    for index in (p, p+1):
        if index == track["packets"]:
            decisions.append("end")
        elif index in track["events"]:
            if index not in track["rejected"]:
                raise ValueError("repeat missing from rejection inventory")
            decisions.append("repeat")
        else:
            decisions.append("rejected" if index in track["rejected"] else "accepted")
    return tuple(decisions)


def repeat_peer(name, peer, peer_track, edge, row, ranges):
    """Compare mixer positions independently of matching raw driver ticks."""
    start, width = edge["start"], edge["frames"]
    missing = shared = 0
    for part in ranges:
        if peer not in part:
            continue
        overlap = max(0, min(start+width, part["start"]+part["frames"])-max(start, part["start"]))
        missing += overlap
        if name in part:
            shared += overlap
    if shared > row["prior_missing"] or missing > width:
        raise ValueError("inconsistent peer overlap at rejected repeat")

    # A peer can lose these mix positions at different ticks. Only attach
    # packet decisions for a single gap with the same two driver endpoints.
    matches = [(i, g) for i, g in enumerate(peer_track["gaps"])
               if (g["before"], g["after"]) == (edge["before"], edge["after"])]
    gap = None
    if len(matches) == 1:
        i, other = matches[0]
        gap = dict(index=i, frames=other["frames"], wait=WAITS[other["wait_class"]],
                   packets=recovery_packets(peer_track, other))
    return dict(missing=missing, shared=shared, matches=len(matches), gap=gap)


def pair_repeats(result, tracks, ranges):
    """Require a unique gap in both directions before joining two rejected returns."""
    def indexed(name):
        return {r["gap"]: r for r in result[name]["repeat_windows"] or ()}

    system, mic = INPUTS
    other = indexed(mic)
    for i, a in indexed(system).items():
        match = a["peer"]["gap"]
        if not match or (b := other.get(match["index"])) is None:
            continue
        reverse = b["peer"]["gap"]
        if not reverse:
            continue
        if reverse["index"] != i or any(g["packets"] != ("accepted", "repeat") for g in (match, reverse)):
            raise ValueError("conflicting peer repeat decisions")
        edges = [tracks[name]["gaps"][r["gap"]] for name, r in zip(INPUTS, (a, b), strict=True)]
        for edge, row in zip(edges, (a, b), strict=True):
            if edge["packet_index"]+1 != row["deliveries"]["packet"]:
                raise ValueError("misidentified peer repeat")
        # The gap starts can be offset even on the same driver. Count
        # common missing mix positions only inside both raw gap intervals.
        left = max(e["start"] for e in edges)
        right = min(e["start"]+e["frames"] for e in edges)
        shared = sum(max(0, min(right, p["start"]+p["frames"])-max(left, p["start"]))
                     for p in ranges if system in p and mic in p)
        if shared > min(a["peer"]["shared"], b["peer"]["shared"]):
            raise ValueError("inconsistent paired repeat loss")
        offset = edges[1]["start"]-edges[0]["start"]
        delta = b["deliveries"]["rejected_step"]-a["deliveries"]["rejected_step"]
        for row, peer, sign in ((a, b, 1), (b, a, -1)):
            row["peer"]["repeat"] = dict(packet=peer["deliveries"]["packet"],
                                         start_offset=sign*offset, tick_offset=sign*delta,
                                         overlap=max(0, right-left), shared=shared)


def mix_positions(ranges, origin, points):
    """Split missing sample positions at both schedstat read brackets, even for irregular graph steps."""
    first, last = points
    times = (*first[:2], *last[:2])
    if (any(type(t) is not int or t < 0 for t in times)
            or not times[0] <= times[1] < times[2] <= times[3]):
        raise ValueError("invalid scheduling read brackets")
    # The mix is on the same rounded 48 kHz monotonic clock. Never infer
    # callback times or the location of an unanchored loss from a gap ID.
    if origin is not None:
        a, b, c, d = (ticks(t)-origin for t in times)
    result = {name: {} for name in INPUTS}
    cursor = 0
    for part in ranges:
        start, length = part["start"], part["frames"]
        if start < cursor or length <= 0 or not any(name in part for name in INPUTS):
            raise ValueError("invalid missing mix interval")
        cursor = start+length
        split = dict(unanchored=length)
        if origin is not None:
            before, left, right, after = (max(0, min(length, t-start)) for t in (a, b, c, d))
            split = dict(before=before, worker=right-left, after=length-after,
                         boundary=left-before+after-right)
        part["mix_positions"] = {k: n for k, n in split.items() if n}
        shared = all(name in part for name in INPUTS)
        for name in INPUTS:
            if name not in part:
                continue
            for phase, frames in part["mix_positions"].items():
                row = result[name].setdefault(phase, dict(missing=0, shared=0))
                row["missing"] += frames
                if shared:
                    row["shared"] += frames
    return result


def shared_losses(tracks, ranges):
    """Count common missing positions once, even if the input gaps have different owners."""
    def classify(part, name):
        owners = part[name]["gaps"]
        if len(owners) != 1:
            return ("multiple" if owners else "no_gap", "unknown", None)
        edge = tracks[name]["gaps"][owners[0]]
        ticks = edge["before"], edge["after"]
        return WAITS[edge["wait_class"]], edge["xrun_change"], ticks

    groups = Counter()
    positions = defaultdict(Counter)
    distances = defaultdict(Counter)
    for part in ranges:
        if not all(name in part for name in INPUTS):
            continue
        (sw, sx, s), (mw, mx, m) = (classify(part, name) for name in INPUTS)
        same = None if s is None or m is None else s == m
        source = None
        if s is not None:
            edge = tracks["system"]["gaps"][part["system"]["gaps"][0]]
            if "source_coverage" in edge:
                source = edge["source_coverage"], edge["driver_progress"]
        timing = None
        if same and source is not None:
            mic = tracks["microphone"]["gaps"][part["microphone"]["gaps"][0]]
            if edge["unique_clock"] and mic["unique_clock"]:
                callbacks = tuple((e.get("callback") or {}).get("period") for e in (edge, mic))
                repeated = edge["repeated_driver"]
                followers = None
                if repeated:
                    if repeated != mic["repeated_driver"]:
                        raise ValueError("inconsistent repeated driver observations")
                    followers = tuple((e["follower"], recovery_packets(tracks[name], e))
                                      for name, e in zip(INPUTS, (edge, mic), strict=True))
                wide = edge["wide_steps"]
                if wide != mic["wide_steps"] or len(wide) != edge["driver_steps"].wide:
                    raise ValueError("inconsistent wide driver observations")
                timing = edge["driver_steps"], callbacks, repeated, followers, wide
        evidence = []
        for name in INPUTS:
            indices = part[name]["gaps"]
            gap = tracks[name]["gaps"][indices[0]] if len(indices) == 1 else {}
            evidence.append(tuple((field, gap[field]) for field in
                                  ("return_wake", "wake_follow", "prior_activation", "next_signal", "gap_start")
                                  if gap.get(field) is not None))
        key = sw, sx, mw, mx, same, source, timing, tuple(evidence)
        groups[key] += part["frames"]
        if "mix_positions" in part:
            positions[key].update(part["mix_positions"])
        if "worker_distances" in part:
            split = part["worker_distances"]
            if sum(split.values()) != part["mix_positions"].get("worker", 0):
                raise ValueError("distance coverage disagrees with shared position")
            distances[key].update(split)
    rows = []
    for key, frames in groups.items():
        sw, sx, mw, mx, same, source, timing, evidence = key
        row = dict(system=dict(wait=sw, xruns=sx), microphone=dict(wait=mw, xruns=mx),
                   same_ticks=same, frames=frames)
        for name, observations in zip(INPUTS, evidence, strict=True):
            for field, observation in observations:
                row[name][field] = observation._asdict()
        if positions:
            if sum(positions[key].values()) != frames:
                raise ValueError("incomplete shared position coverage")
            row["mix_positions"] = dict(positions[key])
        if distances:
            if key not in distances or sum(distances[key].values()) != positions[key]["worker"]:
                raise ValueError("incomplete shared distance coverage")
            row["worker_distances"] = dict(distances[key])
        if source is not None:
            (step, spacing, zeros, skip, low, high), progress = source
            row["source"] = dict(step=step, zero_spacing=spacing, zero_packets=zeros, skipped=skip,
                                 absent=None if skip is None else [low, high], driver_progress=progress)
        if timing is not None:
            steps, callbacks, repeated, followers, wide = timing
            row["wide_steps"] = [wide_report(step) for step in wide]
            if repeated:
                row["repeated_driver"] = [pair._asdict() for pair in repeated]
                row["followers"] = {name: dict(observations=[follower_report(r) for r in observations],
                                             packets=decisions)
                                    for name, (observations, decisions) in zip(INPUTS, followers, strict=True)}
            row["driver"] = steps._asdict()
            row["callbacks"] = dict(zip(INPUTS, callbacks, strict=True))
        rows.append(row)
    return rows


def gap_counter(part, tracks, name):
    """A missing mix position need not have a unique raw gap on this input."""
    if name not in part:
        return None
    owners = part[name]["gaps"]
    if len(owners) != 1:
        return "multiple" if owners else "no_gap"
    return tracks[name]["gaps"][owners[0]]["xrun_change"]


def skip_distances(skips, ranges, bounds, *, tracks=None, evidence=None):
    """Partition worker losses by nearest skipped sample on the 48 kHz mix timeline."""
    from bisect import bisect_right
    from itertools import pairwise
    low, high = bounds
    starts = []
    cuts = {low, high}
    previous = None
    for start, stop in skips:
        if not low <= start < stop <= high or previous is not None and start < previous:
            raise ValueError("invalid skipped sample intervals")
        starts.append(start)
        cuts.update((start-256, start-128, start, stop, stop+128, stop+256))
        if previous is not None:
            # Last skipped sample on the left is previous-1. Keep an
            # equidistant sample separate rather than assigning it twice.
            middle = (previous-1+start)//2
            cuts.update((middle, middle+1))
        previous = stop

    def classify(frame):
        if not skips:
            return "no_skip"
        i = bisect_right(starts, frame)
        if i and frame < skips[i-1][1]:
            return "inside"
        after = frame-skips[i-1][1]+1 if i else float("inf")
        before = starts[i]-frame if i < len(skips) else float("inf")
        distance = min(after, before)
        if distance > 256:
            return "far"
        direction = "tie" if after == before else "after" if after < before else "before"
        return direction + ("_128" if distance <= 128 else "_256")

    if (tracks is None) != (evidence is None):
        raise ValueError("need both capture tracks and a distance counter")
    cuts = sorted(cuts)
    counts = {}
    for part in ranges:
        # Keep the split with the exact same gap owners and scheduler waits.
        # Include empty maps for losses entirely outside the worker sample.
        shared = all(name in part for name in INPUTS)
        if shared and tracks is not None:
            part["worker_distances"] = Counter()
        start = max(low, part["start"])
        stop = min(high, part["start"]+part["frames"])
        if start >= stop:
            continue
        channel = "shared" if shared else next(k for k in INPUTS if k in part)
        if tracks is not None:
            system, mic = (gap_counter(part, tracks, name) for name in INPUTS)
        i = bisect_right(cuts, start)
        edges = [start, *cuts[i:bisect_right(cuts, stop-1)], stop]
        for a, b in pairwise(edges):
            label = classify(a)
            if evidence is not None:
                evidence[label, system, mic] += b-a
                if shared:
                    part["worker_distances"][label] += b-a
            row = counts.setdefault(label, dict(system=0, microphone=0, shared=0))
            row[channel] += b-a
    return counts


def skipped_positions(worker, ranges, origin, frames, *, points=None, tracks=None):
    """Intersect observed driver skips and clear any prior worker classification."""
    from itertools import pairwise
    for part in ranges:
        part.pop("worker_distances", None)
    if origin is None:
        return None
    result = dict(disconnected=0, outside=0, windows={})
    skips = []
    cursor = 0
    for index, (a, b) in enumerate(pairwise(worker), 1):
        if b["sequence"] != a["sequence"]+1:
            result["disconnected"] += 1
            continue
        start = ticks(a["stamp"])+a["duration"]-origin
        stop = ticks(b["stamp"])-origin
        if stop <= start:
            continue
        if start < 0 or stop > frames:
            result["outside"] += 1
            continue
        skips.append((start, stop))
        following = worker[index+1] if index+1 < len(worker) else None
        if following is None or following["sequence"] != b["sequence"]+1:
            kind = "unknown"
        elif b["stamp"] == following["stamp"]:
            kind = "repeat"
        else:
            kind = "other"
        # Both series are ordered and internally disjoint. A single missing
        # range may extend into the next skipped interval.
        while cursor < len(ranges) and ranges[cursor]["start"]+ranges[cursor]["frames"] <= start:
            cursor += 1
        missing = shared = 0
        j = cursor
        while j < len(ranges) and ranges[j]["start"] < stop:
            part = ranges[j]
            covered = min(stop, part["start"]+part["frames"])-max(start, part["start"])
            missing += covered
            if all(key in part for key in INPUTS):
                shared += covered
            j += 1
        if not 0 <= shared <= missing <= stop-start:
            raise ValueError("invalid skipped interval coverage")
        row = result["windows"].setdefault(kind, dict(count=0, frames=0, missing=0, shared=0,
                                                      with_loss=0, with_shared=0))
        row["count"] += 1
        row["frames"] += stop-start
        row["missing"] += missing
        row["shared"] += shared
        row["with_loss"] += int(missing > 0)
        row["with_shared"] += int(shared > 0)
    if points is not None:
        first, last = points
        bounds = ticks(first[1])-origin, ticks(last[0])-origin
        evidence = Counter() if tracks is not None else None
        if result["outside"] or result["disconnected"]:
            result["distances"] = None
        else:
            result["distances"] = skip_distances(skips, ranges, bounds, tracks=tracks, evidence=evidence)
            if evidence is not None:
                result["xrun_distances"] = [
                    dict(distance=label, system=s, microphone=m, frames=n)
                    for (label, s, m), n in evidence.items()]
    return result


def analyze(raw, graph, points, text, sizes, summary, tracks, ranges, frames):
    from lite_mixer_onsets import mix_origin

    first, last = points
    origin = mix_origin(text, INPUTS)
    positions = mix_positions(ranges, origin, points)
    profile = dict(separate="shared")
    records = json.load(raw)
    outer = observed_clocks(records, graph)
    clocks = clock_history(records, first[1], last[0], graph, profile)
    if clocks["system"] != clocks["microphone"]:
        raise ValueError("expected a shared driver")
    result = {}
    for name, node in zip(INPUTS, NODES, strict=True):
        info = profile["drivers"][name]
        if info["span_ns"] < 55*10**9:
            raise ValueError("insufficient compact profiler coverage")
        edges = tracks[name]["gaps"]
        tracks[name]["packets"] = sizes[name]["packets"]
        wait_classes(text, name, edges, summary[name]["detailed"])
        peer, = (other for other in NODES if other != node)
        route = route_counters(clocks[name], peer)
        view = compare(name, node, clocks[name], edges, sizes[name]["packets"], ranges,
                       tracks[name]["events"], tracks[name].get("zero_returns"), route)
        pairs, counts = view["repeat_windows"], summary[name]["repeats"]
        if (pairs is None) != (counts is None) or pairs is not None and (
                len(pairs) != counts["pairs"]
                or sum(r["gap"] >= summary[name]["detailed"] for r in pairs) != counts["compact"]
                or any(sum(r[k] for r in pairs) != counts[k] for k in ("prior_missing", "repeated_missing"))):
            raise ValueError("inconsistent repeat profiler inventory")
        attributed = sum(item["missing"] for bucket in view["windows"].values() for item in bucket.values())
        losses = summary[name]["mix"]
        if attributed != sum(losses[k] for k in ("detailed", *WAITS.values())):
            raise ValueError("inconsistent ownership in compact profiler windows")
        windows = (view["zero_windows"] or []) + (pairs or [])
        phases = loss_phases(name, node, outer[name], clocks[name], edges, ranges, windows=windows)
        phases["mix_positions"] = positions[name]
        if (sum(v["missing"] for v in positions[name].values()) != sum(losses.values())
                or phases["deltas"]["worker"] != info["xruns"]
                or sum(v["missing"] for phase in phases["loss"].values() for v in phase.values()) != sum(losses.values())):
            raise ValueError("inconsistent full capture accounting")
        result[name] = dict(view, cycles=info["cycles"], frames=info["step_frames"], xruns=info["xruns"],
                            observed=phases)
    for name, peer in (INPUTS, INPUTS[::-1]):
        for row in result[name]["repeat_windows"] or ():
            edge = tracks[name]["gaps"][row["gap"]]
            row["peer"] = repeat_peer(name, peer, tracks[peer], edge, row, ranges)
    pair_repeats(result, tracks, ranges)
    skipped = skipped_positions(clocks["system"], ranges, origin, frames, points=points, tracks=tracks)
    shared = shared_losses(tracks, ranges)
    total = sum(row["frames"] for row in shared)
    for view in result.values():
        if sum(v["shared"] for phase in view["observed"]["loss"].values() for v in phase.values()) != total:
            raise ValueError("shared loss disagrees with input phases")
    return result, shared, skipped
