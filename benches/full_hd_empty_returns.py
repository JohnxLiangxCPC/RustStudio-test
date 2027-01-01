"""Match paired trailing EMPTY callbacks to decoded loss and local profiler bounds."""
import argparse
import json
import math
from pathlib import Path

from empty_mix import shared_parts


INPUTS = ("system", "microphone")


def trailing(gap):
    size = gap["prior_frames"]
    if (size <= 0 or gap["frames"] != 2*size or gap["shared_frames"] != gap["frames"]
            or gap["empty"] != "positioned"):
        return False
    span = gap["empty_span"]
    return (span["chunks"] == 1 and span["offset"] == span["frames"] == size
            and span["overlap"] == span["uncovered"] == size and span["trailing"] == 0)


def waits(gap):
    """Never interpret aggregated callback waits as a single observation."""
    data = gap["dispatch"]
    cb = (data.get("earlier") or {}).get("callback") or {}
    earlier = None
    if (data.get("intervening") == 1 and cb.get("count") == 1
            and cb.get("routes") == ["empty_sized"]):
        earlier = cb.get("wait_ns")
    final = (data.get("poll_ns") or {}).get("wait")
    runnable = gap.get("wait_ns")
    for value in (earlier, final, runnable):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("invalid EMPTY wait")
    result = dict(earlier_ns=earlier, final_ns=final, runnable_ns=runnable)
    if "waits_ns" in cb:
        values = cb["waits_ns"]
        if (not 2 <= len(values) <= 8 or len(values) != cb["count"]
                or any(type(ns) is not int or not 0 <= ns < 2**32-1 for ns in values)
                or sum(values) != cb["wait_ns"]):
            raise ValueError("invalid archived callback waits")
        result["callbacks"] = [dict(route=route, wait_ns=ns)
                               for route, ns in zip(cb["routes"], values, strict=True)]
    return result


def decoded_halves(loss):
    """Never reconstruct per-half levels from the RMS of the whole loss."""
    if "empty_windows" not in loss:
        return None
    a, b = loss["empty_windows"]
    whole = loss["missing"]
    size = loss["frames"]//2
    if (not size or 2*size != loss["frames"] or a["frames"] != size or b["frames"] != size
            or a["start"] != loss["start"] or b["start"] != loss["start"]+size
            or (a["marked"], b["marked"]) != ("neither", "both")):
        raise ValueError("wrong trailing EMPTY split")
    for part, n in ((a, size), (b, size), (whole, 2*size)):
        if (not 0 <= part["restart_frames"] <= n or not math.isfinite(part["max_difference"])
                or part["max_difference"] < 0):
            raise ValueError("invalid decoder restart evidence")
        for mode in ("independent", "continuous"):
            levels = part[mode]["rms"]
            if len(levels) != 2 or any(v < 0 or not math.isfinite(v) for v in levels):
                raise ValueError("invalid stereo RMS")
    if (a["restart_frames"] + b["restart_frames"] != whole["restart_frames"]
            or max(a["max_difference"], b["max_difference"]) != whole["max_difference"]):
        raise ValueError("inconsistent decoder restarts")
    for mode in ("independent", "continuous"):
        for left, right, total in zip(a[mode]["rms"], b[mode]["rms"], whole[mode]["rms"], strict=True):
            if not math.isclose(math.hypot(left, right), math.sqrt(2)*total, rel_tol=1e-12):
                raise ValueError("inconsistent EMPTY energy")
    holes = [x.get("buffered_holes") for x in (a, b, loss)]
    if any(v is not None for v in holes):
        if (any(type(v) is not int for v in holes) or not 0 <= holes[0] <= size
                or not 0 <= holes[1] <= size or holes[0]+holes[1] != holes[2]):
            raise ValueError("inconsistent buffered holes")
    return dict(unmarked=a, marked=b)


def buffered_coverage(tracks, losses):
    """Account for every simultaneous buffered hole once, even without local xrun evidence."""
    holes = tracks.get("buffered_holes")
    if holes is None:
        return None
    previous = -1
    for span in holes:
        start, size = span["start"], span["frames"]
        if type(start) is not int or type(size) is not int or start <= previous or size <= 0:
            raise ValueError("invalid buffered hole positions")
        previous = start+size

    counts = dict(both=0, system_only=0, microphone_only=0, neither=0, unknown=0)
    buffered = counts.copy()
    previous = 0
    for loss in losses:
        start, size = loss["start"], loss["frames"]
        if type(start) is not int or type(size) is not int or start < previous or size <= 0:
            raise ValueError("invalid decoded loss positions")
        previous = start+size
        if not all(n in loss["inputs"] for n in INPUTS):
            continue
        parts = list(shared_parts(tracks, start, previous, loss["inputs"]))
        windows = loss.get("empty_windows", [])
        if len(parts) > 1 or windows:
            if [(w["marked"], w["start"], w["start"]+w["frames"]) for w in windows] != parts:
                raise ValueError("decoded EMPTY boundaries disagree with packet trace")
        total = 0
        for i, (label, a, b) in enumerate(parts):
            overlap = sum(max(0, min(b, h["start"]+h["frames"])-max(a, h["start"])) for h in holes)
            if windows and windows[i]["buffered_holes"] != overlap:
                raise ValueError("incorrect buffered holes in decoded part")
            counts[label] += b-a
            buffered[label] += overlap
            total += overlap
        if total != loss["buffered_holes"]:
            raise ValueError("incorrect buffered holes in decoded loss")
    if counts != tracks["shared_empty"] or sum(buffered.values()) != sum(h["frames"] for h in holes):
        raise ValueError("incomplete paired hole coverage")
    return buffered


def read_coverage(tracks, losses):
    """Locate waits inside and outside raw timestamp gaps on each input."""
    reads = tracks.get("other_reads")
    if reads is None:
        return None
    holes = tracks.get("buffered_holes")
    if holes is None:
        raise ValueError("read states without paired hole trace")
    # A waiting mixer does not imply a sample was available later. Check
    # whether a pair of raw packets actually straddled that position.
    result = []
    previous = 0
    for span in reads:
        start, size = span["start"], span["frames"]
        states = {n: span[n] for n in INPUTS}
        if (type(start) is not int or type(size) is not int or start < previous or size <= 0
                or any(s not in ("expired", "hole", "underrun") for s in states.values())
                or all(s == "hole" for s in states.values())):
            raise ValueError("invalid read state or range")
        previous = start+size
        if any(h["start"] < previous and h["start"]+h["frames"] > start for h in holes):
            raise ValueError("read overlaps paired holes")
        covered = 0
        for index, loss in enumerate(losses):
            owners = loss["inputs"]
            if not all(n in owners for n in INPUTS):
                continue
            a = max(start, loss["start"])
            b = min(previous, loss["start"]+loss["frames"])
            if a >= b:
                continue
            for label, left, right in shared_parts(tracks, a, b, owners):
                row = dict(start=left, frames=right-left, marked=label, decoded_loss=index)
                covered += right-left
                for name in INPUTS:
                    raw = None
                    if len(owners[name]) == 1:
                        i, = owners[name]
                        gap = tracks[name]["gaps"][i]
                        # declaration() checked the packet and mix boundaries.
                        dispatch = gap.get("dispatch") or {}
                        timeout = (dispatch.get("earlier") or {}).get("timeout")
                        raw = dict(index=i, frames=gap["frames"], wait_ns=gap.get("wait_ns"),
                                   xrun_delta=gap.get("xrun_delta"), timeout=timeout)
                    row[name] = dict(state=states[name], packet_gap=raw)
                result.append(row)
        if covered != size:
            raise ValueError("read outside decoded shared losses")
    if sum(r["frames"] for r in result) + sum(r["frames"] for r in holes) != sum(tracks["shared_empty"].values()):
        raise ValueError("incomplete read coverage")
    return result


def counter_range(bound):
    if bound is None:
        return None
    lo, hi = bound["minimum"], bound["maximum"]
    a, b = bound["observations"]
    if (any(type(v) is not int for v in (lo, hi, a, b))
            or min(a, b) <= 0 or not 0 <= lo <= hi or a == b == 1 and lo != hi):
        raise ValueError("invalid xrun range")
    return [lo, hi]


def waited_period(gap):
    ns, prior = gap["wait_ns"], gap["prior_frames"]
    if ns is None:
        return None
    if type(ns) is not int or ns < 0 or type(prior) is not int or prior <= 0:
        raise ValueError("invalid packet wait")
    return ns*48000 >= prior*10**9


def counter_coverage(take, tracks, *, regions=None):
    """Partition decoded losses by packet counters, runnable wait and optional gap regions."""
    broken = take.get("discontinuity", {})
    if "uninterrupted" in broken and "unaligned" in broken:
        raise ValueError("conflicting packet counter sources")
    data = broken.get("uninterrupted", broken.get("unaligned", {}))
    if "gap_bounds" not in data and regions is None:
        return None
    if "uninterrupted" in broken:
        skips = data["skips"]
        last = -1
        if not 1 <= len(skips) <= 64:
            raise ValueError("invalid skip count")
        for skip in skips:
            at, size, missing = (skip[k] for k in ("offset_ns", "span_ns", "missing"))
            if (any(type(v) is not int for v in (at, size, missing))
                    or at < max(last, 0) or size < 0 or missing <= 0):
                raise ValueError("invalid skipped sequence")
            last = at+size
    previous = 0
    for loss in take["aac_losses"]:
        at, size = loss["start"], loss["frames"]
        if (type(at) is not int or type(size) is not int or at < previous or size <= 0
                or not loss["inputs"] or not set(loss["inputs"]).issubset(INPUTS)):
            raise ValueError("invalid decoded counter interval")
        previous = at+size
    result = {}
    for name in INPUTS:
        gaps = tracks[name]["gaps"]
        bounds = data["gap_bounds"][name] if "gap_bounds" in data else [None]*len(gaps)
        if len(bounds) != len(gaps) or regions is not None and len(regions[name]) != len(gaps):
            raise ValueError("incomplete packet bounds")
        by_region = {}
        for loss in take["aac_losses"]:
            owners = loss["inputs"].get(name)
            if owners is None:
                continue
            xrun = wait = "unknown"
            region = "unmatched"
            if len(owners) == 1:
                i, = owners
                if type(i) is not int or not 0 <= i < len(gaps):
                    raise ValueError("invalid packet index")
                gap, bound = gaps[i], bounds[i]
                if regions is not None:
                    region = regions[name][i]
                if not gap["start"] <= loss["start"] < loss["start"]+loss["frames"] <= gap["start"]+gap["frames"]:
                    raise ValueError("decoded loss outside packet gap")
                span = packet_counter_range(take, gap, bound)
                if span is not None:
                    lo, hi = span
                    xrun = "rise" if lo else "uncertain" if hi else "flat"
                reached = waited_period(gap)
                if reached is not None:
                    wait = "reached" if reached else "below"
            rows = by_region.setdefault(region if regions is not None else "all", {})
            group = rows.setdefault(xrun, dict(below=0, reached=0, unknown=0))
            group[wait] += loss["frames"]
        counted = sum(sum(group.values()) for rows in by_region.values() for group in rows.values())
        if counted != take["capture"][name]:
            raise ValueError("incomplete decoded counter coverage")
        result[name] = by_region if regions is not None else by_region.get("all", {})
    return result


def packet_counter_range(take, gap, bound):
    if take.get("stage") != "complete":
        return counter_range(bound)
    delta = gap.get("xrun_delta")
    if delta is None:
        return None
    if type(delta) is not int or delta < 0:
        raise ValueError("invalid xrun count")
    return [delta, delta]


def pending_returns(take, tracks, reads):
    """Check a waiting prefix or whole packet between successive raw gaps."""
    if reads is None or "input_sizes" not in take:
        return None

    def overlap(r, a, b):
        return max(0, min(b, r["start"]+r["frames"])-max(a, r["start"]))

    result = []
    for name in INPUTS:
        sizes = take["input_sizes"][name]
        width = sizes["min_frames"]
        if (not width or width != sizes["max_frames"] or sizes["size_changes"]
                or sizes["rejected_frames"] or sizes["raw"] != width*sizes["packets"]):
            continue
        gaps = tracks[name]["gaps"]
        for i, (left, right) in enumerate(zip(gaps, gaps[1:])):
            start = left["start"]+left["frames"]
            end = right["start"]
            if (end-start != width or right["prior_frames"] != width or start < 0
                    or end > take["capture"]["frames"]*(48000//30)):
                continue
            # Require a full packet-shaped interval with no other raw gap.
            if any(g["start"] < end and g["start"]+g["frames"] > start for g in gaps):
                continue
            # A single delivery may span more than one 480-frame read.
            waiting = [r for r in reads if r[name]["state"] == "underrun" and r[name]["packet_gap"] is None]
            pending = sum(overlap(r, start, end) for r in waiting)
            cursor = start+pending
            # An entirely missing packet need not end on a block boundary.
            if (not start < cursor <= end or (cursor < end and cursor % 480)
                    or sum(overlap(r, start, cursor) for r in waiting) != pending):
                continue
            if any(overlap(r, cursor, end) for r in take["aac_losses"] if name in r["inputs"]):
                continue
            # Raw geometry and acceptance do not prove the corrected packet
            # reached the mixer late. Only a matching push observation can.
            split = left.get("late_prefix") or left.get("late_whole")
            confirmed = None
            if split is not None:
                boundary = min(split["cursor"], split["end"])
                confirmed = (split["start"], boundary, split["end"]) == (start, cursor, end)
                if confirmed and (split["available"] != end-cursor or split["late_in_mix"] != pending):
                    raise ValueError("late prefix conflicts with decoded positions")
            row = dict(input=name, gap=i, start=start, pending=pending, available=end-cursor,
                       confirmed=confirmed, timing=split.get("timing") if confirmed else None)
            if edge := left.get("adjacent_return"):
                if not edge["accepted"]:
                    raise ValueError("rejected return on input without rejections")
                # The corrected packet can have a different origin and width.
                # Even equal counts do not establish identical positions.
                if split and (split["packet"] != edge["packet"] or
                              sum(edge["late_bins"]) != boundary-split["start"]):
                    raise ValueError("late delivery disagrees with adjacent gaps")
                row["delivery"] = dict(packet=edge["packet"], late_bins=edge["late_bins"],
                                       late_minus_pending=sum(edge["late_bins"])-pending)
            result.append(row)
    return result


def return_context(take, tracks, returns):
    """Keep the gap leading into a pending packet separate from the one after it."""
    if returns is None:
        return None
    broken = take.get("discontinuity", {})
    bounds = broken.get("uninterrupted", broken.get("unaligned", {})).get("gap_bounds")

    def edge(name, index):
        gap = tracks[name]["gaps"][index]
        dispatch = gap.get("dispatch") or {}
        timeouts = (dispatch.get("counts") or {}).get("timeouts")
        poll = (dispatch.get("earlier") or {}).get("timeout")
        elapsed = poll.get("wait_ns") if poll else None
        if (timeouts is not None and (type(timeouts) is not int or timeouts < 0)
                or poll and (type(poll["count"]) is not int or poll["count"] <= 0
                             or timeouts is not None and timeouts != poll["count"])
                or elapsed is not None and (type(elapsed) is not int or elapsed < 0)):
            raise ValueError("invalid timeout evidence")
        if poll:
            timeouts = poll["count"]
        reached = waited_period(gap)
        if dispatch.get("waited_period") is not None and dispatch["waited_period"] is not reached:
            raise ValueError("inconsistent runnable wait")
        xruns = packet_counter_range(take, gap, bounds[name][index] if bounds is not None else None)
        return dict(xruns=xruns, runnable_ns=gap["wait_ns"], reached_period=reached,
                    timeouts=timeouts, timeout_wait_ns=elapsed)

    return [dict(input=r["input"], start=r["start"], before=edge(r["input"], r["gap"]),
                 after=edge(r["input"], r["gap"]+1)) for r in returns]


def first_empty_poll(gap):
    """Bound the first wait ending in EMPTY on either route, relative to the return tick."""
    from full_hd_schedule import empty_callback_bounds

    data = gap["dispatch"]
    cb = (data.get("earlier") or {}).get("callback") or {}
    routes = cb.get("routes") or []
    count = cb.get("count")
    if (not routes or count != data.get("intervening") or routes.count("empty_sized") != 1
            or any(v not in ("peer_pcm", "peer_empty", "empty_sized") for v in routes)):
        return None
    local = empty_callback_bounds(data)
    if local is None:
        return None
    times = waits(gap)
    if count == 1:
        durations = [times["earlier_ns"]]
    elif "callbacks" in times:
        durations = [c["wait_ns"] for c in times["callbacks"]]
    else:
        return None
    if None in durations or cb.get("before_ns") is None or cb.get("after_ns") is None:
        return None
    parts = data["poll_ns"]
    first = next(i for i, v in enumerate(routes) if v != "peer_pcm")
    if routes.count("peer_empty") > 1:
        return None
    # All intervening iterations had callbacks. Only the per-poll waits
    # are individually known. Allow all other work on either side.
    other = parts["intervening"] - sum(durations)
    if other < 0 or other != cb["before_ns"] + cb["after_ns"]:
        raise ValueError("inconsistent callback durations")
    final = sum(parts[k] for k in ("before", "wait", "after"))
    a, b = data["callback_cycle_ns"]
    tail = final + sum(durations[first+1:])
    lo = a-tail-other-parts["between_polls"]
    hi = b-tail
    if local[1] < lo:
        raise ValueError("EMPTY callback before its poll exit")
    return dict(exit_ns=[lo, min(hi, local[1])], waits_ns=durations[first:],
                routes=routes[first:], local_ns=local, final_ns=final)


def staggered_pcm_return(name, early, late, first, second, source, target, clock):
    """The two traces cover [prior PCM, EMPTY] and [EMPTY, next PCM]."""
    if (first["routes"] != ["peer_pcm", "empty_sized"]
            or second["routes"] != ["empty_sized", "peer_pcm"]
            or "last_route" not in first or "last_route" not in second):
        return None
    # The later trace includes the entire first PCM poll. Its prefix
    # through the first callback is independently timed by the early route.
    before = second["before_ns"] - source["before"]
    prefix = second["before_first_ns"] - early["final_ns"]
    prior_before = first["before_ns"] - before
    prior_prefix = first["before_first_ns"] - prefix
    prior_wait = first["waits_ns"][0]
    after_exit = prefix - before - early["waits_ns"][0]
    if min(before, prior_before, after_exit, prior_prefix-prior_before-prior_wait) < 0:
        return None

    # Only use the first local EMPTY as the shared poll's first callback
    # when the two callback windows establish that ordering on their own.
    if early["local_ns"][1] >= late["local_ns"][0]:
        return None
    lead = first["last_route"]["lead_ns"]
    other = second["last_route"]["lead_ns"]
    total = second["wall_ns"] - second["before_first_ns"]
    # x is the EMPTY poll tail, y the first PCM poll tail. x+y=total.
    # x cannot exceed either trace's total tails or the early local lead.
    limit = min(first["wall_ns"]-first["before_first_ns"], total, lead)
    if limit < max(0, lead-source["between_polls"]):
        return None
    # For PCM callback separation d, the two EMPTY entries are d-shift
    # apart. Both must fit in x. The two intervening loop delays after
    # EMPTY and PCM sum to lead+d-final-total, bounded by the later trace.
    final = late["final_ns"]
    shift = final + other - early["final_ns"] - lead
    low = max(clock[0], final+total-limit, shift)
    high = min(clock[1], final+total-lead+target["between_polls"], shift+limit)
    if low > high:
        return None
    return dict(first=name, callback_delay_ns=[low, high], prior_peer_wait_ns=prior_wait,
                empty_exit_ns=[t-after_exit for t in early["local_ns"]])


def split_pcm_return(rows, name, early, late):
    """One route's final PCM poll must be exactly the peer's extra iteration."""
    other = "system" if name == "microphone" else "microphone"
    a, b = (rows[n]["dispatch"] for n in (name, other))
    first, second = (d["earlier"]["callback"] for d in (a, b))
    source, target = a["poll_ns"], b["poll_ns"]
    split_empty = first["count"] == 2 and second["count"] == 3
    if (source.get("first_to_input") != 0 or target.get("first_to_input") != 0
            or second["count"] != (3 if split_empty else 2)
            or late["waits_ns"] != [*early["waits_ns"], source["wait"]]):
        return None
    a0, a1 = a["callback_cycle_ns"]
    b0, b1 = b["callback_cycle_ns"]
    if first["count"] == 2 and not split_empty:
        return staggered_pcm_return(name, early, late, first, second, source, target, (b0-a1, b1-a0))
    if (first["count"] != (2 if split_empty else 1)
            or second["before_ns"] != first["before_ns"]+source["before"]
            or second["before_first_ns"] != first["before_first_ns"]+early["final_ns"]):
        return None
    if split_empty:
        # Both inputs saw the same two EMPTY polls. Either can resume first.
        # Check their local callback spacing independently of the PCM order.
        own_first = early["routes"][0] == "empty_sized"
        left, right = (early, late) if own_first else (late, early)
        minimum = right["local_ns"][0]-left["local_ns"][1]
        maximum = right["local_ns"][1]-left["local_ns"][0]
        wait = early["waits_ns"][1]
        limit = first["wall_ns"]-early["waits_ns"][0]+source["between_polls"]
        if maximum < wait or minimum > limit:
            return None
    # The early trace stops measuring at the first callback. The later
    # trace covers the rest of that poll and some work between iterations.
    tail = second["after_ns"]-first["after_ns"]-source["after"]
    if tail < 0:
        return None
    lower = max(b0-a1, tail+late["final_ns"])
    upper = min(b1-a0, tail+late["final_ns"]+target["between_polls"])
    if lower > upper:
        return None
    result = dict(first=name, callback_delay_ns=[lower, upper])
    if split_empty:
        result.update(first_empty=name if own_first else other, second_empty_wait_ns=wait,
                      empty_callback_delay_ns=[max(wait, minimum), min(limit, maximum)])
    return result


def paired_empty_poll(rows, size):
    """Both gaps observe one capture worker. Intersect bounds, never sum the waits."""
    from full_hd_schedule import ROUNDING_NS
    from pipewire_cycles import cycle_reference_ns

    system, mic = [first_empty_poll(rows[name]) for name in INPUTS]
    if system is None or mic is None:
        return None
    paths = system["routes"], mic["routes"]
    split = None
    if paths in ((["empty_sized"], ["empty_sized"]),
                 (["peer_empty", "empty_sized"], ["empty_sized", "peer_empty"]),
                 (["empty_sized", "peer_empty"], ["peer_empty", "empty_sized"])):
        if system["waits_ns"] != mic["waits_ns"] or system["final_ns"] != mic["final_ns"]:
            return None
    else:
        for name, early, late in (("microphone", mic, system), ("system", system, mic)):
            # Match the two views of the same EMPTY iterations before the
            # extra PCM poll. The routes must be complementary on each poll.
            order = early["routes"]
            if order == ["empty_sized"]:
                peer = order
            elif order in (["empty_sized", "peer_empty"], ["peer_empty", "empty_sized"]):
                peer = order[::-1]
            else:
                continue
            if late["routes"] == [*peer, "peer_pcm"]:
                split = split_pcm_return(rows, name, early, late)
                break
        if split is None:
            return None
    lo = max(system["exit_ns"][0], mic["exit_ns"][0])
    hi = min(system["exit_ns"][1], mic["exit_ns"][1])
    if split and "empty_exit_ns" in split:
        left, right = split.pop("empty_exit_ns")
        lo, hi = max(lo, left), min(hi, right)
    if lo > hi:
        return None
    wait = system["waits_ns"][0]

    def position(frames):
        # The two timestamps were independently rounded to a sample.
        # These are expected positions, not observed driver signals.
        center = -cycle_reference_ns(frames)
        error = ROUNDING_NS+1
        if hi-wait < center-error and center+error < lo:
            return "inside"
        if center+error < lo-wait or center-error > hi:
            return "outside"
        return "uncertain"

    result = dict(wait_ns=wait, exit_ns=[lo, hi], first=position(2*size), second=position(size),
                  system_ns=system["local_ns"], microphone_ns=mic["local_ns"])
    if split:
        result["split_pcm"] = split
    return result


def recorder_clocks(take):
    """Replay recorder-only captures without inferring profiler cycles or xrun counters."""
    if (take["stage"] != "complete" or take.get("profiler") is not False
            or take.get("gap_trace") is not True or "cycles" in take or "discontinuity" in take):
        raise ValueError("need a complete recorder-only trace")
    result = double_events(take["packets"])
    totals = result["double_clocks"]
    if sum(totals.values()) > take["capture"]["both"] or take.get("double_clocks", totals) != totals:
        raise ValueError("inconsistent paired clock coverage")
    return result


def double_events(tracks):
    """Reconstruct matched packet ranges independently of any profiler counters."""
    selected = {}
    for name in INPUTS:
        records = {}
        for gap in tracks[name]["gaps"]:
            if not trailing(gap) or waited_period(gap) is not False:
                continue
            key = gap["start"], gap["frames"]
            if key in records:
                raise ValueError("ambiguous double loss")
            records[key] = gap
        selected[name] = records
    totals = dict(matched=0, different=0, unverified=0)
    events = []
    end = None
    for start, frames in sorted(selected["system"].keys() & selected["microphone"].keys()):
        if end is not None and start < end:
            raise ValueError("overlapping shared gaps")
        end = start+frames
        rows = {n: selected[n][start, frames] for n in INPUTS}
        # Stored offsets use a common mix origin. Equal offsets on a route
        # require the graph span to equal the raw prior packet plus the gap.
        offsets = []
        for gap in rows.values():
            left, right = gap.get("driver_minus_raw_start"), gap.get("driver_minus_raw_end")
            if (type(left) is int and type(right) is int and left == right
                    and gap["driver_step"] == frames + gap["prior_frames"]):
                offsets.append(left)
        group = "unverified" if len(offsets) < 2 else "matched" if offsets[0] == offsets[1] else "different"
        totals[group] += frames
        poll = paired_empty_poll(rows, frames//2) if group == "matched" else None
        events.append(dict(start=start, frames=frames, clocks=group, poll=poll))
    return dict(double_clocks=totals, events=events)


def summarize(take):
    """Pair only identical mix ranges and retain rejected clocks as rejected."""
    strict = take["stage"] == "complete"
    if (not strict and take["stage"] != "profile") or strict == ("discontinuity" in take):
        raise ValueError("inconsistent capture status")
    tracks = take["cycles" if strict else "packets"]
    details = take.get("discontinuity", {}).get("unaligned", {}).get("repeat_details", [])
    selected = {}
    for name in INPUTS:
        by_span = {}
        for index, gap in enumerate(tracks[name]["gaps"]):
            if not trailing(gap):
                continue
            key = gap["start"], gap["frames"]
            if key in by_span:
                raise ValueError("ambiguous double loss")
            by_span[key] = index, gap
        selected[name] = by_span
    pairs = []
    for start, frames in sorted(selected["system"].keys() & selected["microphone"].keys()):
        rows = {name: selected[name][start, frames] for name in INPUTS}
        indices = {name: i for name, (i, _) in rows.items()}
        decoded = [loss for loss in take["aac_losses"] if (loss["start"], loss["frames"]) == (start, frames)]
        if len(decoded) != 1 or decoded[0]["inputs"] != {k: [i] for k, i in indices.items()}:
            raise ValueError("no unique decoded loss at EMPTY pair")
        matched = [w for w in details if w["exact"] == indices]
        if len(matched) > 1:
            raise ValueError("ambiguous repeated clock window")
        row = dict(start=start, frames=frames, indices=indices,
                   waits={name: waits(gap) for name, (_, gap) in rows.items()}, repeat=None)
        row["decoded"] = decoded_halves(decoded[0])
        if matched:
            w, = matched
            if (not w["unique"] or w["span"] != w["position"] or w["omitted"]
                    or any(w["partial"][n] or g["driver_step"] != w["span"]
                           or g["prior_frames"]+frames != w["span"] for n, (_, g) in rows.items())):
                raise ValueError("inconsistent local repeat bounds")
            row["repeat"] = dict(offset_ns=w["offset_ns"], span_ns=w["span_ns"], xruns=w["xruns"])
        pairs.append(row)
    reads = read_coverage(tracks, take["aac_losses"])
    returns = pending_returns(take, tracks, reads)
    return dict(continuous_clock=strict, candidates={k: len(v) for k, v in selected.items()}, pairs=pairs,
                buffered_by_empty=buffered_coverage(tracks, take["aac_losses"]),
                counter_coverage=counter_coverage(take, tracks),
                reads_outside_holes=reads, pending_returns=returns,
                return_context=return_context(take, tracks, returns))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recorder-clocks", action="store_true", help="replay unprofiled packet clocks")
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.report.read_bytes())
        analyze = recorder_clocks if args.recorder_clocks else summarize
        print(json.dumps([analyze(t) for t in data["takes"]], indent=2))
    except (OSError, KeyError, ValueError, TypeError) as error:
        parser.error(str(error))
