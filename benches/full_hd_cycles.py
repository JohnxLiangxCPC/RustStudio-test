"""Align Full HD recording losses with bounded packet and profiler evidence."""
from empty_mix import coverage
from full_hd_dispatch import attach, delivery_order
from pipewire_cycles import ticks
from probe_pressure import counter_timeline, pressure_edges, xrun_intervals
from recording_xruns import NODES, follower_report, gap_history, mixer_report, profiles, return_cycles

TRACKS = ("system", "microphone")


def return_window(cycles, observation, lower, upper):
    """Keep the worker coverage only for uniquely owned transitions."""
    def transition(i, delta):
        if delta is None:
            return None
        return dict(delta=delta, in_worker=lower <= cycles[i-1]["stamp"] and cycles[i]["stamp"] <= upper)

    right = observation["cycle"]
    return dict(returning=transition(right, observation["returning"]),
                following=transition(right+1, observation["following"]))


def return_pattern(part, tracks):
    """Classify a disjoint mixer interval once across all affected inputs."""
    returning = set()
    pairs = []
    for name in TRACKS:
        if name not in part:
            continue
        owners = part[name]["gaps"]
        if len(owners) != 1:
            return "unknown"
        gap = tracks[name]["gaps"][owners[0]]
        window = gap.get("return_window")
        if not window or None in window.values():
            return "unknown"
        returning.add(gap["returning"])
        pairs.append((window["returning"]["delta"], window["following"]["delta"]))
    if len(returning) != 1:
        return "unknown"
    return "two_rises" if all(a > 0 and b > 0 for a, b in pairs) else "other"


def local_returns(text, records, lower, upper, pairs, packets, bounds):
    """Inspect islands of unique readings after unaligned_xruns verified both counters."""
    from collections import Counter
    from recording_xruns import profile_cycles

    rows = [row for _, row in profile_cycles(records) if lower <= row["stamp"] <= upper]
    stamps = [ticks(row["stamp"]) for row in rows]
    counts = Counter(stamps)
    unique = {t: i for i, t in enumerate(stamps) if ticks(lower) < t < ticks(upper) and counts[t] == 1}

    def adjacent(i):
        return (i+1 < len(rows) and stamps[i+1] in unique
                and stamps[i+1] - stamps[i] == rows[i]["duration"])

    def window(name, node, k, gap, bound):
        start, stop = pairs[name][k]
        left, right = unique.get(start), unique.get(stop)
        if (left is None or right is None or left >= right
                or gap["driver_step"] != stop-start or gap["prior_frames"] != rows[left]["duration"]
                or stop-start != gap["prior_frames"] + gap["frames"]
                or not all(adjacent(i) for i in range(left, right))):
            return None
        # Even gaps with unobserved endpoints can own a transition.
        def owners(t):
            return [j for j, (a, b) in enumerate(pairs[name]) if a < t <= b]

        if owners(stop) != [k]:
            return None
        def value(i):
            return rows[i]["inputs"][node]

        delta = value(right) - value(left)
        if bound != dict(minimum=delta, maximum=delta, observations=[1, 1]):
            raise ValueError("local counters disagree with gap bounds")
        following = None
        if adjacent(right) and not owners(stamps[right+1]):
            following = value(right+1) - value(right)
        sample = dict(gap_delta=delta, returning=value(right) - value(right-1), following=following)
        # A duplicate elsewhere must not establish a cycle number here. Require
        # both signals to be inside locally unique, closed clock intervals.
        if following is not None and "dispatch" in gap:
            previous, current = rows[right-1:right+1]
            if (previous["stamp"] <= previous.get("driver_signal", 0) < current["stamp"]
                    <= current.get("driver_signal", 0) < rows[right+1]["stamp"]):
                order = delivery_order(rows, right, dict(preceding=None, returning=None), gap["dispatch"])
                if order and "dequeue_ns" in order:
                    sample["driver_order"] = order
        return sample

    result = {}
    for name, node in zip(TRACKS, NODES, strict=True):
        result[name] = [window(name, node, k, gap, bound) for k, (gap, bound) in enumerate(
            zip(packets[name]["gaps"], bounds[name], strict=True))]

    def pattern(part):
        windows, stops = [], set()
        for name in TRACKS:
            if name not in part:
                continue
            owners = part[name]["gaps"]
            if len(owners) != 1:
                return "unknown"
            k, = owners
            sample = result[name][k]
            if sample is None or sample["following"] is None:
                return "unknown"
            windows.append(sample)
            stops.add(pairs[name][k][1])
        if len(stops) != 1:
            return "unknown"
        if all(w["gap_delta"] == w["following"] == 0 for w in windows):
            return "flat"
        if all(w["returning"] > 0 and w["following"] > 0 for w in windows):
            return "two_rises"
        return "other"

    _, mix = mixer_report(text, packets)
    loss = dict(flat=0, two_rises=0, other=0, unknown=0)
    for part in mix["ranges"]:
        loss[pattern(part)] += part["frames"]
    if sum(loss.values()) != mix["system_only"] + mix["microphone_only"] + mix["shared"]:
        raise ValueError("incomplete local counter coverage")
    return dict(windows=result, mix_frames=loss)


def split_loss(part, name, gaps, spans, cycles, node, base):
    """Assign a mixer range only within a unique, clock-aligned packet gap."""
    start, size = part["start"], part["frames"]
    owners = part[name]["gaps"]
    loss = dict(start=start, frames=size)
    if len(owners) != 1:
        return [dict(loss, status="ambiguous" if owners else "unmatched")]
    i, = owners
    gap = gaps[i]
    if not gap.get("aligned"):
        return [dict(loss, gap=i, status="unaligned")]
    left, right = spans[i]
    pieces = []
    cursor = gap["start"]
    # left still supplied a packet and right is the first packet after
    # the jump. Neither cycle contains any missing input frames.
    for index in range(left+1, right):
        cycle = cycles[index]
        end = cursor + cycle["duration"]
        a, b = max(start, cursor), min(start+size, end)
        if a < b:
            pieces.append(dict(start=a, frames=b-a, gap=i, cycle=index+base,
                               status="visible" if node in cycle["inputs"] else "absent"))
        cursor = end
    if cursor != gap["start"] + gap["frames"] or sum(r["frames"] for r in pieces) != size:
        raise ValueError("gap and driver cycle coverage differ")
    return pieces


def summarize(text, records, worker, lower, upper, expected_frames, driver, *, pause=None, signals=None):
    # profiles trims each track at its own first and last observation.
    # Rebase both on the same sequence of observed driver cycles.
    clocks = profiles(records)
    if any(c["driver"] != driver for rows in clocks.values() for c in rows):
        raise ValueError("expected one shared audio driver")
    shared = sorted({c["stamp"] for rows in clocks.values() for c in rows})
    tracks, intervals = {}, {}
    for name, node, delta in zip(TRACKS, NODES, worker["xruns"], strict=True):
        cycles = clocks[node]
        base = shared.index(cycles[0]["stamp"])
        if cycles[0]["stamp"] > upper or cycles[-1]["stamp"] < lower:
            raise ValueError("no capture observations in worker interval")
        if sum(lower <= c["stamp"] <= upper for c in cycles) != worker["cycles"]:
            raise ValueError("worker and profiler coverage disagree")
        pairs, _ = gap_history(text, name)
        gaps, _ = pressure_edges(text, name, dict(jumps=len(pairs)), cycles, set(), retain_native=True)
        total = cycles[-1]["inputs"][node] - cycles[0]["inputs"][node]
        timeline = counter_timeline(cycles, node, pairs, gaps, total)
        intervals[name] = timeline["spans"]
        changes = timeline["changes"]
        bounds = xrun_intervals(cycles, changes, lower, upper, delta, total)
        samples, stats = follower_report(cycles, node, changes)
        samples = {s["cycle"]: s for s in samples}
        rises = []
        for change in changes:
            i = change["end"]
            event = dict(first=base+change["start"], last=base+i, delta=change["delta"])
            # Unpaired changes cross a lost observation. Their count is
            # known, but a wake or specific cycle cannot be assigned.
            if change["gaps"] is not None:
                sample = samples[i]
                event.update(gaps=change["gaps"], signal=sample["signal_state"],
                             wake_ns=sample["wake_ns"], state=sample["state"], finished=sample["finished"])
            rises.append(event)
        # A gap without a matched endpoint can still own a transition.
        observations = return_cycles(cycles, node, pairs, timeline["spans"])
        for gap, span, observation in zip(gaps, timeline["spans"], observations, strict=True):
            if span:
                gap["before"], gap["returning"] = (base+i for i in span)
                if gap["aligned"]:
                    gap["return_window"] = return_window(cycles, observation, lower, upper)
        tracks[name] = dict(gaps=gaps, xruns=total, worker_xruns=bounds["worker"]["xruns"],
                            xrun_intervals=bounds, rises=rises, flat_wake=stats["flat"], losses=[])
        if signals is not None and signals[name] is not None:
            from node_wakeups import match_signals
            tracks[name]["target_signals"] = match_signals(
                cycles, node, base, signals[name], rises, with_states=True, pairs=pairs)
    match_mixer(text, tracks, expected_frames, clocks, intervals, shared)
    if pause is not None:
        window = pause_window(shared, pause, lower, upper)
        for name in TRACKS:
            window[name] = pause_counts(tracks[name], window)
        tracks["pause"] = window
    return tracks


def packet_only(text, expected_frames):
    """Retain recorder observations without inferring a single profiler cycle."""
    tracks = {}
    for name in TRACKS:
        pairs, _ = gap_history(text, name)
        gaps, _ = pressure_edges(text, name, dict(jumps=len(pairs)), [], set(), retain_native=True)
        tracks[name] = dict(gaps=gaps, losses=[])
    match_mixer(text, tracks, expected_frames, {}, {}, [])
    return tracks


def empty_coverage(gaps, losses):
    """Intersect unique mixer losses with positioned EMPTY chunks, even without a driver clock."""
    summary = dict(covered=0, outside=0, unknown=0)
    for gap in gaps:
        if gap["empty"] == "positioned":
            gap["empty_mix_frames"] = 0
    for loss in losses:
        gap = gaps[loss["gap"]] if "gap" in loss else None
        frames = loss["frames"]
        if gap is None or gap["empty"] not in ("positioned", "none"):
            summary["unknown"] += frames
            continue
        if gap["empty"] == "none":
            summary["outside"] += frames
            continue
        span = gap["empty_span"]
        start = loss["start"] - gap["start"]
        end = start + frames
        if not 0 <= start < end <= gap["frames"]:
            raise ValueError("mixer loss outside input gap")
        left = max(start, span["offset"])
        right = min(end, span["offset"] + span["frames"])
        covered = max(0, right - left)
        loss["empty_frames"] = covered
        gap["empty_mix_frames"] += covered
        if gap["empty_mix_frames"] > span["overlap"]:
            raise ValueError("mixer coverage exceeds declared EMPTY overlap")
        summary["covered"] += covered
        summary["outside"] += frames - covered
    return summary


def clock_overlap(pairs, gaps, losses, origin):
    """Compare only unique mixer losses with the uncorrected graph interval."""
    windows = []
    for pair, gap in zip(pairs, gaps, strict=True):
        before, after = map(int, pair)
        left = before + gap["prior_frames"] - origin
        right = after - origin
        gap["driver_minus_raw_start"] = left - gap["start"]
        gap["driver_minus_raw_end"] = right - gap["start"] - gap["frames"]
        windows.append((left, right))
    totals = dict(inside=0, outside=0, unknown=0)
    for loss in losses:
        frames = loss["frames"]
        key = loss.get("gap")
        if key is None or windows[key][1] < windows[key][0]:
            totals["unknown"] += frames
            continue
        left, right = windows[key]
        start = loss["start"]
        inside = max(0, min(right, start+frames) - max(left, start))
        totals["inside"] += inside
        totals["outside"] += frames-inside
    return totals


def clock_partition(mix, tracks):
    """Count each lost mix frame once, even if the two graph windows only partly overlap."""
    from collections import Counter

    result = {key: Counter() for key in ("system_only", "microphone_only", "shared")}
    for part in mix["ranges"]:
        names = [n for n in TRACKS if n in part]
        counts = result["shared" if len(names) == 2 else names[0]+"_only"]
        owners = [part[n]["gaps"] for n in names]
        size = part["frames"]
        if any(len(ids) > 1 for ids in owners):
            counts["ambiguous"] += size
            continue
        if not all(owners):
            counts["unmatched"] += size
            continue
        windows = {}
        for name, (index,) in zip(names, owners, strict=True):
            gap = tracks[name]["gaps"][index]
            if "driver_minus_raw_start" not in gap:
                break
            left = gap["start"] + gap["driver_minus_raw_start"]
            right = gap["start"] + gap["frames"] + gap["driver_minus_raw_end"]
            if right < left:
                break
            windows[name] = (left, right)
        if len(windows) != len(names):
            counts["unknown"] += size
            continue
        start = part["start"]
        stop = start + size
        cuts = sorted({start, stop} | {t for pair in windows.values() for t in pair if start < t < stop})
        for a, b in zip(cuts, cuts[1:]):
            active = [n for n, (left, right) in windows.items() if left <= a < right]
            key = "both" if len(active) == 2 else active[0] if active else "neither"
            counts[key] += b-a
    if any(sum(row.values()) != mix[key] for key, row in result.items()):
        raise ValueError("incomplete joint driver window accounting")
    return {key: dict(row) for key, row in result.items()}


def buffered_holes(text, mix, total):
    """Intersect actual paired read states with shared mix losses, independent of packet clocks."""
    import re
    from audio_gaps import shared_gap, shared_loss_totals

    lines = [s for s in text.splitlines() if s.startswith("Simultaneous buffer hole")]
    if not lines:
        return None
    count = mix["shared"]
    peak = shared_gap(text, count, total)
    missing = {name: count + mix[name+"_only"] for name in TRACKS}
    totals = shared_loss_totals(text, count, peak, missing=missing)
    if totals is None:
        raise ValueError("missing joint read counts")
    if lines == ["Simultaneous buffer hole trace: unavailable"]:
        return None
    if len(lines) > 65 or lines[0] != f"Simultaneous buffer hole trace: {len(lines)-1} intervals":
        raise ValueError("invalid simultaneous hole count")
    shared = [(r["start"], r["start"]+r["frames"]) for r in mix["ranges"] if all(n in r for n in TRACKS)]
    previous = -1
    spans = []
    for i, line in enumerate(lines[1:]):
        row = re.fullmatch(rf"Simultaneous buffer hole: {i} starts ([0-9]{{1,20}}) for ([0-9]{{1,20}}) mix frames", line)
        if not row:
            raise ValueError("invalid simultaneous hole range")
        start, size = map(int, row.groups())
        end = start+size
        if (not size or start <= previous or end > total
                or sum(max(0, min(b, end)-max(a, start)) for a, b in shared) != size):
            raise ValueError("invalid simultaneous hole overlap")
        spans.append(dict(start=start, frames=size))
        previous = end
    if sum(s["frames"] for s in spans) != totals["holes"]["holes"]:
        raise ValueError("simultaneous hole trace disagrees with read totals")
    return spans


def other_reads(text, mix, total, holes):
    """Check all eight other state pairs against the read matrix and exact mixer positions."""
    import re
    from audio_gaps import shared_gap, shared_loss_totals

    header = "Shared reads outside joint holes: "
    lines = [s for s in text.splitlines() if s.startswith((header, "Shared read state:"))]
    if not lines or lines == [header+"unavailable"]:
        return None
    if holes is None or len(lines) > 65 or lines[0] != f"{header}{len(lines)-1} intervals":
        raise ValueError("invalid shared read header")
    peak = shared_gap(text, mix["shared"], total)
    totals = shared_loss_totals(text, mix["shared"], peak)
    if not totals or "breakdown" not in peak:
        raise ValueError("missing shared read matrix")
    labels = ("expired", "holes", "underrun")
    measured = {name: dict.fromkeys(labels, 0) for name in labels}
    longest = {name: dict.fromkeys(labels, 0) for name in TRACKS}
    spans = []
    previous = -1
    for index, line in enumerate(lines[1:]):
        row = re.fullmatch(rf"Shared read state: {index} starts ([0-9]{{1,20}}) for ([0-9]{{1,20}}) mix frames, "
                           r"system (expired|hole|underrun), microphone (expired|hole|underrun)", line)
        if not row:
            raise ValueError("invalid shared read row")
        start, size = int(row[1]), int(row[2])
        system, mic = row[3], row[4]
        if (not size or start < previous or start+size > total or system == mic == "hole"
                or start == previous and (system, mic) == (spans[-1]["system"], spans[-1]["microphone"])):
            raise ValueError("invalid shared read boundaries")
        spans.append(dict(start=start, frames=size, system=system, microphone=mic))
        previous = start+size

    shared = [(r["start"], r["start"]+r["frames"]) for r in mix["ranges"] if all(n in r for n in TRACKS)]
    previous = -1
    for r in sorted(holes+spans, key=lambda s: s["start"]):
        start, size = r["start"], r["frames"]
        end = start+size
        if start < previous or sum(max(0, min(b, end)-max(a, start)) for a, b in shared) != size:
            raise ValueError("shared read outside mixer coverage or overlapping holes")
        previous = end
        left, right = (r.get(name, "hole") for name in TRACKS)
        left = "holes" if left == "hole" else left
        right = "holes" if right == "hole" else right
        measured[left][right] += size
        inside = max(0, min(end, peak["start"]+peak["frames"])-max(start, peak["start"]))
        longest["system"][left] += inside
        longest["microphone"][right] += inside
    if measured != totals or longest != peak["breakdown"]:
        raise ValueError("shared read counts disagree with read matrix or longest gap")
    return spans


def adjacent_returns(text, name, track):
    """Compare a single push recorded on both sides of successive jumps."""
    import re
    from pipewire_retry_recording import gap_decisions

    if len(track["gaps"]) < 2 or f"{name} gap late:" not in text:
        return
    ids = {}
    for k, n in re.findall(rf"^{name} gap native: (\d+) packet (\d+) driver ", text, re.M):
        i = int(k)
        if i in ids:
            raise ValueError("duplicate gap packet identity")
        ids[i] = int(n)
    for i, left in enumerate(track["gaps"][:-1]):
        packet = ids.get(i)
        if packet is None or ids.get(i+1) != packet+1:
            continue
        before = gap_decisions(text, name, i, packet)
        after = gap_decisions(text, name, i+1, packet+1, prior_bins=True)
        if not before or not after:
            continue
        if before[1:] != (after[0], after[2]):
            raise ValueError("adjacent gaps disagree on the same packet")
        left["adjacent_return"] = dict(packet=packet, accepted=before[1] == "accepted",
                                       late_bins=before[2])


def late_prefixes(text, name, track, total):
    """Confirm new late positions and count available suffix positions separately."""
    import re
    from pipewire_retry_recording import gap_decisions

    headers = {f"{name} gap late {kind}:": kind for kind in ("prefix", "whole")}
    last = -1
    for line in text.splitlines():
        header = line.partition(":")[0]+":"
        if header not in headers:
            continue
        kind = headers[header]
        match = re.fullmatch(
            rf"{header} (\d{{1,2}}) packet (\d{{1,20}}) corrected (-?\d{{1,20}}) to (-?\d{{1,20}}), "
            r"mix cursor (\d{1,20}), late (\d{1,5}), ahead (\d{1,5}) frames", line)
        if not match:
            raise ValueError("invalid late packet prefix")
        i, packet, start, end, cursor, late, ahead = map(int, match.groups())
        seen = min(end, cursor)
        if (not last < i < len(track["gaps"]) or not 0 <= start < seen
                or max(cursor, end) >= 2**64 or cursor % 480 or cursor-start > 9600
                or (kind == "whole") != (end <= cursor) or seen-start != late or end-seen != ahead):
            raise ValueError("inconsistent late packet boundaries")
        last = i
        ids = re.findall(rf"^{name} gap native: {i} packet (\d+) driver ", text, re.M)
        decisions = gap_decisions(text, name, i, packet)
        # A wholly late packet may end well before the most recent read.
        bins = [max(0, min(seen, cursor-lo)-max(start, cursor-hi))
                for lo, hi in ((0, 480), (480, 2400), (2400, 9600))]
        if ids != [str(packet)] or not decisions or decisions[1:] != ("accepted", bins):
            raise ValueError("late prefix disagrees with packet clocks")

        def missing(a, b):
            return sum(max(0, min(b, r["start"]+r["frames"])-max(a, r["start"])) for r in track["losses"])

        # A closing partial block may already have been read beyond the
        # recorded interval. Only inspect positions in the requested mix.
        measured = max(0, min(total, seen)-start)
        if missing(start, min(total, seen)) != measured:
            raise ValueError("late prefix outside mixer losses")
        tail = max(0, min(total, end)-cursor)
        gap = track["gaps"][i]
        gap[f"late_{kind}"] = dict(packet=packet, start=start, cursor=cursor, end=end,
                                   corrected_minus_raw=start-gap["start"]-gap["frames"],
                                   late_in_mix=measured, ahead_in_mix=tail,
                                   available=tail-missing(cursor, min(total, end)))


def prefix_timing(text, name, track):
    """The observed fetch is the last block consumed before the return."""
    import re

    headers = {f"{name} {kind} timing:": kind for kind in ("prefix", "whole")}
    previous = -1
    for line in text.splitlines():
        header = line.partition(":")[0]+":"
        if header not in headers:
            continue
        kind = headers[header]
        row = re.fullmatch(
            rf"{header} (\d{{1,2}}) block (\d{{1,20}}) due (-?\d{{1,30}}), dequeue (-?\d{{1,30}}), "
            r"dispatch (-?\d{1,30}), delivery (\d{1,30}) ns from read start", line)
        if not row:
            raise ValueError("invalid prefix timing")
        i, block, due, dequeue, dispatch, delivery = map(int, row.groups())
        if not previous < i < len(track["gaps"]):
            raise ValueError("invalid prefix timing index")
        previous = i
        split = track["gaps"][i].get(f"late_{kind}")
        if (not split or block + 480 != split["cursor"] or due > 0
                or kind == "whole" and block >= split["end"]):
            raise ValueError("wrong prefix read")
        handoff = re.findall(rf"^{name} gap handoff: {i} prior producer \d+ ns consumer \d+ ns, "
                             r"next held (\d+) ns producer (\d+) ns consumer (\d+) ns$", text, re.M)
        if len(handoff) != 1:
            raise ValueError("missing prefix handoff")
        hold, producer, consumer = map(int, handoff[0])
        if dispatch-dequeue != hold+producer or delivery-dispatch != consumer:
            raise ValueError("inconsistent prefix handoff")
        split["timing"] = dict(block=block, due_ns=due, dequeue_ns=dequeue,
                               dispatch_ns=dispatch, delivery_ns=delivery)


def recovery_windows(text, mix, total):
    """Verify stable returns on the mixer clock, including when the profiler repeats a tick."""
    from probe_continuity import interruptions

    merged = []
    inputs = {name: [] for name in TRACKS}
    for part in mix["ranges"]:
        start, end = part["start"], part["start"]+part["frames"]
        if merged and merged[-1][1] == start:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
        for name in TRACKS:
            if name in part:
                inputs[name].append((start, end))
    result = interruptions(text, total, sum(b-a for a, b in merged), merged, inputs=inputs)
    if result and "wait_sources" in result:
        wait = result["longest_wait"]
        counts = dict(system=0, microphone=0, both=0)
        for part in mix["ranges"]:
            a = max(wait["start"], part["start"])
            b = min(wait["end"], part["start"]+part["frames"])
            names = [name for name in TRACKS if name in part]
            counts["both" if len(names) == 2 else names[0]] += max(0, b-a)
        if counts != result["wait_sources"]:
            raise ValueError("recovery counts disagree with mixer ranges")
    return result


def mix_returns(track, total, recovery, name):
    """Locate the last missing frame of each run, independently of the other input."""
    losses = track["losses"]
    selected = (recovery or {}).get("input_returns", {}).get(name)
    runs = []
    first = None
    for i, loss in enumerate(losses):
        if first is None:
            first = loss["start"]
        end = loss["start"] + loss["frames"]
        following = losses[i+1]["start"] if i+1 < len(losses) else total
        if not 0 <= first <= loss["start"] < end <= following <= total:
            raise ValueError("invalid per-input loss order")
        if following == end and i+1 < len(losses):
            continue
        row = dict(start=first, end=end, continuous=following-end, selected=end == selected,
                   last_status=loss["status"])
        # Only the final missing position identifies the relevant timestamp gap.
        # An accepted delivery can still be late or mapped onto a different position.
        if "gap" in loss:
            gap = track["gaps"][loss["gap"]]
            offset = end-gap["start"]-gap["frames"]
            if not -gap["frames"] < offset <= 0:
                raise ValueError("final missing position outside its timestamp gap")
            row.update(gap=loss["gap"], mix_minus_raw=offset)
        runs.append(row)
        first = None
    if selected is not None:
        required = recovery["longest_wait"]["end"]+480
        if not any(r["selected"] and r["end"]+r["continuous"] >= required for r in runs):
            raise ValueError("input lacks continuous coverage through the joint return")
    return runs


def match_mixer(text, tracks, expected_frames, clocks, intervals, shared):
    from lite_mixer_onsets import mix_origin

    # Older recorder logs have no common clock. Preserve their packet-only analysis.
    origin = mix_origin(text, TRACKS, private=False) if "Mix anchor " in text else None
    total, mix = mixer_report(text, tracks)
    if total != expected_frames or not mix or mix["ranges"] is None:
        raise ValueError("need complete per-input mixer positions")
    returns = recovery_windows(text, mix, total)
    if returns:
        tracks["interruptions"] = returns
    for name, node in zip(TRACKS, NODES, strict=True):
        cycles = clocks.get(node, ())
        base = shared.index(cycles[0]["stamp"]) if cycles else None
        data = tracks[name]
        for gap in data["gaps"]:
            # pressure_edges was given no shared-frame set. Count only
            # unique intersections from the bounded mixer ranges below.
            del gap["shared"]
            gap["shared_frames"] = 0
        spans = intervals.get(name, ())
        for part in mix["ranges"]:
            if name in part:
                owners = part[name]["gaps"]
                if len(owners) == 1 and all(track in part for track in TRACKS):
                    data["gaps"][owners[0]]["shared_frames"] += part["frames"]
                data["losses"].extend(split_loss(part, name, data["gaps"], spans, cycles, node, base))
        if sum(r["frames"] for r in data["losses"]) != mix[name+"_only"] + mix["shared"]:
            raise ValueError("incomplete mixer attribution")
        data["mix_returns"] = mix_returns(data, total, returns, name)
        adjacent_returns(text, name, data)
        late_prefixes(text, name, data, total)
        prefix_timing(text, name, data)
        data["empty_mix"] = empty_coverage(data["gaps"], data["losses"])
        if origin is not None:
            pairs, _ = gap_history(text, name)
            data["clock_overlap"] = clock_overlap(pairs, data["gaps"], data["losses"], origin)
    if "Simultaneous buffer hole" in text:
        tracks["buffered_holes"] = buffered_holes(text, mix, total)
    if "Shared reads outside joint holes:" in text or "Shared read state:" in text:
        tracks["other_reads"] = other_reads(text, mix, total, tracks.get("buffered_holes"))
    tracks["shared_empty"] = coverage(tracks, mix)
    tracks["clock_partition"] = clock_partition(mix, tracks)
    attach(text, tracks, clocks, intervals, shared)
    if clocks:
        counts = {key: dict(two_rises=0, other=0, unknown=0)
                  for key in ("system_only", "microphone_only", "shared")}
        for part in mix["ranges"]:
            names = [name for name in TRACKS if name in part]
            key = "shared" if len(names) == 2 else names[0]+"_only"
            counts[key][return_pattern(part, tracks)] += part["frames"]
        if any(sum(row.values()) != mix[key] for key, row in counts.items()):
            raise ValueError("incomplete mixer return coverage")
        tracks["return_loss"] = counts


def pause_window(stamps, pause, lower, upper):
    """Bound observed cycle starts using only the verified child stop duration."""
    from bisect import bisect_left

    begin, finish, evidence = pause
    duration = evidence["observed_ns"]
    # The child was observed stopped for 'duration' somewhere inside the
    # enclosing call. Intersect all possible placements of that interval.
    left, right = finish - duration, begin + duration
    if not (stamps[0] <= begin and finish <= stamps[-1] and lower <= begin <= left < right <= finish <= upper):
        raise ValueError("ambiguous pause or incomplete observation interval")
    possible, first, limit, end = [bisect_left(stamps, t) for t in (begin, left, right, finish)]
    if first >= limit:
        raise ValueError("no driver timestamp inside confirmed pause")
    return dict(evidence, enclosing_ns=finish-begin, possible=[possible, end], confirmed=[first, limit])


def pause_counts(data, window):
    """Classify driver timestamps, without assuming a whole cycle was stopped."""
    possible, end = window["possible"]
    first, limit = window["confirmed"]

    def category(index):
        if index is None:
            return "unassigned"
        if first <= index < limit:
            return "confirmed"
        return "boundary" if possible <= index < end else "outside"

    def partition(rows, size, locate):
        counts = dict(confirmed=0, boundary=0, outside=0, unassigned=0)
        for row in rows:
            counts[category(locate(row))] += row[size]
        return counts

    return dict(missing=partition(data["losses"], "frames", lambda row: row.get("cycle")),
                xruns=partition(data["rises"], "delta", lambda row: row["last"] if "gaps" in row else None))
