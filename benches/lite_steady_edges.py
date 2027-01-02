"""Compare real packet returns with scheduled capture snapshots during steady recording."""
from collections import defaultdict
import re

from audio_gaps import mix_losses
from lite_pause_return import packet_return, return_signals
from lite_steady_coverage import attach_native, loss_coverage
from lite_steady_dispatch import dispatch_rises
from lite_steady_poll import short_waits
from pipewire_cycles import ticks as frame
from worker_trace_pair import NODES


def scope(ticks, by_frame, before, end):
    """Never interpolate or choose one of several same-time profiler observations."""
    if before >= end:
        return "nonforward"
    if not by_frame.get(before) or not by_frame.get(end):
        first, last = frame(ticks[0]["stamp"]), frame(ticks[-1]["stamp"])
        return "outside" if before < first or end > last else "unobserved"
    if len(by_frame[before]) != 1 or len(by_frame[end]) != 1:
        return "ambiguous"
    a, b = by_frame[before][0], by_frame[end][0]
    if b+1 == len(ticks):
        return "outside"
    for i in range(a, b+1):
        x, y = ticks[i:i+2]
        if x["sequence"]+1 != y["sequence"]:
            return "skipped"
        if frame(x["stamp"])+x["duration"] != frame(y["stamp"]):
            return "irregular"
    return a, b


def bracket(signal, callback):
    if signal is None or signal["state"] != "ordered" or callback is None:
        return "unknown"
    low, high = callback
    if low > high or signal["wake_ns"] > signal["finish_ns"]:
        raise ValueError("invalid callback or follower bounds")
    if signal["wake_ns"] <= low <= high <= signal["finish_ns"]:
        return "inside"
    if high < signal["wake_ns"] or low > signal["finish_ns"]:
        return "outside"
    return "uncertain"


def summarize(rows):
    complete = [r for r in rows if r["scope"] == "matched"]
    scopes = defaultdict(int)
    for r in rows:
        scopes[r["scope"]] += 1
    result = dict(scopes=dict(scopes))
    for key in ("xruns", "next_xruns", "wait_ns", "mix_overlap"):
        values = [r[key] for r in complete if r[key] is not None]
        result[key] = dict(known=len(values), positive=sum(v > 0 for v in values),
                           maximum=max(values, default=None))
    for i, name in enumerate(("previous", "current", "following")):
        counts = defaultdict(int)
        for r in complete:
            counts[r["bracket"][i]] += 1
        result[name] = dict(counts)
    return result


def adjacent_returns(rows, omitted, packets, counters):
    """Classify consecutive packet gaps and count each observed xrun delta once."""
    ids = [r["packet_index"] for r in rows]
    if (ids != sorted(set(ids)) or (ids and (ids[0] < 1 or ids[-1]+omitted >= packets))
            or any(b < a for a, b in zip(counters, counters[1:]))):
        raise ValueError("invalid packet order or xrun counters")
    groups = {}
    during = set()
    following = set()
    for i, row in enumerate(rows):
        if row["scope"] != "matched":
            continue
        prior = i > 0 and ids[i-1]+1 == ids[i]
        if i+1 == len(ids) and omitted:
            group = "truncated"
        elif i+1 < len(ids) and ids[i]+1 == ids[i+1]:
            group = "middle" if prior else "first"
        else:
            group = "last" if prior else "isolated"
        left, right = row["ticks"]
        if (not 0 <= left < right < len(counters)-1
                or counters[right]-counters[left] != row["xruns"]
                or counters[right+1]-counters[right] != row["next_xruns"]):
            raise ValueError("inconsistent matched xrun interval")
        # Endpoints are indices into this input's observations. A run of
        # adjacent gaps can reuse the edge immediately after a return.
        if prior and rows[i-1]["scope"] == "matched" and rows[i-1]["ticks"][1] != left:
            raise ValueError("consecutive gaps must share the intervening packet clock")
        row["group"] = group
        counts = groups.setdefault(group, dict(count=0, rises=0, delta=0))
        counts["count"] += 1
        counts["rises"] += int(row["next_xruns"] > 0)
        counts["delta"] += row["next_xruns"]
        during.update(range(left, right))
        following.add(right)

    def total(edges):
        return sum(counters[i+1]-counters[i] for i in edges)

    union = during | following
    repeated = sum(r["xruns"]+r["next_xruns"] for r in rows if r["scope"] == "matched") - total(union)
    return dict(groups=groups, interval_only=total(during-following), shared=total(during & following),
                following_only=total(following-during), remainder=counters[-1]-counters[0]-total(union),
                repeated=repeated)


def late_by_wait(source, rows, edges, spans, omitted):
    """Retain local packet timing even when no driver counter can be paired."""
    from probe_relink import late_bucket

    groups = {}
    totals = [0]*4
    for row, edge, span in zip(rows, edges, spans, strict=True):
        prior, dequeue, delivery = span
        wait = edge["wait_ns"]
        if (edge["frames"] != row["frames"] or edge["start"] != row["start"]
                or prior != row["prior_frames"] or prior <= 0 or min(dequeue, delivery) < 0
                or wait is not None and wait < 0):
            raise ValueError("inconsistent packet timing")
        if row["scope"] == "matched":
            if wait != row["wait_ns"] or row["xruns"] < 0:
                raise ValueError("inconsistent matched worker interval")
            signal = "rise" if row["xruns"] else "flat"
        else:
            signal = "unmatched"
        kind = ("unknown" if wait is None else
                "long" if wait*48000 >= prior*10**9 else "short")
        index = late_bucket(*span)
        groups.setdefault(kind+"_"+signal, [0]*4)[index] += 1
        totals[index] += 1
    missing = {}
    for name, single in zip(("retrieval", "delivery"), totals[:2], strict=True):
        late, count = source[name]["gap"]
        remaining = late-single-totals[2]
        if count != len(rows)+omitted or not 0 <= remaining <= omitted:
            raise ValueError("late gap trace disagrees with the whole input")
        missing[name] = remaining
    return dict(groups=groups, omitted=missing)


def _unpaired(row, reason, ticks, node, by_frame, before, after, server_window):
    row["scope"] = reason
    if reason in ("skipped", "irregular", "ambiguous"):
        from lite_driver_steps import discontinuity

        starts, ends = by_frame[before], by_frame[after]
        clock = discontinuity(ticks, node, starts, ends)
        if server_window is not None:
            low, high = server_window
            # Signed offsets on the scheduled clock, never absolute times.
            row["candidate_ticks"] = (starts[0], starts[-1], ends[0], ends[-1])
            clock["relative_ns"] = [ticks[starts[0]]["stamp"]-low, ticks[ends[-1]]["stamp"]-high]
            clock["core_ns"] = [ticks[starts[-1]]["stamp"]-low, ticks[ends[0]]["stamp"]-high]
        row["driver_clock"] = clock
    if reason == "ambiguous":
        from lite_driver_steps import candidate_bounds

        # Bracket capture changes for all possible endpoints, even beyond
        # the detailed trace. Never turn a bound into a matched callback.
        bounds = candidate_bounds(ticks, (node,), by_frame[before], by_frame[after])
        if row["driver_clock"]["xruns"] != bounds["xruns"][node]:
            raise ValueError("inconsistent repeated counter range")
        row["capture_bounds"] = bounds["xruns"][node]
        row["skip_bounds"] = bounds["skipped"]


def compact_edges(text, name, source, rows, omitted):
    """Parse ordered private edges independently of profiler availability."""
    if not any(tag in text for tag in ("Private gap tail ", "Private edge ", "Private direct ")):
        return None
    headers = [line for line in text.splitlines() if line.startswith(f"Private gap tail {name}")]
    if len(headers) != 1 or not (m := re.fullmatch(
            rf"Private gap tail {name}: (\d+) intervals, (\d+) omitted", headers[0])):
        raise ValueError("missing or invalid private gap tail")
    count, remaining = map(int, m.groups())
    lines = [line for line in text.splitlines() if line.startswith(f"Private edge {name}")]
    if (count != len(lines) or count != min(4096, omitted) or count+remaining != omitted
            or len(rows)+omitted != source["gaps"] or (omitted and len(rows) != 64)):
        raise ValueError("incomplete private gap tail")
    last = rows[-1]["packet_index"] if rows else 0
    edges = []
    for index, line in enumerate(lines, 64):
        m = re.fullmatch(rf"Private edge {name}: (\d+) (\d+) (-?\d+) (\d+) (\d+) (\d+) ([LSU])(?: ([LSU])(?: ([LSUNOMWD]|[ECTIR][LSU]))?)?", line)
        if not m:
            raise ValueError("invalid private edge")
        seq, packet, start, width, before, after = map(int, m.groups()[:6])
        if (max(before, after, abs(start)) >= 2**64 or seq != index or not last < packet < source["packets"]
                or packet+source["gaps"]-index-1 >= source["packets"]
                or not 96 < width <= source["widest"]):
            raise ValueError("invalid private gap order or width")
        last = packet
        edge = dict(packet_index=packet, before=before, after=after, start=start, frames=width, wait_class=m[7])
        if m[8] is not None:
            edge["event_class"] = m[8]
        if m[9] is not None:
            edge["peer_class"] = m[9]
        edges.append(edge)
    tracked = rows + edges
    previous = -1
    for line in text.splitlines():
        if not line.startswith(f"Private direct {name}"):
            continue
        match = re.fullmatch(rf"Private direct {name}: (\d+) ([BTPNRFAMGS])", line)
        if not match or not previous < int(match[1]) < len(tracked):
            raise ValueError("invalid private direct phase")
        previous = int(match[1])
        row = tracked[previous]
        if previous >= 64 and (row.get("event_class"), row.get("peer_class")) != ("S", "N"):
            raise ValueError("inconsistent private direct phase")
        row["direct_phase"] = match[2]
    return dict(rows=edges, omitted=remaining)


def tone_tail(text, name, source, rows, omitted, ticks, node, by_frame, server_window=None):
    """Match compact overflow edges only for the opt-in private tone analysis."""
    tail = compact_edges(text, name, source, rows, omitted)
    if tail is None:
        return None
    for edge in tail["rows"]:
        edge.pop("packet_index")
        before, after = edge.pop("before"), edge.pop("after")
        match = scope(ticks, by_frame, before, after)
        if isinstance(match, str):
            _unpaired(edge, match, ticks, node, by_frame, before, after, server_window)
        else:
            a, b = match
            left, right, following = (ticks[i]["inputs"][node] for i in (a, b, b+1))
            if not left <= right <= following:
                raise ValueError("decreasing private xrun counter")
            edge.update(scope="matched", xruns=right-left, next_xruns=following-right)
            if server_window is not None:
                edge["ticks"] = [a, b]
    return tail


def track_returns(inputs, text, clocks, records, *, load_bounds=None, server_window=None):
    both, = re.findall(r"^Lite both missing (\d+) frames$", text, re.M)
    lengths = re.findall(r"^(?:system|microphone): \d+/(\d+) aligned frames,", text, re.M)
    if len(lengths) != 2 or lengths[0] != lengths[1]:
        raise ValueError("expected the same mix length on both inputs")
    traces = mix_losses(text, inputs, int(both), int(lengths[0]), check_longest=False, allow_unclassified=True)
    result = {}
    for name, node in zip(("system", "microphone"), NODES, strict=True):
        ticks = clocks[name] if isinstance(clocks, dict) else clocks
        by_frame = defaultdict(list)
        for i, tick in enumerate(ticks):
            by_frame[frame(tick["stamp"])].append(i)
        (count, omitted), = re.findall(rf"^{name} gap trace: (\d+) intervals, (\d+) omitted$", text, re.M)
        count, omitted = int(count), int(omitted)
        total = inputs[name]["gaps"]
        cycles = re.findall(rf"^{name} gap cycles: (\d+) to (\d+), missing (\d+) input frames$", text, re.M)
        positions = re.findall(rf"^{name} gap position: (\d+) starts (-?\d+) for (\d+) frames$", text, re.M)
        ids = re.findall(rf"^{name} gap late: (\d+) packet (\d+) ", text, re.M)
        if [int(index) for index, _ in ids] != list(range(count)):
            raise ValueError("missing or unordered gap packet identifiers")
        if (count+omitted != total or count != min(64, total)
                or len(positions) != count or len(cycles) != count):
            raise ValueError("incomplete steady gap trace")
        rows = []
        for i, (clock, pos) in enumerate(zip(cycles, positions, strict=True)):
            before, end, width = map(int, clock)
            number, start, length = map(int, pos)
            if number != i or length != width or not 96 < width <= inputs[name]["widest"]:
                raise ValueError("invalid steady gap width or index")
            match = scope(ticks, by_frame, before, end)
            row = dict(index=i, packet_index=int(ids[i][1]), start=start, frames=width)
            rows.append(row)
            if isinstance(match, str):
                _unpaired(row, match, ticks, node, by_frame, before, end, server_window)
                continue
            left, right = match
            packet = packet_return(text, name, i, end, ticks, paused=False)
            signals = return_signals(records, ticks, end, name, None, packet)
            a, b, c = (ticks[j]["inputs"][node] for j in (left, right, right+1))
            overlap = None
            if traces and traces[name]["complete"]:
                overlap = sum(max(0, min(start+width, s["start"]+s["frames"])-max(start, s["start"]))
                              for s in traces[name]["spans"])
            row.update(scope="matched", ticks=[left, right], xruns=b-a, next_xruns=c-b, mix_overlap=overlap,
                       wait_ns=packet["worker"]["wait_ns"] if packet["worker"] else None,
                       packet=packet, signals=signals,
                       bracket=[bracket(s, packet["callback_ns"]) for s in signals])
        adjacency = adjacent_returns(rows, omitted, inputs[name]["packets"], [t["inputs"][node] for t in ticks])
        spans = attach_native(text, name, rows)
        coverage = loss_coverage(rows, omitted, traces and traces[name], inputs[name]["missing"])
        result[name] = dict(omitted=omitted, summary=summarize(rows), adjacency=adjacency, rows=rows,
                            coverage=coverage, dispatch_rises=dispatch_rises(rows, ticks))
        result[name]["short_waits"] = short_waits(rows, ticks)
        tail = tone_tail(text, name, inputs[name], rows, omitted, ticks, node, by_frame, server_window)
        if tail is not None:
            result[name]["tone_tail"] = tail
        if load_bounds is not None:
            from lite_driver_steps import summarize as summarize_steps
            from lite_steady_load import partition
            result[name]["steps"] = summarize_steps(ticks, node, result[name], cycles, by_frame, load_bounds)
            result[name]["load"] = partition(ticks, node, result[name], traces and traces[name],
                                               inputs[name]["missing"], load_bounds)
        if f"{name} raw gap runnable wait" in text:
            from recording_xrun_windows import raw_wait_coverage
            from recording_xruns import gap_edges
            edges = gap_edges(text, name, {}, [(a, b) for a, b, _ in cycles])
            for edge, row in zip(edges, rows, strict=True):
                edge["xrun_delta"] = row.get("xruns")
                edge["mix_overlap"] = row.get("mix_overlap")
            waits = raw_wait_coverage(text, name, edges, omitted)
            result[name]["late"] = late_by_wait(inputs[name], rows, edges, spans, omitted)
            if "late" in waits:
                result[name]["late"]["tail"] = {key: v["omitted"] for key, v in waits["late"].items()}
            if "dequeue_phases" in waits:
                result[name]["dequeue_phases"] = waits["dequeue_phases"]
            if "ready_pairs" in waits:
                result[name]["ready_pairs"] = waits["ready_pairs"]
            result[name]["short_total"] = waits["total"]["below"]
            if "final_events" in waits:
                result[name]["final_events"] = waits["final_events"]
        elif not count and f"{name} ready pairs:" in text:
            from full_hd_pairs import ready_pairs
            result[name]["ready_pairs"] = ready_pairs(text, name, [])
    return result
