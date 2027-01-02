"""Packet timing for the Full HD capture graph, independent of the video encoder."""
import re

from empty_mix import verify_shared
from full_hd_pairs import gap_widths, raw_gap_waits, ready_pairs
from native_dispatch import collect
from native_polls import partition
from native_signals import adjacent, compare
from recording_xruns import NODES, observe_wake


def timing(row):
    """Do not subtract cumulative runnable time from the thread clock bounds."""
    clock, poll, scheduler = row["clock"], row["poll"], row["scheduler"]
    result = dict(cpu_ns=None, off_cpu_ns=None, waited_period=None,
                  poll_ns=partition(poll), earlier=row["earlier"], phase_cpu_ns=None)
    if "handoff_ns" in row:
        result["handoff_ns"] = row["handoff_ns"]
    if clock is not None:
        result["cpu_ns"] = clock["cpu_ns"]
        result["off_cpu_ns"] = [max(0, clock[key] - clock["cpu_ns"]) for key in ("lower_ns", "upper_ns")]
    if scheduler is not None:
        result["waited_period"] = scheduler["wait_ns"] * 48000 >= row["prior_frames"] * 10**9
    if poll is not None:
        result.update(intervening=poll["intervening_polls"], counts=poll["counts"],
                      callback_cycle_ns=poll.get("callback_cycle_ns"))
        if "spa_phases" in poll:
            result["phase_cpu_ns"] = {k: v["cpu_ns"] for k, v in poll["spa_phases"].items()}
    return result


def wait_cycle(dispatch):
    """Place the unrounded return tick using the recorded first callback and SPA phases."""
    from full_hd_schedule import ROUNDING_NS

    clock = dispatch.get("callback_cycle_ns")
    parts = dispatch.get("poll_ns") or {}
    if clock is None or "after" not in parts:
        return None
    delay = parts.get("callback_to_dequeue")
    if delay is None:
        delay = parts["first_to_input"] + parts["input_to_dequeue"]
    lo, hi = [v-parts["after"] for v in clock]
    start = [lo-parts["wait"], hi-parts["wait"]]
    if hi < -ROUNDING_NS:
        position = "after"
    elif start[0] > ROUNDING_NS:
        position = "before"
    elif start[1] < -ROUNDING_NS and lo > ROUNDING_NS:
        position = "inside"
    else:
        position = "uncertain"
    return dict(exit_ns=[lo, hi], position=position, to_dequeue_ns=parts["after"]+delay)


def attach_wait_cycles(text, name, gaps):
    """Accept old recordings. A new line must match the indexed raw poll exactly."""
    prefix = f"{name} gap event wait:"
    previous = -1
    for line in text.splitlines():
        if not line.startswith(prefix):
            continue
        match = re.fullmatch(prefix + r" ([0-9]{1,2}) exit (-?[0-9]{1,20}) to (-?[0-9]{1,20}) ns from cycle, "
                             r"cycle (before|inside|after|uncertain) wait, ([0-9]{1,20}) ns to dequeue", line)
        if not match or not previous < int(match[1]) < len(gaps):
            raise ValueError("invalid wait cycle sequence")
        previous = int(match[1])
        dispatch = gaps[previous]["dispatch"]
        observed = dict(exit_ns=[int(match[2]), int(match[3])], position=match[4], to_dequeue_ns=int(match[5]))
        if observed != wait_cycle(dispatch):
            raise ValueError("wait cycle disagrees with poll phases")
        dispatch["wait_cycle"] = observed


def attach_callback_waits(text, name, gaps):
    """Older captures can have only the combined callback poll duration."""
    prefix = f"{name} gap callback waits:"
    previous = -1
    for line in text.splitlines():
        if not line.startswith(prefix):
            continue
        row = re.fullmatch(prefix + r" ([0-9]{1,2})((?: [0-9]{1,10}){2,8}) ns", line)
        if not row or not previous < int(row[1]) < len(gaps):
            raise ValueError("invalid callback wait sequence")
        previous = int(row[1])
        waits = list(map(int, row[2].split()))
        cb = (gaps[previous]["dispatch"].get("earlier") or {}).get("callback") or {}
        if (len(waits) != cb.get("count") or len(waits) != len(cb.get("routes", []))
                or sum(waits) >= 2**32-1 or sum(waits) != cb.get("wait_ns")):
            raise ValueError("callback waits disagree with route counts or SPA total")
        cb["waits_ns"] = waits


def attach_ready(text, name, gaps):
    """Positive native results are a subset of other returns, excluding EINTR."""
    prefix = f"{name} gap ready: "
    previous = -1
    for line in text.splitlines():
        if not line.startswith(f"{name} gap ready:"):
            continue
        row = re.fullmatch(prefix + r"([0-9]{1,2}) ([0-9]{1,20}) polls without audio callback, "
                           r"max result ([0-9]{1,10}), elapsed ([0-9]{1,20}) ns, CPU ([0-9]{1,20}) ns, "
                           r"wait (unavailable|[0-9]{1,10} ns)", line)
        if not row:
            raise ValueError("invalid callback-free ready poll report")
        i, count, result, wall, cpu = map(int, row.groups()[:5])
        if not previous < i < len(gaps):
            raise ValueError("unexpected ready poll index")
        previous = i
        wait = None if row[6] == "unavailable" else int(row[6][:-3])
        other = (gaps[i]["dispatch"]["earlier"] or {}).get("other")
        if (not other or other["interrupted"] is None or not 0 < result < 2**31
                or not count or count + other["interrupted"] != other["count"]):
            raise ValueError("inconsistent ready poll count")
        remaining = other["wall_ns"] - wall
        if (cpu > wall or not 0 <= other["cpu_ns"] - cpu <= remaining
                or not other["interrupted"] and remaining
                or wait is not None and (wait > wall or wait >= 2**32 - 1)
                or "wait_ns" in other and (wait is None or not 0 <= other["wait_ns"] - wait <= remaining)):
            raise ValueError("inconsistent ready poll timing")
        other["ready"] = dict(count=count, max_result=result, wall_ns=wall, cpu_ns=cpu, wait_ns=wait)

    # Older traces carry totals only. Do not infer an order from the text
    # position of the two independently emitted summaries.
    prefix = f"{name} gap ready order:"
    previous = -1
    for line in text.splitlines():
        if not line.startswith(prefix):
            continue
        match = re.fullmatch(prefix + r" ([0-9]{1,2}) (before|after) callback", line)
        if not match or not previous < int(match[1]) < len(gaps):
            raise ValueError("invalid ready order")
        previous = int(match[1])
        dispatch = gaps[previous]["dispatch"]
        earlier = dispatch.get("earlier") or {}
        ready = earlier.get("other", {}).get("ready", {})
        if (dispatch.get("intervening") != 2 or earlier.get("callback", {}).get("count") != 1
                or ready.get("count") != 1 or earlier["other"]["count"] != 1):
            raise ValueError("inconsistent ready order")
        ready["before_callback"] = match[2] == "before"


def delivery_order(cycles, end, pair, dispatch):
    """Locate worker handoff relative to the next driver and input notifications."""
    from pipewire_cycles import cycle_reference_ns, ticks
    prior, current = cycles[end-1], cycles[end]
    if (end == 0 or current["duration"] != prior["duration"]
            or ticks(current["stamp"]) - ticks(prior["stamp"]) != prior["duration"]):
        return None
    reference = cycle_reference_ns(ticks(current["stamp"]))
    deadline = current["stamp"] - reference
    result = dict(scheduled_ns=deadline)
    previous, returning = pair["preceding"], pair["returning"]
    for name, row in (("prior", previous), ("return", returning)):
        if row is not None:
            result[name + "_input_ns"] = row["signal_ns"]
    a, b = prior.get("driver_signal"), current.get("driver_signal")
    if a is not None and b is not None and a < b:
        result.update(prior_driver_ns=a-reference, return_driver_ns=b-reference)
    bounds, parts = dispatch.get("callback_cycle_ns"), dispatch.get("poll_ns")
    if bounds is None or parts is None or "after" not in parts:
        return result
    delay = parts.get("callback_to_dequeue")
    if delay is None:
        delay = parts["first_to_input"] + parts["input_to_dequeue"]
    result["exit_ns"] = [t - parts["after"] for t in bounds]
    result["dequeue_ns"] = [t + delay for t in bounds]
    other = (dispatch.get("earlier") or {}).get("other")
    if (dispatch.get("intervening") == 1 and other and "after_ns" in other
            and other.get("ready", {}).get("count") == 1):
        # The time outside polls can fall before or after the sole earlier
        # poll. Bound its wait exit without guessing how that time was split.
        if other["wall_ns"] != parts["intervening"] or other["ready"]["wall_ns"] != other["wall_ns"]:
            raise ValueError("inconsistent single ready poll duration")
        tail = parts["before"] + parts["wait"] + other["after_ns"]
        low, high = result["exit_ns"]
        result["ready_exit_ns"] = [low - tail - parts["between_polls"], high - tail]
    for name, signal in (("prior", previous), ("return", returning)):
        if signal is None:
            continue
        label = "preceding" if name == "prior" else "returning"
        diff = [t - signal["signal_ns"] for t in result["exit_ns"]]
        if diff != dispatch["signals"][label]["exit_minus_signal_ns"]:
            raise ValueError("event wait and input signal clocks disagree")
    return result


def signal_spacing(cycles, samples, spans, index, frames):
    """Compare one skipped packet with fixed same-period flat counter windows."""
    from pipewire_cycles import ticks

    left, right = spans[index]
    if right != left + 2 or any(s is None for s in spans):
        return None

    def measure(end, control):
        # Two notifications need a third clock to close the second interval.
        if end < 1 or end + 1 >= len(cycles):
            return None
        low, high = min(left, end - 1), max(right, end + 1)
        if any(s[0] <= high and low <= s[1] for k, s in enumerate(spans) if k != index):
            return None
        for i in range(low, high):
            if (cycles[i]["duration"] != frames or samples[i+1][1] == "unpaired"
                    or ticks(cycles[i+1]["stamp"]) - ticks(cycles[i]["stamp"]) != frames):
                return None
        if control and any(samples[i][1] != "flat" for i in range(end-1, end+2)):
            return None
        a, b, c = cycles[end-1:end+2]
        first, last = a.get("driver_signal"), b.get("driver_signal")
        if first is None or last is None or not a["stamp"] <= first < b["stamp"] <= last < c["stamp"]:
            return None
        pair, = adjacent(cycles, samples, [(end-1, end)], {0})
        before, after = pair["preceding"], pair["returning"]
        if before is None or after is None:
            return None
        return dict(driver_ns=last-first, input_ns=after["signal_ns"]-before["signal_ns"])

    # Skip the returning and following counter rises in the later control.
    return dict(before=measure(left-1, True), gap=measure(right, False), after=measure(right+3, True))


def attach(text, tracks, clocks, intervals, shared):
    """Compare the last skipped and returning cycle signals with the final poll."""
    edges = {name: tracks[name]["gaps"] for name in ("system", "microphone")}
    observations = collect(text, edges, include_earlier=True)
    for name, node in zip(edges, NODES, strict=True):
        gaps, rows = edges[name], observations[name]
        for gap, row in zip(gaps, rows, strict=True):
            gap["dispatch"] = timing(row)
        attach_wait_cycles(text, name, gaps)
        attach_ready(text, name, gaps)
        attach_callback_waits(text, name, gaps)
        aligned = {i for i, gap in enumerate(gaps) if gap.get("aligned")}
        trace = " contiguous timing:" in text or " contiguous waits:" in text
        if not aligned and not trace:
            continue
        if not clocks:
            from steady_wait import compare_waits
            tracks[name]["contiguous_timing"] = compare_waits(text, name, [], [], [])
            continue
        cycles = clocks[node]
        base = shared.index(cycles[0]["stamp"])
        latest = 0
        samples = []
        for i, cycle in enumerate(cycles):
            sample, group, latest = observe_wake(cycle, cycles[i-1] if i else None, node, latest)
            samples.append((sample, group))
        if trace:
            from steady_wait import compare_waits
            tracks[name]["contiguous_timing"] = compare_waits(text, name, cycles, samples, intervals[name])
        for pair in adjacent(cycles, samples, intervals[name], aligned):
            index, end = pair["gap"], pair["returned"]
            gap = gaps[index]
            if gap["returning"] != base + end:
                raise ValueError("inconsistent packet return cycle")
            # compare() requires a constant period between the chosen cycle
            # and the return reference. A new period can begin at the return.
            signals = {}
            for label, i in (("preceding", end-1), ("returning", end)):
                signal = compare(pair[label], i, end, cycles[i]["duration"], rows[index]["poll"])
                if signal is not None:
                    signal["cycle"] += base
                    signal["observed"] += base
                signals[label] = signal
            gap["dispatch"]["signals"] = signals
            gap["dispatch"]["order"] = delivery_order(cycles, end, pair, gap["dispatch"])
            if gap["frames"] == gap["prior_frames"]:
                gap["dispatch"]["spacing"] = signal_spacing(cycles, samples, intervals[name], index,
                                                            gap["prior_frames"])


def shared_packet_lines(tracks):
    """Independently reconstruct full-packet pairs using only unique shared mix coverage."""
    def by_position(name):
        result = {}
        for gap in tracks[name]["gaps"]:
            frames = gap["frames"]
            if frames > 0 and frames == gap["prior_frames"] == gap["shared_frames"]:
                key = gap["start"], frames
                if key in result:
                    raise ValueError("duplicate fully covered packet")
                result[key] = gap["dispatch"]["waited_period"]
        return result

    left, right = by_position("system"), by_position("microphone")
    totals = [0]*4
    for key in left.keys() & right.keys():
        waits = left[key], right[key]
        group = 3 if None in waits else waits.count(False)
        totals[group] += key[1]
    if not sum(totals):
        return []
    both, one, neither, unknown = totals
    return [f"Both inputs lost one full packet at the same mix position for {sum(totals)} shared frames in total. "
            f"Capture runnable wait reached one packet period on both traces for {both} frames, "
            f"on one for {one}, on neither for {neither}. Incomplete timing for {unknown} frames."]


def long_poll_quick_return(gap):
    """Measure the wait and the entire tail through dequeue independently."""
    parts = gap["dispatch"]["poll_ns"] or {}
    if "wait" not in parts:
        return None
    if "callback_to_dequeue" in parts:
        tail = [parts["callback_to_dequeue"]]
    else:
        tail = [parts["first_to_input"], parts["input_to_dequeue"]]
    if any(type(t) is not int or t < 0 for t in [parts["wait"], parts["after"], *tail]):
        raise ValueError("invalid final poll duration")
    period = gap["prior_frames"]*10**9
    return parts["wait"]*48000 >= 2*period and (parts["after"]+sum(tail))*48000 < period


def shared_clocks(text, tracks, *, double=False):
    """Compare the recorder's 48 kHz boundaries without using profiler indices."""
    from full_hd_empty_returns import trailing, waited_period
    from recording_xruns import gap_history

    def windows(name):
        result = {}
        pairs, _ = gap_history(text, name)
        for (a, b), gap in zip(pairs, tracks[name]["gaps"], strict=True):
            size = gap["frames"]
            if double:
                if not trailing(gap) or waited_period(gap) is not False:
                    continue
            elif size <= 0 or not size == gap["prior_frames"] == gap["shared_frames"]:
                continue
            key = gap["start"], size
            if key in result:
                raise ValueError("duplicate shared packet clock")
            span = int(b)-int(a)
            clock = (int(a), int(b)) if span == gap["driver_step"] == size+gap["prior_frames"] else None
            result[key] = clock, gap
        return result

    left, right = windows("system"), windows("microphone")
    return [(key, left[key], right[key]) for key in sorted(left.keys() & right.keys())]


def verify_shared_callbacks(text, tracks):
    """Rebuild the shared callback summary using only recorder clocks and raw poll counts."""
    from full_hd_empty_returns import waited_period

    def classify(dispatch):
        total = dispatch.get("intervening")
        counts = dispatch.get("counts")
        if total is None and counts is None:
            return None
        if type(total) is not int or total < 0:
            raise ValueError("invalid intervening poll total")
        if counts is None:
            return None if total else 0
        audio = counts["with_callback"]
        if type(audio) is not int or not 0 <= audio <= total:
            raise ValueError("invalid audio callback total")
        return 2 if audio else int(total > 0)

    totals = [0, 0, 0, 0]
    for (_, width), (a, system), (b, mic) in shared_clocks(text, tracks):
        if a is None or a != b or any(waited_period(g) is not False for g in (system, mic)):
            continue
        pair = [classify(g["dispatch"]) for g in (system, mic)]
        totals[3 if None in pair else max(pair)] += width
    none, other, audio, incomplete = totals
    prefix = "Before the final poll for these shared frames,"
    expected = [] if not sum(totals) else [
        f"{prefix} neither trace had an intervening poll for {none} frames. "
        f"Intervening polls had no audio callbacks for {other} frames and at least one audio callback "
        f"for {audio} frames. Incomplete callback counts for {incomplete} frames."]
    if [line for line in text.splitlines() if line.startswith(prefix)] != expected:
        raise ValueError("incorrect shared callback counts")
    return dict(none=none, without_audio=other, with_audio=audio, incomplete=incomplete)


def verify_recovery(text, tracks, frames):
    """Compare each complete shared one-packet gap with both final mixer loss maps."""
    complete = interrupted = truncated = 0
    for (start, width), (a, _), (b, _) in shared_clocks(text, tracks):
        if a is None or a != b:
            continue
        first = start+width
        end = first+3*width
        if not 0 <= start < first <= frames:
            raise ValueError("shared gap outside the mix")
        if end > frames:
            truncated += 1
        elif any(m["start"] < end and first < m["end"]
                 for name in ("system", "microphone") for m in tracks[name]["mix_returns"]):
            interrupted += 1
        else:
            complete += 1
    total = complete+interrupted+truncated
    prefix = "After shared one-packet gaps with matching graph timestamps,"
    expected = ([] if not total else
                [f"{prefix} both inputs covered the next three packet lengths in {complete} of {total} cases. "
                 f"Further loss in {interrupted}. Insufficient recording time in {truncated}."])
    if [line for line in text.splitlines() if line.startswith(prefix)] != expected:
        raise ValueError("incorrect post-gap mixer coverage")
    return dict(complete=complete, interrupted=interrupted, truncated=truncated)


def verify_spacing(text, tracks):
    """Independently group equal steps without copying any absolute driver stamps."""
    from itertools import groupby, pairwise

    def steps():
        for old, new in pairwise(shared_clocks(text, tracks)):
            (base, width), (a, _), (b, _) = old
            (start, size), (c, _), (d, _) = new
            distance = start-base
            if (a is not None and a == b and c is not None and c == d and width == size
                    and distance > size and c[1]-a[1] == distance):
                yield size, distance
            else:
                yield None

    best = None
    for key, intervals in groupby(steps()):
        n = sum(1 for _ in intervals)
        if key is not None and n >= 3 and (best is None or n+1 > best["events"]):
            size, distance = key
            best = dict(events=n+1, width=size, spacing=distance)
    prefix = "Longest regular sequence of shared one-packet losses:"
    lines = []
    if best is not None:
        us = best["spacing"]*1_000_000//48000
        lines.append(f"{prefix} {best['events']} losses of {best['width']} frames, "
                     f"{best['spacing']} frames apart ({us} us) on both mix and graph clocks.")
    if [s for s in text.splitlines() if s.startswith(prefix)] != lines:
        raise ValueError("inconsistent shared loss spacing")
    return best


def verify_packet_clocks(text, tracks, *, double=False):
    """Compare the recorder's 48 kHz boundaries without using profiler indices."""
    from full_hd_empty_returns import waited_period

    totals = dict(matched=0, different=0, unverified=0)
    short = {True: 0, False: 0, None: 0}
    for key, (a, system), (b, mic) in shared_clocks(text, tracks, double=double):
        if a is None or b is None:
            group = "unverified"
        else:
            group = "matched" if a == b else "different"
        totals[group] += key[1]
        if not double and group == "matched" and all(
                g.get("wait_ns") is not None and waited_period(g) is False for g in (system, mic)):
            pair = [long_poll_quick_return(g) for g in (system, mic)]
            short[None if None in pair else all(pair)] += key[1]
    if not double:
        lines = []
        if sum(short.values()):
            lines.append("With matching graph timestamps and both runnable waits below one period, both final "
                         "event waits lasted at least two periods and both dequeues followed in less than one "
                         f"period for {short[True]} of {short[True]+short[False]} measured shared frames. "
                         f"Incomplete poll timing for {short[None]} frames.")
        if [s for s in text.splitlines() if s.startswith("With matching graph timestamps ")] != lines:
            raise ValueError("wrong shared short-wait polls")
    expected = []
    prefix = "Shared two-packet gaps " if double else "Graph timestamps matched "
    if total := sum(totals.values()):
        if double:
            expected.append("Shared two-packet gaps with short runnable waits and EMPTY only on the second "
                            f"packet on both inputs covered {total} frames. Graph timestamps matched for "
                            f"{totals['matched']}, differed for {totals['different']} and could not be verified "
                            f"for {totals['unverified']}.")
        else:
            expected.append(f"Graph timestamps matched for {totals['matched']} shared frames, "
                            f"differed for {totals['different']} and could not be verified for {totals['unverified']}.")
    if [line for line in text.splitlines() if line.startswith(prefix)] != expected:
        raise ValueError("wrong shared packet clocks")
    return totals


def pending_lines(tracks):
    """Recompute wait coverage from raw gap owners of mixed positions."""
    lines = []
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        total = matched = timed = long = 0
        route = tracks[name]
        for read in tracks.get("other_reads") or ():
            if read[name] != "underrun":
                continue
            total += read["frames"]
            a, b = read["start"], read["start"]+read["frames"]
            covered = 0
            for loss in route["losses"]:
                frames = max(0, min(b, loss["start"]+loss["frames"])-max(a, loss["start"]))
                covered += frames
                if not frames or "gap" not in loss:
                    continue
                matched += frames
                gap = route["gaps"][loss["gap"]]
                wait, period = gap["wait_ns"], gap["prior_frames"]
                if wait is not None and period > 0:
                    timed += frames
                    if wait*48000 >= period*10**9:
                        long += frames
            if covered != read["frames"]:
                raise ValueError("pending read outside mixed positions")
        if total:
            lines.append(f"{label} pending during shared loss: {matched} of {total} mix frames also fall inside "
                         f"a unique packet timestamp gap. Capture runnable wait reached one packet period "
                         f"for {long} of {timed} frames with timing.")
    return lines


def verify_recorder(text, tracks):
    """Check recorder-only summaries on both sides of a profile failure."""
    expected, trailing = [], []
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        track = tracks[name]
        # Archived traces can predate the extra line. A live run must
        # account for every other return that was not interrupted.
        for gap in track["gaps"]:
            other = (gap["dispatch"]["earlier"] or {}).get("other")
            if other and other["interrupted"] != other["count"] and "ready" not in other:
                raise ValueError("missing ready poll observation")
        for index, gap in enumerate(track["gaps"]):
            if gap["empty"] != "positioned" or gap["dispatch"]["waited_period"] is not False:
                continue
            span, prior, frames = gap["empty_span"], gap["prior_frames"], gap["frames"]
            mixed = sum(loss["frames"] for loss in track["losses"] if loss.get("gap") == index)
            if mixed == frames == 2 * prior and span["offset"] == span["frames"] == prior:
                trailing.append(f"{label} gap {index} lost {frames} mix frames with runnable wait below one prior packet duration. "
                                f"EMPTY marks only the last {prior} frames.")
        values = track["empty_mix"]
        total = sum(loss["frames"] for loss in track["losses"])
        if sum(values.values()) != total:
            raise ValueError("inconsistent EMPTY coverage")
        if total:
            expected.append(f"{label} EMPTY declarations for {total} missing mix frames. "
                            f"Covered {values['covered']}, outside {values['outside']}, unknown {values['unknown']}.")
    if [s for s in text.splitlines() if " EMPTY declarations for " in s] != expected:
        raise ValueError("EMPTY report disagrees with mixed frames")
    if [s for s in text.splitlines() if " EMPTY marks only the last " in s] != trailing:
        raise ValueError("trailing EMPTY report disagrees with mixed frames")
    if [s for s in text.splitlines() if s.startswith("Both inputs lost one full packet ")] != shared_packet_lines(tracks):
        raise ValueError("shared packet waits disagree with mixed frames")
    verify_shared(text, tracks["shared_empty"])
    if sum(tracks["shared_empty"].values()) and "buffered_holes" not in tracks:
        raise ValueError("missing simultaneous buffer hole trace")
    if sum(tracks["shared_empty"].values()) and "other_reads" not in tracks:
        raise ValueError("missing shared read trace")
    if [s for s in text.splitlines() if " pending during shared loss: " in s] != pending_lines(tracks):
        raise ValueError("pending wait report disagrees with packet gaps")
    verify_long_waits(text, tracks)
    verify_short_waits(text, tracks)
    if [s for s in text.splitlines() if " had one earlier ready poll " in s] != ready_lines(tracks):
        raise ValueError("earlier ready wait disagrees with mixed frames")
    for name in ("system", "microphone"):
        tracks[name]["ready_pairs"] = ready_pairs(text, name, tracks[name]["gaps"])
        if "contiguous_timing" in tracks[name]:
            from steady_wait import check_totals
            check_totals(tracks[name]["contiguous_timing"], tracks[name]["ready_pairs"]["contiguous"])
        tracks[name]["gap_widths"] = gap_widths(text, name, tracks[name]["gaps"])
        tracks[name]["raw_gap_waits"] = raw_gap_waits(text, name, tracks[name]["gaps"])


def ready_lines(tracks):
    """A single positive return can coexist with other audio callbacks."""
    lines = []
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        track = tracks[name]
        for kind in ("single-input", "shared"):
            measured = reached = delayed = 0
            for index, gap in enumerate(track["gaps"]):
                data = gap["dispatch"]
                other = (data.get("earlier") or {}).get("other") or {}
                ready = other.get("ready") or {}
                wait = ready.get("wait_ns")
                final = (data["poll_ns"] or {}).get("wait")
                if (ready.get("count") != 1 or other["interrupted"] != 0 or wait is None
                        or final is None or data["waited_period"] is None):
                    continue
                threshold = gap["prior_frames"]*10**9
                if final*48000 >= threshold:
                    continue
                lost = sum(row["frames"] for row in track["losses"] if row.get("gap") == index)
                shared = gap["shared_frames"]
                if not 0 <= shared <= lost:
                    raise ValueError("shared loss outside mixer coverage")
                n = shared if kind == "shared" else lost-shared
                measured += n
                if wait*48000 >= threshold:
                    reached += n
                    if data["waited_period"]:
                        delayed += n
            if measured:
                lines.append(f"{label} had one earlier ready poll without audio callbacks and a short "
                             f"final event wait for {measured} {kind} missing frames. The earlier wait "
                             f"reached one packet period for {reached} of them, including {delayed} "
                             "with runnable wait at least one period.")
    return lines


def verify_long_waits(text, tracks):
    """Count each unique lost mix position once, with the original packet's period."""
    expected = []
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        track = tracks[name]
        for kind in ("single-input", "shared"):
            total = measured = quick = 0
            for index, gap in enumerate(track["gaps"]):
                data = gap["dispatch"]
                if data["waited_period"] is not True:
                    continue
                lost = sum(row["frames"] for row in track["losses"] if row.get("gap") == index)
                shared = gap["shared_frames"]
                if not 0 <= shared <= lost:
                    raise ValueError("shared loss outside mixer coverage")
                n = shared if kind == "shared" else lost-shared
                total += n
                parts = data["poll_ns"] or {}
                if not n or "wait" not in parts:
                    continue
                measured += n
                delay = parts.get("callback_to_dequeue")
                if delay is None:
                    delay = parts["first_to_input"] + parts["input_to_dequeue"]
                if (parts["after"]+delay)*48000 < gap["prior_frames"]*10**9 <= parts["wait"]*48000:
                    quick += n
            if measured:
                expected.append(f"{label} long runnable wait covered {total} {kind} missing frames. "
                                f"For {quick} of {measured} measured frames the final event wait lasted "
                                "at least one packet period and dequeue followed in less than one period.")
    if [line for line in text.splitlines() if " long runnable wait covered " in line] != expected:
        raise ValueError("long wait timing disagrees with mixed frames")


def verify_short_waits(text, tracks):
    """Rebuild the CLI peaks from mixed positions after splitting them by cycle."""
    expected, earlier, after, peers = [], [], [], []
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        track = tracks[name]
        missing = [0] * len(track["gaps"])
        for loss in track["losses"]:
            if "gap" in loss:
                missing[loss["gap"]] += loss["frames"]
        for kind in ("single-input", "shared"):
            total = measured = observed = full_period = 0
            after_period = cpu_measured = cpu_period = 0
            paired = peer_period = 0
            peak = None
            for i, gap in enumerate(track["gaps"]):
                data = gap["dispatch"]
                if data["waited_period"] is not False:
                    continue
                shared = gap["shared_frames"]
                if not 0 <= shared <= missing[i]:
                    raise ValueError("shared loss outside mixer coverage")
                frames = shared if kind == "shared" else missing[i] - shared
                total += frames
                parts = data["poll_ns"] or {}
                if frames and "intervening" in parts:
                    observed += frames
                    if parts["intervening"] * 48000 >= gap["prior_frames"] * 10**9:
                        full_period += frames
                wall = parts.get("wait")
                if not frames or wall is None:
                    continue
                measured += frames
                threshold = gap["prior_frames"] * 10**9
                cb = (data.get("earlier") or {}).get("callback")
                if (wall * 48000 < threshold and data.get("intervening") == 1 and cb
                        and cb["count"] == 1 and cb.get("routes") == ["peer_pcm"] and "wait_ns" in cb):
                    paired += frames
                    if cb["wait_ns"] * 48000 >= threshold:
                        peer_period += frames
                if parts["after"] * 48000 >= threshold:
                    after_period += frames
                    cost = data["phase_cpu_ns"]["after"]
                    if cost is not None:
                        cpu_measured += frames
                        if cost * 48000 >= threshold:
                            cpu_period += frames
                if peak is None or wall > peak[0]:
                    peak = (wall, i, data["phase_cpu_ns"]["wait"])
            if observed:
                earlier.append(f"{label} intervening polls measured for {observed} of {total} "
                               f"{kind} missing frames with short runnable wait. "
                               f"Combined poll time reached one packet period in {full_period} of them.")
            if paired:
                peers.append(f"{label} had one intervening poll with PCM only on the other input for "
                             f"{paired} {kind} missing frames with short runnable and final event waits. "
                             f"The earlier event wait reached one packet period for {peer_period} of them.")
            if peak is not None:
                after.append(f"{label} time from event wait return to first audio callback reached one "
                             f"packet period for {after_period} of {measured} {kind} missing frames with "
                             f"short runnable wait. Thread CPU reached one period for {cpu_period} of "
                             f"{cpu_measured} measured in that subset.")
                wall, index, cpu = peak
                cost = "unavailable" if cpu is None else f"{cpu} ns"
                expected.append(f"{label} final event wait measured for {measured} of {total} "
                                f"{kind} missing frames with short runnable wait. "
                                f"Longest at gap {index} lasted {wall} ns, thread CPU {cost}.")
    if [s for s in text.splitlines() if " intervening polls measured for " in s] != earlier:
        raise ValueError("short-wait intervening poll report disagrees with mixed frames")
    if [s for s in text.splitlines() if " had one intervening poll with PCM only " in s] != peers:
        raise ValueError("peer-only event wait disagrees with mixed frames")
    if [s for s in text.splitlines() if " time from event wait return to first audio callback " in s] != after:
        raise ValueError("post-wait CPU coverage disagrees with mixed frames")
    if [s for s in text.splitlines() if " final event wait measured for " in s] != expected:
        raise ValueError("short-wait event report disagrees with mixed frames")
