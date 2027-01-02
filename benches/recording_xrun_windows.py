"""Stream a saved dual-input pw-profiler -J capture into five-minute summaries."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re

from full_hd_pairs import wait_buckets
from mix_buckets import RATE, WINDOW_SECONDS
from recording_xruns import (NODES, gap_edges, gap_history, mixer_report, observe_wake,
                             profile_cycles, return_cycles, ticks, wake_stats)


WINDOW = WINDOW_SECONDS * RATE
MAX_RECORD = 1 << 20
SPACE = re.compile(r"[ \n\r\t]*")


def records(stream, chunk=65536):
    """Read a single JSON array of objects, including objects spanning reads."""
    decoder = json.JSONDecoder()
    state = "start"
    data = ""
    offset = 0
    while True:
        offset = SPACE.match(data, offset).end()
        if offset == len(data):
            data = stream.read(chunk)
            offset = 0
            if not data:
                if state != "end":
                    raise ValueError("incomplete profiler array")
                return
            continue
        token = data[offset]
        if state == "start" and token == "[":
            state = "first"
        elif state in ("first", "separator") and token == "]":
            state = "end"
        elif state == "separator" and token == ",":
            state = "next"
        elif state in ("first", "next") and token == "{":
            try:
                obj, after = decoder.raw_decode(data, offset)
            except json.JSONDecodeError:
                if len(data) - offset >= MAX_RECORD or not (extra := stream.read(chunk)):
                    raise ValueError("invalid or oversized profiler object") from None
                data = data[offset:] + extra
                offset = 0
                continue
            if after - offset > MAX_RECORD:
                raise ValueError("oversized profiler object")
            yield obj
            state = "separator"
            offset = after
            continue
        else:
            raise ValueError("expected a single profiler array of objects")
        offset += 1


def relative_peak(line, name, gaps, timings, total, omitted):
    """Validate the winning ratio without inferring an omitted gap's location."""
    match = re.fullmatch(
        rf"{name} raw gap peak relative wait: index (\d{{1,20}}), measured (\d{{1,20}}) gaps, "
        r"(\d{1,20}) ns, prior (\d{1,20}) frames, width (\d{1,20}) frames", line)
    if not match:
        raise ValueError("invalid relative wait peak")
    index, measured, ns, prior, width = map(int, match.groups())
    if (index >= len(gaps)+omitted or not measured
            or measured != total["below"]["gaps"] + total["reached"]["gaps"]
            or not 0 < prior < 2**64 or ns >= 2**64
            or (ns * RATE >= prior * 10**9) != bool(total["reached"]["gaps"])
            or ns == 0 and index > total["unavailable"]["gaps"]):
        raise ValueError("inconsistent relative wait peak")
    for i, (edge, (frames, _, _)) in enumerate(zip(gaps, timings, strict=True)):
        wait = edge["wait_ns"]
        if i == index and (ns, prior, width) != (wait, frames, edge["frames"]):
            raise ValueError("relative wait peak disagrees with retained gap")
        if wait is not None and (wait*prior > ns*frames or i < index and wait*prior == ns*frames):
            raise ValueError("larger or earlier tied relative wait in retained gaps")
    return dict(index=index, measured=measured, wait_ns=ns, prior_frames=prior, frames=width,
                retained=index < len(gaps))


def delayed_coverage(text, name, lines, gaps, timings):
    """Count only gaps with short measured wait and at least two elapsed periods."""
    pattern = (rf"{name} raw gap short wait dispatch: at least two prior durations "
               r"(\d{1,20}) gaps (\d{1,39}) frames")
    if len(lines) != 1 or not (match := re.fullmatch(pattern, lines[0])):
        raise ValueError("invalid short wait dispatch summary")
    count, width = map(int, match.groups())
    total = dict(gaps=count, frames=width)
    rows = re.findall(rf"^{name} gap dispatch: (.*)$", text, re.M)
    for i, (row, gap, (prior, _, _)) in enumerate(zip(rows, gaps, timings, strict=True)):
        wait = gap["wait_ns"]
        if wait is None:
            if row != f"{i} unavailable":
                raise ValueError("inconsistent unmeasured dispatch")
            continue
        stamp = re.fullmatch(rf"{i} elapsed (\d{{1,29}}) ns, CPU \d+ ns, runnable wait {wait} ns, timeslices \d+", row)
        if not stamp or int(stamp[1]) >= 2**64 * 10**9:
            raise ValueError("invalid elapsed dispatch time")
        period = prior * 10**9
        if wait * RATE < period and int(stamp[1]) * RATE >= 2 * period:
            count -= 1
            width -= gap["frames"]
    return dict(total=total, omitted=dict(gaps=count, frames=width))


def possible_widths(rows, widest, maximum_seen, reserved=None):
    """Check a partition of omitted gaps, reserving the peak in one bucket if needed."""
    for key, row in rows.items():
        count, frames = row["gaps"], row["frames"]
        if reserved and key == reserved[0]:
            count -= 1
            frames -= reserved[1]
            maximum_seen |= reserved[1] == widest
        if count < 0 or not 97*count <= frames <= widest*count:
            return False
        if count and frames >= widest + 97*(count-1):
            maximum_seen = True
    return maximum_seen


def returning_packets(text, name, gaps):
    """Read exactly one ordered return per retained input gap."""
    from pipewire_cycles import packet_reasons

    rows = [line for line in text.splitlines() if line.startswith(f"{name} gap native:")]
    packets = []
    for i, (line, gap) in enumerate(zip(rows, gaps, strict=True)):
        match = re.fullmatch(rf"{name} gap native: {i} packet \d+ driver (unknown|\d+), "
                             r"available \d+ to \d+, discontinuity (?:true|false) to (true|false), "
                             r"reasons [a-z_+]+ to ([a-z_+]+), empty .+", line)
        if not match:
            raise ValueError("invalid or out-of-order gap return")
        step, marked, reasons = match.groups()
        packets.append(dict(start=gap["start"], driver=None if step == "unknown" else int(step),
                            reasons=packet_reasons(reasons, marked == "true")))
    return packets


def pause_totals(text, name, lines, gaps, omitted):
    pattern = rf"{name} raw gap stream pauses: (\d{{1,20}}) of {len(gaps)+omitted} gaps"
    if len(lines) != 1 or not (match := re.fullmatch(pattern, lines[0])):
        raise ValueError("invalid raw gap pause summary")
    retained = sum("pause" in packet["reasons"] for packet in returning_packets(text, name, gaps))
    total = int(match[1])
    if not 0 <= total-retained <= omitted:
        raise ValueError("pause total disagrees with retained returns")
    return dict(total=total, retained=retained, omitted=total-retained)


def poll_observations(text, name, elapsed, omitted, *, timings=None):
    """Match optional positive iterate results to the same retained gap indices."""
    from full_hd_dispatch import attach_ready
    from full_hd_pairs import ready_pairs
    from pipewire_cycles import earlier_polls, native_poll_timing

    lines = [line for line in text.splitlines() if line.startswith(f"{name} gap poll:")]
    polls = []
    rows = []
    for i, (span, line) in enumerate(zip(elapsed, lines, strict=True)):
        poll = native_poll_timing(line, name, i, span)
        polls.append(poll)
        rows.append(dict(dispatch=dict(intervening=poll["intervening_polls"] if poll else None,
                                       earlier=earlier_polls(poll) if poll else None)))
    attach_ready(text, name, rows)
    others = [(r["dispatch"]["earlier"] or {}).get("other", {}) for r in rows]
    groups = None
    if f"{name} ready pairs:" in text:
        if any(other and other["count"] != other["interrupted"] and "ready" not in other for other in others):
            raise ValueError("missing ready poll observation")
        if timings is not None:
            for row, (prior, _, _) in zip(rows, timings, strict=True):
                row["prior_frames"] = prior
        groups = ready_pairs(text, name, rows, omitted=omitted)
    return polls, [o.get("ready") for o in others], groups


def earlier_event(poll, prior, ready=None):
    """Classify just one intervening iteration. Totals cannot identify individual waits."""
    from pipewire_cycles import earlier_polls
    count = poll["intervening_polls"]
    if count != 1:
        return ("none" if count == 0 else "multiple"), None
    work = poll.get("intervening_work")
    if not work:
        return "unknown", None
    elapsed = earlier_polls(poll)
    if work["with_callback"]:
        kind = "callback"
        route, = poll.get("route_callbacks", ["peer"])
        if route == "peer":
            label = "unknown_callback"
        elif route in ("peer_pcm", "peer_empty"):
            label = route
        else:
            label = "local_skip_with_peer_pcm" if route.endswith("+peer_pcm") else "local_skip"
    elif work["timeouts"]:
        label = kind = "timeout"
    else:
        kind = "other"
        label = "interrupted" if work.get("interrupted") else "other"
    if ready is not None:
        if label != "other" or ready["count"] != 1:
            raise ValueError("ready event cannot be attributed to a single poll")
        label, ns = "ready", ready["wait_ns"]
    else:
        ns = elapsed[kind].get("wait_ns") if elapsed else None
    return label, ("unavailable" if ns is None else "reached" if ns*RATE >= prior*10**9 else "below")


def event_coverage(name, lines, gaps, timings, polls, ready, short, widest):
    """Partition the short runnable waits without assigning a time to omitted events."""
    prefix = f"{name} raw gap final event wait with short runnable wait"
    total, pending = wait_buckets(prefix, lines)
    if not short["gaps"] or any(sum(b[key] for b in total.values()) != short[key] for key in short):
        raise ValueError("final event counts disagree with short runnable waits")
    earlier = {}
    for gap, timing, poll, event in zip(gaps, timings, polls, ready, strict=True):
        threshold = timing[0]*10**9
        if gap["wait_ns"] is None or gap["wait_ns"]*RATE >= threshold:
            continue
        key = "unavailable"
        if poll and (phases := poll.get("spa_phases")):
            key = "reached" if phases["wait"]["wall_ns"]*RATE >= threshold else "below"
        if key == "below":
            label, duration = earlier_event(poll, timing[0], event)
            group = earlier.setdefault(label, dict(gaps=0, frames=0))
            group["gaps"] += 1
            group["frames"] += gap["frames"]
            if label == "ready":
                group["max_result"] = max(group.get("max_result", 0), event["max_result"])
                for field in ("wall_ns", "cpu_ns"):
                    group[field] = group.get(field, 0) + event[field]
                if gap.get("xrun_delta") is not None:
                    key_name = "rise" if gap["xrun_delta"] else "flat"
                    group[key_name] = group.get(key_name, 0) + 1
            if duration:
                group[duration] = group.get(duration, 0) + 1
        pending[key]["gaps"] -= 1
        pending[key]["frames"] -= gap["frames"]
    if not possible_widths(pending, widest, True):
        raise ValueError("invalid omitted final event totals")
    return dict(total=total, omitted=pending, retained_earlier=earlier)


def late_coverage(text, name, lines, total, retained):
    """Subtract actual timing categories without inferring any omitted clock positions."""
    result = {}
    observed = [0, 0]
    labels = {"below": "short", "reached": "long", "unavailable": "unavailable"}
    keys = [k for k in labels if total[k]["gaps"]]
    for key, line in zip(keys, lines, strict=True):
        match = re.fullmatch(
            rf"{name} raw gap late intervals with {labels[key]} runnable wait: "
            r"dequeue only (\d{1,20}), delivery only (\d{1,20}), both (\d{1,20}), neither (\d{1,20})", line)
        if not match:
            raise ValueError("invalid late interval group")
        counts = list(map(int, match.groups()))
        rest = [n-r for n, r in zip(counts, retained[key], strict=True)]
        if sum(counts) != total[key]["gaps"] or min(rest) < 0:
            raise ValueError("late intervals disagree with retained packets or wait totals")
        result[key] = dict(total=counts, omitted=rest)
        observed[0] += counts[0]+counts[2]
        observed[1] += counts[1]+counts[2]
    for stage, expected in zip(("dequeue", "delivery"), observed, strict=True):
        row, = re.findall(rf"^{name} {stage}: (\d+) late intervals, (\d+) with timestamp gaps,", text, re.M)
        late, during = map(int, row)
        if during != expected or during > late:
            raise ValueError("late intervals disagree with input totals")
    return result


BEFORE_FIELDS = ("previous", "callback_wait", "timeout_wait", "other_wait", "poll_work", "between", "setup")


def before_parts(poll, before):
    """Partition a known pre-wait span, keeping partial poll evidence unavailable."""
    from pipewire_cycles import earlier_polls

    earlier = poll.get("intervening_ns")
    if earlier is None:
        return None
    setup = poll["spa_phases"]["before"]["wall_ns"]
    between = poll["before_final_poll_ns"]-earlier
    waits = [0, 0, 0]
    if poll["intervening_polls"]:
        groups = earlier_polls(poll)
        if not groups or any("wait_ns" not in row for row in groups.values()):
            return None
        waits = [groups.get(k, {}).get("wait_ns", 0) for k in ("callback", "timeout", "other")]
    elif earlier:
        raise ValueError("intervening duration without polls")
    parts = [before-setup-between-earlier, *waits, earlier-sum(waits), between, setup]
    if min(parts) < 0:
        raise ValueError("inconsistent pre-wait phases")
    return parts


def check_before_wait(parent, detail):
    """Only fully classified pre-wait spans contribute to the seven totals."""
    measured, ns, reached = detail["measured"], detail["ns"], detail["reached"]
    eligible, before, long = parent["measured"], parent["ns"][0], parent["reached"][0]
    if (type(measured) is not int or not 0 <= measured <= eligible
            or any(type(row) is not list or len(row) != len(BEFORE_FIELDS) for row in (ns, reached))
            or any(type(n) is not int or n < 0 for n in ns+reached)
            or sum(ns) > min(before, measured*(2**64-1)) or measured == eligible and sum(ns) != before
            or max(ns[1:4]+ns[6:]) > measured*(2**32-1)
            or max(reached) > min(measured, long)
            or any(t*RATE < n*10**9 for t, n in zip(ns, reached))):
        raise ValueError("invalid pre-wait totals")


def check_other_totals(before, split):
    """Only measured splits contribute. The same mixed gap can reach both thresholds."""
    if not isinstance(split, dict):
        raise ValueError("invalid other wait summary")
    measured = split.get("measured")
    if (type(measured) is not int or not 0 <= measured <= before["measured"]
            or any(type(split.get(k)) is not list or len(split[k]) != size
                   or any(type(n) is not int or n < 0 for n in split[k])
                   for k, size in (("groups", 3), ("polls", 2), ("ns", 2), ("reached", 2)))):
        raise ValueError("invalid other wait fields")
    groups, polls, ns, reached = (split[k] for k in ("groups", "polls", "ns", "reached"))
    missing = before["measured"]-measured
    bound = 2**32-1
    if (sum(groups) > measured or sum(polls) > sum(groups)*(2**64-1)
            or sum(ns) > sum(groups)*bound or not 0 <= before["ns"][3]-sum(ns) <= missing*bound
            or not max(reached) <= before["reached"][3] <= sum(groups)+missing
            or sum(reached) > before["reached"][3]+groups[2]
            or before["reached"][3] > sum(reached)+groups[2]+missing):
        raise ValueError("other waits disagree with earlier phases")
    for i in range(2):
        count = groups[i]+groups[2]
        if (polls[i] < count or polls[i] and not count or ns[i] > count*bound
                or reached[i] > count or ns[i]*RATE < reached[i]*10**9):
            raise ValueError("invalid ready or interrupted poll totals")


def other_coverage(name, line, result, observed):
    match = re.fullmatch(
        rf"{name} late dequeue other waits: measured (\d{{1,20}}) of (\d{{1,20}}), "
        r"ready/interrupted/mixed gaps (\d{1,20})/(\d{1,20})/(\d{1,20}), ready/interrupted polls "
        r"(\d{1,39})/(\d{1,39}), wait (\d{1,39})/(\d{1,39}) ns, at least prior duration (\d{1,20})/(\d{1,20})", line)
    if not match or int(match[2]) != result["total"]["before_wait"]["measured"]:
        raise ValueError("invalid other wait summary")
    measured, _, *values = map(int, match.groups())
    total = dict(measured=measured, groups=values[:3], polls=values[3:5], ns=values[5:7], reached=values[7:])
    rest = dict(measured=measured-observed["measured"])
    for key in ("groups", "polls", "ns", "reached"):
        rest[key] = [a-b for a, b in zip(total[key], observed[key], strict=True)]
    for scope, split in (("total", total), ("omitted", rest)):
        check_other_totals(result[scope]["before_wait"], split)
        result[scope]["other_waits"] = split


def other_poll_waits(retained, polls, ready, gaps, *, observed=None):
    """Split the measured non-callback, non-timeout waits on retained late gaps."""
    groups = {}
    for index, prior, parts in retained:
        poll = polls[index]
        work = poll.get("intervening_work", {})
        count = poll["intervening_polls"] - work.get("with_callback", 0) - work.get("timeouts", 0)
        wait = parts[3]
        event = ready[index]
        if observed is not None:
            observed["measured"] += 1
        if not count:
            if wait or event is not None:
                raise ValueError("other wait without an intervening poll")
            continue
        interrupted = work.get("interrupted")
        if event is not None:
            positive = event["wait_ns"]
            if (interrupted is None or interrupted + event["count"] != count or positive is None
                    or not 0 <= positive <= wait or not interrupted and positive != wait):
                raise ValueError("inconsistent ready and interrupted waits")
            kind = "mixed" if interrupted else "ready"
        elif interrupted == count:
            kind, positive = "interrupted", 0
        else:
            # Old traces may lack a ready line or an interrupt count.
            kind, positive = "unknown", None
        if observed is not None:
            if positive is None:
                observed["measured"] -= 1
            else:
                observed["groups"][("ready", "interrupted", "mixed").index(kind)] += 1
                for i, (n, duration) in enumerate(((count-interrupted, positive), (interrupted, wait-positive))):
                    observed["polls"][i] += n
                    observed["ns"][i] += duration
                    observed["reached"][i] += int(duration * RATE >= prior * 10**9)
        group = groups.setdefault(kind, dict(gaps=0, polls=0, wait_ns=0, reached=0))
        group["gaps"] += 1
        group["polls"] += count
        group["wait_ns"] += wait
        group["reached"] += int(wait * RATE >= prior * 10**9)
        if positive is not None:
            group["ready_ns"] = group.get("ready_ns", 0) + positive
            group["interrupted_ns"] = group.get("interrupted_ns", 0) + wait - positive
            group["interrupted_polls"] = group.get("interrupted_polls", 0) + interrupted
        if event is not None:
            group["max_result"] = max(group.get("max_result", 0), event["max_result"])
        gap = gaps[index]
        delta = gap.get("xrun_delta")
        key = "unmatched" if delta is None else "rise" if delta else "flat"
        group[key] = group.get(key, 0) + 1
        if (overlap := gap.get("mix_overlap")) is not None:
            if not 0 <= overlap <= gap["frames"]:
                raise ValueError("invalid mixer overlap at intervening poll")
            group["mix_known"] = group.get("mix_known", 0) + 1
            group["mix_positive"] = group.get("mix_positive", 0) + int(overlap > 0)
    return groups


def before_coverage(name, line, result, retained):
    match = re.fullmatch(
        rf"{name} late dequeue before final wait: measured (\d{{1,20}}) of (\d{{1,20}}), "
        r"prior packet (\d{1,39}) ns, intervening waits callback/timeout/other (\d{1,39})/(\d{1,39})/(\d{1,39}) ns, "
        r"other poll work (\d{1,39}) ns, between polls (\d{1,39}) ns, setup (\d{1,39}) ns, "
        r"at least prior duration (\d{1,20}(?:/\d{1,20}){6})", line)
    if not match or int(match[2]) != result["total"]["measured"]:
        raise ValueError("invalid pre-wait summary")
    total = dict(measured=int(match[1]), ns=list(map(int, match.groups()[2:-1])),
                 reached=list(map(int, match[10].split("/"))))
    check_before_wait(result["total"], total)
    rest = dict(measured=total["measured"]-len(retained), ns=total["ns"].copy(), reached=total["reached"].copy())
    for _, prior, parts in retained:
        for i, ns in enumerate(parts):
            rest["ns"][i] -= ns
            rest["reached"][i] -= int(ns*RATE >= prior*10**9)
    check_before_wait(result["omitted"], rest)
    result["total"]["before_wait"] = total
    result["omitted"]["before_wait"] = rest


def dequeue_phases(name, line, gaps, timings, polls, coverage, *, before_line=None, ready=None, other_line=None):
    """Check complete late dequeue totals and isolate only the unlocated remainder."""
    from probe_relink import late_bucket

    match = re.fullmatch(
        rf"{name} late dequeue at raw gaps with short runnable wait: measured (\d{{1,20}}) of (\d{{1,20}}), "
        r"before/in/after final event wait (\d{1,39})/(\d{1,39})/(\d{1,39}) ns total, "
        r"at least prior duration (\d{1,20})/(\d{1,20})/(\d{1,20})", line)
    if not match or "below" not in coverage["late"]:
        raise ValueError("invalid late dequeue phase summary")
    measured, count, *values = map(int, match.groups())
    totals = coverage["late"]["below"]
    if not 0 <= measured <= count or not count or count != totals["total"][0]+totals["total"][2]:
        raise ValueError("phase count disagrees with late retrievals")
    result = dict(total=dict(gaps=count, measured=measured, ns=values[:3], reached=values[3:]))
    rest = values.copy()
    retained = []
    for index, (gap, span, poll) in enumerate(zip(gaps, timings, polls, strict=True)):
        prior, interval, _ = span
        wait = gap["wait_ns"]
        if wait is None or wait*RATE >= prior*10**9 or late_bucket(*span) not in (0, 2):
            continue
        count -= 1
        if not poll or not (phases := poll.get("spa_phases")) or interval >= 2**64:
            continue
        measured -= 1
        event = phases["wait"]["wall_ns"]
        after = poll["until_dequeue_ns"]-phases["before"]["wall_ns"]-event
        parts = [interval-event-after, event, after]
        if min(parts) < 0:
            raise ValueError("final event outside dequeue interval")
        if before_line is not None and (detail := before_parts(poll, parts[0])) is not None:
            retained.append((index, prior, detail))
        for i, ns in enumerate(parts):
            rest[i] -= ns
            rest[i+3] -= int(ns*RATE >= prior*10**9)
    events = coverage["final_events"]["omitted"]
    if (count != totals["omitted"][0]+totals["omitted"][2] or not 0 <= measured <= count
            or count-measured > events["unavailable"]["gaps"] or min(rest) < 0
            or max(rest[3:]) > measured or rest[4] > events["reached"]["gaps"]
            or measured-rest[4] > events["below"]["gaps"]
            or sum(rest[:3]) > measured*(2**64-1) or rest[1] > measured*(2**32-1)
            or sum(rest[:3]) < measured*(2_000_001 + (10**9+RATE-1)//RATE)
            or any(ns*RATE < n*10**9 for ns, n in zip(rest[:3], rest[3:]))):
        raise ValueError("inconsistent omitted late dequeue phases")
    result["omitted"] = dict(gaps=count, measured=measured, ns=rest[:3], reached=rest[3:])
    if before_line is not None:
        before_coverage(name, before_line, result, retained)
        observed = dict(measured=0, groups=[0]*3, polls=[0]*2, ns=[0]*2, reached=[0]*2)
        if ready is not None:
            result["retained_other"] = other_poll_waits(retained, polls, ready, gaps, observed=observed)
        if other_line is not None:
            other_coverage(name, other_line, result, observed)
    return result


def raw_wait_coverage(text, name, gaps, omitted):
    """Subtract the retained edges without assigning omitted gaps to windows."""
    prefix = f"{name} raw gap runnable wait"
    lines = [line for line in text.splitlines() if line.startswith(prefix)]
    peaks = [line for line in text.splitlines() if line.startswith(f"{name} raw gap peak relative wait")]
    delays = [line for line in text.splitlines() if line.startswith(f"{name} raw gap short wait dispatch")]
    pauses = [line for line in text.splitlines() if line.startswith(f"{name} raw gap stream pauses")]
    events = [line for line in text.splitlines() if line.startswith(f"{name} raw gap final event wait")]
    late = [line for line in text.splitlines() if line.startswith(f"{name} raw gap late intervals")]
    phases = [line for line in text.splitlines() if line.startswith(f"{name} late dequeue at raw gaps")]
    before = [line for line in text.splitlines() if line.startswith(f"{name} late dequeue before final wait")]
    other = [line for line in text.splitlines() if line.startswith(f"{name} late dequeue other waits")]
    if other and (len(other) != 1 or not before):
        raise ValueError("duplicate or unpaired other wait summary")
    if before and (len(before) != 1 or not phases):
        raise ValueError("duplicate or unpaired pre-wait summary")
    if phases and (len(phases) != 1 or not events or not late):
        raise ValueError("duplicate or unpaired late dequeue phases")
    if late and not lines:
        raise ValueError("unpaired late interval summary")
    if events and not lines:
        raise ValueError("unpaired final event wait summary")
    if pauses and not lines:
        raise ValueError("unpaired raw gap pause summary")
    if delays and not lines:
        raise ValueError("unpaired short wait dispatch summary")
    if len(peaks) > 1 or peaks and not lines:
        raise ValueError("duplicate or unpaired relative wait peak")
    if not lines:
        return None  # Legacy traces and inputs without gaps.
    if not gaps:
        raise ValueError("raw wait summary without any gaps")
    total, pending = wait_buckets(prefix, lines)
    widest, = re.findall(rf"^{name} input: \d+ packets, forward gaps \d+, widest (\d{{1,20}}) frames,", text, re.M)
    widest = int(widest)
    if not 96 < widest < 2**64 or not 0 <= omitted < 2**64-len(gaps):
        raise ValueError("invalid raw gap range")
    from probe_relink import late_bucket, trace_timing
    _, timings, elapsed = trace_timing(text, name, len(gaps))
    retained = {key: [0]*4 for key in total}
    for edge, (prior, dequeue, delivery) in zip(gaps, timings, strict=True):
        wait = edge["wait_ns"]
        if (not 0 < prior < 2**64 or not 96 < edge["frames"] <= widest
                or wait is not None and not 0 <= wait < 2**64):
            raise ValueError("invalid retained raw gap timing")
        key = "unavailable"
        if wait is not None:
            key = "reached" if wait * RATE >= prior * 10**9 else "below"
        retained[key][late_bucket(prior, dequeue, delivery)] += 1
        pending[key]["gaps"] -= 1
        pending[key]["frames"] -= edge["frames"]
    if sum(r["gaps"] for r in pending.values()) != omitted:
        raise ValueError("unaccounted raw gaps")
    result = dict(total=total, omitted=pending)
    if late:
        result["late"] = late_coverage(text, name, late, total, retained)
    if events or f"{name} ready pairs:" in text:
        polls, ready, groups = poll_observations(text, name, elapsed, omitted, timings=timings)
        order = [r["before_callback"] for r in ready if r and "before_callback" in r]
        if order:
            result["ready_order"] = dict(before=sum(order), after=len(order)-sum(order))
        if groups is not None:
            result["ready_pairs"] = groups
        if events:
            result["final_events"] = event_coverage(name, events, gaps, timings, polls, ready, total["below"], widest)
            if phases:
                result["dequeue_phases"] = dequeue_phases(
                    name, phases[0], gaps, timings, polls, result, before_line=before[0] if before else None,
                    ready=ready, other_line=other[0] if other else None)
    if pauses:
        result["stream_pauses"] = pause_totals(text, name, pauses, gaps, omitted)
    remaining = pending.copy()
    if delays:
        delayed = result["delayed"] = delayed_coverage(text, name, delays, gaps, timings)
        # Split the short-wait subset before testing the widest gap. The
        # omitted peak's elapsed time is unknown, so try either partition.
        remaining["delayed"] = delayed["omitted"]
        remaining["below"] = {k: v-delayed["omitted"][k] for k, v in pending["below"].items()}
    maximum_seen = any(edge["frames"] == widest for edge in gaps)
    candidates = [None]
    if peaks:
        peak = result["relative_peak"] = relative_peak(peaks[0], name, gaps, timings, total, omitted)
        if not peak["retained"]:
            if not 96 < peak["frames"] <= widest:
                raise ValueError("invalid omitted peak width")
            labels = ["reached"] if total["reached"]["gaps"] else ["below"]
            if delays and labels == ["below"]:
                labels.append("delayed")
            candidates = [(label, peak["frames"]) for label in labels]
    if not any(possible_widths(remaining, widest, maximum_seen, choice) for choice in candidates):
        raise ValueError("impossible omitted raw gap lengths or unaccounted widest gap")
    sums = [line for line in text.splitlines() if line.startswith(f"{name} raw gap frames:")]
    if sums:
        frames = sum(r["frames"] for r in total.values())
        if len(sums) != 1 or not sums[0].startswith(f"{name} raw gap frames: {frames} total,"):
            raise ValueError("inconsistent raw gap frame total")
    return result


class Track:
    """Keep two adjacent driver snapshots and one window of measured wakes."""

    def __init__(self, name, node, text):
        self.name = name
        self.node = node
        self.pairs, self.omitted = gap_history(text, name, allow_prefix=True)
        self.endpoints = {int(t) for pair in self.pairs for t in pair}
        self.counts = {}
        self.ordinal = -1
        self.positions = {}
        self.returns = {int(b) for _, b in self.pairs} if not self.omitted else set()
        self.nearby = {}
        self.clock = None
        self.previous = None
        self.invalid = None
        self.latest_signal = 0
        self.baseline = None
        self.last = None
        self.missing = 0
        self.windows = []
        self.window = None

    def finish_window(self):
        if self.window is None:
            return
        self.window["wake_stats"] = {
            key: wake_stats(self.observed[key], waits) for key, waits in self.wakes.items()}
        self.windows.append(self.window)
        self.window = None

    def add(self, clock, cycle):
        value = cycle["inputs"].get(self.node)
        if self.clock is None and value is not None:
            self.clock = clock
        if clock != self.clock:
            return
        frame = ticks(cycle["stamp"])
        prior = self.previous
        self.previous = cycle
        if not self.invalid:
            if cycle["driver"] != clock:
                self.invalid = "missing or mismatched driver"
            elif not cycle["duration"]:
                self.invalid = "zero driver duration"
            elif cycle["rate"] != "1/48000":
                self.invalid = "unsupported driver rate"
            elif prior and frame <= ticks(prior["stamp"]):
                delta = frame - ticks(prior["stamp"])
                self.invalid = f"non-increasing driver clock ({delta} frames)"
        self.ordinal += 1
        if self.returns and not self.invalid:
            if frame in self.endpoints:
                self.positions[frame] = self.ordinal
            # Keep at most three small observations per return, independent of
            # recording length and five-minute boundaries. Never retain follower JSON.
            if frame in self.returns or (prior and ticks(prior["stamp"]) in self.returns):
                for idx, row in ((self.ordinal-1, prior), (self.ordinal, cycle)):
                    if row is not None and idx not in self.nearby:
                        self.nearby[idx] = {k: row[k] for k in ("stamp", "duration", "inputs")}
        # Ignore unrelated trailing observations after the last visible node.
        # A reappearance makes every intervening driver observation relevant.
        if value is None:
            self.missing += 1
            if not self.invalid and frame in self.endpoints:
                self.counts.setdefault(frame, None)
            return
        if self.invalid:
            raise ValueError(f"{self.name} profiler: {self.invalid}")
        if self.baseline is None:
            self.origin = frame
            self.baseline = self.last = value
        if value < self.last:
            raise ValueError("counter reset inside profile")
        if frame in self.endpoints:
            self.counts[frame] = value
        self.last_frame = frame
        index = (frame - self.origin) // WINDOW
        if index >= 120:
            raise ValueError("profiler span exceeds ten hours")
        if not self.window or index != self.window["index"]:
            self.finish_window()
            self.window = dict(index=index, first_frame=frame-self.origin, visible=0,
                               absent_before=0, xruns=0, unpaired_xruns=0)
            self.observed = Counter()
            self.wakes = dict(flat=[], rise=[], unpaired=[])
        # Bound memory even for bogus profiles with a one-frame quantum.
        if self.window["visible"] >= 500_000:
            raise ValueError("too many observations in one window")
        self.window["visible"] += 1
        self.window["last_frame"] = frame-self.origin
        self.window["absent_before"] += self.missing
        self.missing = 0
        delta = value - self.last
        self.window["xruns"] += delta
        self.last = value
        sample, group, self.latest_signal = observe_wake(cycle, prior, self.node, self.latest_signal)
        if group == "unpaired":
            self.window["unpaired_xruns"] += delta
        self.observed[group] += 1
        if sample["wake_ns"] is not None:
            self.wakes[group].append(sample["wake_ns"])

    def finish(self, text):
        self.finish_window()
        visible = sum(w["visible"] for w in self.windows)
        if visible < 2:
            raise ValueError("insufficient capture samples")
        cycles = visible + sum(w["absent_before"] for w in self.windows)
        counts = {t: n for t, n in self.counts.items() if t <= self.last_frame}
        gaps = gap_edges(text, self.name, counts, self.pairs)
        result = dict(cycles=cycles, visible=visible, xruns=self.last-self.baseline,
                      omitted_gaps=self.omitted, gaps=gaps, windows=self.windows)
        if self.omitted:
            result["return_cycles"] = None
        else:
            spans = [(self.positions[int(a)], self.positions[int(b)]) if gap["window"] == "matched" else None
                     for (a, b), gap in zip(self.pairs, gaps, strict=True)]
            result["return_cycles"] = return_cycles(self.nearby, self.node, self.pairs, spans)
        if coverage := raw_wait_coverage(text, self.name, gaps, self.omitted):
            result["raw_gap_waits"] = coverage
        return result


def gap_evidence(text, name, track):
    """Classify a gap once. Never add worker time or xrun counts across ranges."""
    from probe_relink import trace_intervals

    gaps = track["gaps"]
    periods = [None] * len(gaps)
    if re.search(rf"^{name} gap (?:buffer|handoff):", text, re.M):
        _, timings = trace_intervals(text, name, len(gaps))
        periods = [row[0] for row in timings]
    evidence = []
    for edge, frames in zip(gaps, periods, strict=True):
        delta = edge["xrun_delta"]
        change = "unknown" if delta is None else "rise" if delta else "flat"
        wait = edge["wait_ns"]
        if wait is None:
            delay = "unknown"
        elif not wait:
            delay = "zero"
        elif frames is None:
            delay = "positive"
        else:
            delay = "long" if wait*48000 >= frames*1_000_000_000 else "short"
        pair = track["return_cycles"][len(evidence)] if track["return_cycles"] is not None else None
        changes = []
        for edge_name in ("returning", "following"):
            increment = pair[edge_name] if pair else None
            changes.append("unknown" if increment is None else "rise" if increment else "flat")
        evidence.append(("unique", change, delay, *changes))
    return evidence


def mix_windows(text, result, total):
    """Split the union once on the mixer clock, independent of driver origins."""
    mix = result["mix_loss"]
    if mix is None or mix["ranges"] is None:
        return None
    if total > 120 * WINDOW:
        raise ValueError("mix exceeds ten hours")
    names = ("system", "microphone")
    evidence = {name: gap_evidence(text, name, result[name]) for name in names}

    def owner(part, name):
        if name not in part:
            return None
        gaps = part[name]["gaps"]
        if gaps is None:
            return ("incomplete", None, None)
        if len(gaps) != 1:
            return ("ambiguous" if gaps else "unmatched", None, None)
        return evidence[name][gaps[0]]

    def fields(key):
        if key is None:
            return None
        data = dict(match=key[0], xrun=key[1], wait=key[2])
        if len(key) == 5:
            data.update(returning=key[3], following=key[4])
        return data

    counts = [Counter() for _ in range(0, total, WINDOW)]
    for part in mix["ranges"]:
        start = part["start"]
        stop = start + part["frames"]
        pair = tuple(owner(part, name) for name in names)
        while start < stop:
            index = start // WINDOW
            end = min(stop, (index+1)*WINDOW)
            counts[index][pair] += end-start
            start = end
    windows = []
    for i, groups in enumerate(counts):
        row = dict(start=i*WINDOW, end=min((i+1)*WINDOW, total), groups=[],
                   system_only=0, microphone_only=0, shared=0)
        # Preserve the original aggregates even when different return patterns
        # share the same gap-wide counter change and wait category.
        row["return_groups"] = []
        combined = Counter()
        for (left, right), frames in groups.items():
            combined[left and left[:3], right and right[:3]] += frames
            row["return_groups"].append(dict(frames=frames, system=fields(left), microphone=fields(right)))
        for (left, right), frames in combined.items():
            kind = "shared" if left and right else "system_only" if left else "microphone_only"
            row[kind] += frames
            row["groups"].append(dict(frames=frames, system=fields(left), microphone=fields(right)))
        windows.append(row)
    if any(sum(w[key] for w in windows) != mix[key] for key in ("system_only", "microphone_only", "shared")):
        raise ValueError("loss windows disagree with mix totals")
    return windows


def report(text, items):
    tracks = [Track(name, node, text) for name, node in zip(("system", "microphone"), NODES, strict=True)]
    for clock, cycle in profile_cycles(items):
        for track in tracks:
            track.add(clock, cycle)
    result = {track.name: track.finish(text) for track in tracks}
    total, result["mix_loss"] = mixer_report(text, result)
    result["mix_windows"] = mix_windows(text, result, total)
    return result


def pressure_window(result, row):
    """Cross-check one three-second pressure trial against its independent probe readings."""
    mix = result["mix_loss"]
    pulse = mix and mix.get("pulse_loss")
    rejected = row["exit"] == 1
    if (row["exit"] not in (0, 1) or not pulse or not result["mix_windows"]
            or pulse["trace"] != ("rejected" if rejected else "regular")
            or pulse["seconds"] != 3 or not all(pulse["positions_checked"].values())):
        raise ValueError("incomplete pressure window")
    window, = result["mix_windows"]
    track, = pulse["windows"]
    if (window["end"] != 3*RATE or track["end"] != window["end"]
            or track["missing"]["both"] != window["shared"]
            or track["any_missing"] != sum(group["frames"] for group in window["groups"])):
        raise ValueError("pressure and mixer windows disagree")
    shared = [0, 0, 0]
    for part in mix["ranges"]:
        if "system" in part and "microphone" in part:
            start, end = part["start"], part["start"] + part["frames"]
            for i in range(3):
                shared[i] += max(0, min(end, (i+1)*RATE) - max(start, i*RATE))
    if shared != row["shared_by_second"]:
        raise ValueError("shared positions disagree with pulse seconds")

    xruns = {}
    for name in ("system", "microphone"):
        xruns[name] = result[name]["xruns"]
        # The full profile can cover more cycles than the process lifetime.
        if xruns[name] < row["extended"]["profiles"][name]["xruns"]:
            raise ValueError("lost xrun increments from the probe lifetime")
        counts = row[name]
        missing = sum(counts[key] for key in ("expired", "holes", "underrun"))
        if missing != track["missing"][name] or missing != window[name+"_only"] + window["shared"]:
            raise ValueError("per-input pressure loss disagrees with mixer")
    summary = dict(trace=pulse["trace"], missing=track["missing"], any_missing=track["any_missing"],
                   profile_xruns=xruns, groups=window["groups"])
    if rejected:
        if "offsets" in row or "calibration" in pulse or "excursion" in pulse or "offset_frames" in track:
            raise ValueError("offsets on rejected pressure trial")
        return summary

    offsets = row["offsets"]
    if len(offsets) != 3 or (track.get("pairs"), track.get("first_pair")) != (3, 0):
        raise ValueError("expected three paired pressure markers")
    peak = max(range(3), key=lambda i: abs(offsets[i]-offsets[0]))
    change = offsets[-1]-offsets[0]
    excursion = offsets[peak]-offsets[0]
    if (track["offset_frames"] != dict(first=offsets[0], last=offsets[-1], minimum=min(offsets),
                                       maximum=max(offsets), peak_pair=peak, peak_change=excursion)
            or pulse["calibration"]["change_frames"] != change
            or (pulse["excursion"]["pair"], pulse["excursion"]["change_frames"]) != (peak, excursion)):
        raise ValueError("pressure offsets disagree with pulse windows")
    summary.update(change_frames=change, peak_pair=peak, peak_change=excursion)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("profiler", type=Path)
    args = parser.parse_args()
    try:
        if args.trace.stat().st_size > 8 << 20:
            parser.error("trace exceeds 8 MiB")
        text = args.trace.read_text(encoding="utf-8")
        with args.profiler.open(encoding="utf-8") as source:
            result = report(text, records(source))
    except (OSError, UnicodeError, RecursionError):
        parser.error("cannot read the trace or profiler JSON")
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
