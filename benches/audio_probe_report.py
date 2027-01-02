"""Selected offline device checks for the synthetic wait-count fixture."""
from mix_buckets import RATE
from pulse_pairs import one


def saved_mix_losses(text, result, *, host, gap):
    """Attach only evidence from this probe, whether or not per-source spans were retained."""
    from audio_gaps import mix_losses
    from probe_continuity import attach_interruptions, merged_ranges

    mixed, both = result["mixed_frames"], result["both_missing"]
    losses = mix_losses(text, result, both, mixed, shared=gap)
    if losses and host:
        raise ValueError("unexpected host mix loss trace")
    attach_interruptions(text, result, mixed, both, merged_ranges(losses))
    if losses:
        for name, loss in losses.items():
            result[name]["mix_losses"] = loss


def timestamp_summary(name, jumps, widest):
    if (jumps and widest <= RATE // 500) or (not jumps and widest):
        raise ValueError(f"inconsistent {name} timestamp gap width")
    return dict(timestamp_gaps=jumps, widest_jump=widest)


def gap_timing_totals(text, name, timing):
    """Use aggregate counters only. Raw gap details may end at packet gap 64."""
    from full_hd_pairs import wait_buckets
    from recording_xrun_windows import dequeue_phases, event_coverage, late_coverage

    def rows(label):
        return [line for line in text.splitlines() if line.startswith(f"{name} {label}")]

    lines = rows("raw gap late intervals")
    phases = rows("late dequeue at raw gaps")
    before = rows("late dequeue before final wait")
    other = rows("late dequeue other waits")
    if other and (len(other) != 1 or not before):
        raise ValueError("unpaired or duplicate other wait summary")
    if before and (len(before) != 1 or not phases):
        raise ValueError("unpaired or duplicate pre-wait summary")
    if not timing["timestamp_gaps"]:
        if lines or phases:
            raise ValueError("gap timing without timestamp gaps")
        return
    if "runnable_waits" not in timing or not lines:
        raise ValueError("missing scheduler or late interval groups")
    total, _ = wait_buckets(f"{name} raw gap runnable wait", rows("raw gap runnable wait"))
    groups = late_coverage(text, name, lines, total, {k: [0]*4 for k in total})
    labels = ("dequeue_only", "delivery_only", "both", "neither")
    timing["gap_lateness"] = {k: dict(zip(labels, v["total"], strict=True)) for k, v in groups.items()}
    if phases:
        line, = phases
        events = event_coverage(name, rows("raw gap final event wait"), [], [], [], [],
                                total["below"], timing["widest_jump"])
        coverage = dict(late=groups, final_events=events)
        timing["dequeue_phases"] = dequeue_phases(
            name, line, [], [], [], coverage, before_line=before[0] if before else None,
            other_line=other[0] if other else None)["total"]


def device_row(text, name, mixed, *, recovery):
    aligned, total, missing, resets, rejected, runs, longest = one(
        text, f"{name}: ",
        r"(\d+)/(\d+) aligned frames, missing (\d+), peak \d+\.\d+, discontinuities \d+, "
        r"resyncs (\d+), rejected (\d+), latest rate (?:unavailable|[+-]\d+\.\d+ ppm), "
        r"missing runs (\d+), longest (\d+) frames")
    packets, jumps, widest, overlaps, repeats, backwards = one(
        text, f"{name} input: ", r"(\d+) packets, forward gaps (\d+), widest (\d+) frames, "
        r"overlaps (\d+), repeated timestamps (\d+), backwards (\d+)")
    if jumps + overlaps + repeats + backwards >= packets:
        raise ValueError(f"inconsistent {name} timestamp counts")
    gaps = one(text, f"{name} missing frames: ", r"expired (\d+), holes (\d+), underrun (\d+)")
    if total != mixed or aligned + missing != total or rejected >= packets:
        raise ValueError(f"inconsistent {name} input totals")
    if missing:
        if not 1 <= runs <= missing or not longest + runs - 1 <= missing <= runs * longest:
            raise ValueError(f"inconsistent {name} gap counts")
    elif runs:
        raise ValueError(f"unexpected {name} gaps")
    timing = timestamp_summary(name, jumps, widest)
    if any(f"{name} {part}" in text for part in ("all-zero returns", "first zero return", "zero return clock")):
        from pipewire_audio import graph_markers

        markers = graph_markers(text, name, jumps)
        returns = dict(marked=markers["empty_marked"], **markers["empty_zero_returns"])
        if "first_empty_zero_read" in markers:
            returns["first_read"] = markers["first_empty_zero_read"]
        if "first_empty_zero_clock" in markers:
            verdict = markers["first_empty_zero_clock"]
            if verdict == "rejected" and not rejected:
                raise ValueError(f"inconsistent {name} first zero return clock")
            returns["first_clock"] = verdict
        timing["empty_returns"] = returns
    if " pair runnable wait:" in text:
        from full_hd_pairs import ready_pairs

        # This reader checks whole-input totals only. It does not retain the
        # individual gap rows, even when the probe printed a trace prefix.
        groups = ready_pairs(text, name, [], omitted=jumps)
        if "runnable" not in groups["gap"]:
            raise ValueError(f"missing {name} runnable waits")
        timing["runnable_waits"] = dict(
            packets=packets, **{kind: group["runnable"] for kind, group in groups.items()})
    if " raw gap late intervals" in text or " late dequeue " in text:
        gap_timing_totals(text, name, timing)
    if recovery:
        _, start = gap_offsets(text, name, jumps, runs, longest, mixed)
        timing.update(missing_runs=runs, longest_gap_start=start)
    return packets, rejected, resets, missing, longest, gaps, None, timing


# Only the interrupted pulse reader and its dependencies for the footer fixture.
import re
from mix_buckets import WINDOW_SECONDS, check_intersection, loss_windows, per_second_rows
from pulse_pairs import MAX_TRACE_SECONDS
from worker_clock import take_interrupted, take_slice, take_stop, take_waits
from audio_gaps import shared_gap, incomplete_gap, shared_loss_totals


def resampling(output, name, accepted, packets, resets):
    """Generated samples precede retention, late arrival and mixer loss."""
    rows = re.findall(rf"^{name} resampling: (.*)$", output, re.M)
    match = re.fullmatch(r"(\d+) output frames, (\d+) added, (\d+) removed, "
                         r"(\d+) input frames with limited correction", rows[0]) if len(rows) == 1 else None
    if not match:
        raise ValueError(f"invalid {name} resampling")
    generated, added, removed, limited = map(int, match.groups())
    # The first packet of each sequence is unity. Within a sequence,
    # fractional carry changes a packet's length by less than one extra
    # frame beyond the 1000 ppm bound.
    initial = resets + 1
    if (generated + removed != accepted + added or generated < initial
            or max(removed, limited) > accepted - initial
            or added + removed > (accepted - initial) // 1000 + packets - initial
            or (packets == initial and (added or removed or limited))):
        raise ValueError(f"inconsistent {name} resampling totals")
    return dict(output=generated, added=added, removed=removed, limited=limited)


def sustained_coverage(start, total, missed):
    """Find the first uninterrupted 50 ms from sorted or overlapping half-open spans."""
    candidate = start
    for left, right in sorted(missed):
        if left - candidate >= 2400:
            break
        candidate = max(candidate, right)
    return candidate - start if total - candidate >= 2400 else None


def recovery_delays(lines, gap, *, total=None, tracks=None):
    """Validate printed recovery against the union of both mixer loss histories."""
    prefix = "50 ms continuous input"
    rows = [line for line in lines if line.startswith(prefix)]
    if not rows:
        return None  # Older reports omit this observation.
    value = r"(unconfirmed|[0-9]{1,20})"
    pattern = (prefix + r" after longest simultaneous gap \(delay in full mix frames\): "
               rf"system {value}, microphone {value}, both {value}")
    if not gap or len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("invalid shared recovery report")
    start = gap["start"] + gap["frames"]
    names = ("system", "microphone", "both")
    delays = {name: None if v == "unconfirmed" else int(v)
              for name, v in zip(names, match.groups(), strict=True)}
    for delay in delays.values():
        if delay is not None and start + delay + 2400 > (2**64 - 1 if total is None else total):
            raise ValueError("recovery exceeds mixed frames")
    if delays["both"] is not None and any(
            delays[k] is None or delays[k] > delays["both"] for k in names[:2]):
        raise ValueError("joint recovery precedes an input")
    if tracks is not None and total is not None:
        spans = {}
        for name in names[:2]:
            trace = tracks[name].get("mix_losses")
            if trace and trace["complete"]:
                spans[name] = [(s["start"], s["start"] + s["frames"]) for s in trace["spans"]]
        if len(spans) == 2:
            spans["both"] = spans["system"] + spans["microphone"]
        for name, missing in spans.items():
            if sustained_coverage(start, total, missing) != delays[name]:
                raise ValueError(f"{name} recovery differs from mixer coverage")
    return delays


def joint_prefix_counts(zeros):
    """Read four pre-gain channel counts from the same 50 ms mixer window."""
    pair = r"left ([0-9]{1,4}), right ([0-9]{1,4})"
    pattern = rf"Joint recovery leading zeros \(first 2400 frames before volume\): system {pair}, microphone {pair}"
    if len(zeros) != 1 or not (match := re.fullmatch(pattern, zeros[0])):
        raise ValueError("invalid joint channel counts")
    sl, sr, ml, mr = map(int, match.groups())
    if max(sl, sr, ml, mr) > 2400:
        raise ValueError("joint channel prefix exceeds recovery")
    return dict(system=dict(left=sl, right=sr), microphone=dict(left=ml, right=mr))


def attach_probe_recovery(lines, gap, tracks, total):
    """Check standalone mixer evidence. No file or encoder timeline is implied."""
    delays = recovery_delays(lines, gap, total=total, tracks=tracks)
    zeros = [line for line in lines if line.startswith("Joint recovery leading zeros")]
    if zeros and (not delays or delays["both"] is None):
        raise ValueError("joint channel counts without confirmed recovery")
    if not delays:
        return  # Older probes omit the observation.
    gap["recovery"] = delays
    if delays["both"] is not None:
        start = gap["start"] + gap["frames"] + delays["both"]
        gap["joint_window"] = dict(start=start, frames=2400, leading_zeros=joint_prefix_counts(zeros))


def interrupted_reads(lines, result):
    """Verify the bounded final read history against every covered part of a pulse second."""
    total = result["mixed_frames"]
    size = min(total // 480, 400)
    match = re.fullmatch(r"Interrupted pulse reads: (\d+) blocks, mix origin (-?\d+) frames from reference", lines[0])
    if not match or int(match[1]) != size or len(lines) != size + 1:
        raise ValueError("invalid interrupted pulse read header")
    origin = int(match[2])
    if not -(1 << 64) < origin < (1 << 64):
        raise ValueError("invalid interrupted pulse clock")
    pattern = r"Pulse read (\d+): (\d+) to (\d+) ns, missing (\d+)/(\d+)/(\d+)"
    first = total - size * 480
    ending = result["ending_frames"]
    rows = []
    remaining = {}
    previous = 0
    for i, line in enumerate(lines[1:]):
        if not (m := re.fullmatch(pattern, line)):
            raise ValueError("invalid interrupted pulse read")
        start, before, after, system, mic, both = map(int, m.groups())
        if start != first + i * 480 or not previous <= before <= after < 1 << 64:
            raise ValueError("noncontiguous interrupted pulse reads")
        previous = after
        check_intersection(system, mic, both, 480)
        counts = dict(system=system, microphone=mic, both=both)
        second = start // RATE
        if second not in remaining:
            remaining[second] = result["seconds"][second]["missing"].copy()
        for name, lost in counts.items():
            remaining[second][name] -= lost
            boundary = total - ending[name]
            suffix = max(0, min(480, start + 480 - boundary))
            if lost < suffix or (start < boundary <= start + 480 and lost == 480):
                raise ValueError("pulse read disagrees with terminal loss")
        rows.append(dict(start=start, before_ns=before, after_ns=after, missing=counts))
    for second, counts in remaining.items():
        # The oldest retained block can start part way through a second.
        skipped = max(0, first - second * RATE)
        check_intersection(counts["system"], counts["microphone"], counts["both"], skipped)
        for name, lost in counts.items():
            boundary = total - ending[name]
            if skipped and (lost < min(skipped, first - boundary)
                            or (second * RATE < boundary <= first and lost == skipped)):
                raise ValueError("unretained frames disagree with terminal loss")
    return dict(origin_frames=origin, reads=rows)


def interrupted_mix(lines, result):
    """Reconcile prefix-only recovery with exact tails and bounded coverage counts."""
    total = result["mixed_frames"]
    ending = result["ending_frames"]
    missing = {name: sum(row["missing"][name] for row in result["seconds"]) for name in ending}
    both = missing["both"]
    labels = ["Longest gap on one or both inputs:", "Longest shared gap:"]
    if both:
        labels += ["Shared gap system:", "Shared gap microphone:"] + [
            f"Shared loss totals (system {kind}):" for kind in ("expired", "holes", "underrun")
        ] + ["50 ms continuous input"]
        if lines[-1].startswith("Joint recovery leading zeros"):
            labels.append("Joint recovery leading zeros")
    if len(lines) != len(labels) or any(not line.startswith(label) for line, label in zip(lines, labels)):
        raise ValueError("invalid interrupted mixer rows")
    text = "\n".join(lines)
    gap = shared_gap(text, both, total)
    combined = incomplete_gap(text, total, missing, gap)
    if combined:
        result["longest_incomplete_gap"] = combined
    if gap:
        result["shared_loss_totals"] = shared_loss_totals(text, both, gap)
        attach_probe_recovery(lines, gap, None, total)
        result["longest_shared_gap"] = gap
    check_interrupted_intervals(result)


def check_interrupted_intervals(result):
    """Check parsed and archived recovery intervals against the measured prefix."""
    total = result["mixed_frames"]
    ending = result["ending_frames"]
    gap = result.get("longest_shared_gap")
    combined = result.get("longest_incomplete_gap")
    windows = {}
    if gap:
        for name, delay in gap["recovery"].items():
            if delay is not None:
                start = gap["start"] + gap["frames"] + delay
                if start + 2400 > total - ending[name]:
                    raise ValueError("recovery overlaps terminal loss")
                windows[name] = (start, start + 2400)

    # The shared suffix is exact. An alternating loss can keep the union
    # incomplete for longer than either source's terminal run.
    for peak, tail, exact in ((gap, ending["both"], True), (combined, max(ending.values()), False)):
        if not peak:
            continue
        stop = peak["start"] + peak["frames"]
        if (tail > peak["frames"] or (stop == total and not tail)
                or (stop == total and exact and tail != peak["frames"])
                or (stop < total and stop >= total - tail)):
            raise ValueError("interrupted mixer peak contradicts terminal loss")

    def check_counts(start, frames, lost, clean):
        def overlap(first, stop):
            return max(0, min(start + frames, stop) - max(first, start))

        incomplete = lost["system"] + lost["microphone"] - lost["both"]
        for peak, count in ((gap, lost["both"]), (combined, incomplete)):
            if peak and overlap(peak["start"], peak["start"] + peak["frames"]) > count:
                raise ValueError("interrupted mixer gap exceeds measured loss")
        if not gap:
            return
        # Joint coverage requires both inputs to be present. Even an
        # isolated missing sample on one side breaks a continuous run.
        for name in ending:
            count = incomplete if name == "both" else lost[name]
            if name in windows and overlap(*windows[name]) > frames - count:
                raise ValueError("interrupted recovery exceeds measured coverage")
            # A wholly clean bucket can establish an upper bound without
            # guessing the positions of losses within a partial bucket.
            if count:
                clean.pop(name, None)
            else:
                since = clean.setdefault(name, max(start, gap["start"] + gap["frames"]))
                if start + frames - since >= 2400 and (name not in windows or windows[name][0] > since):
                    raise ValueError("interrupted recovery ignores continuous coverage")

    clean = {}
    for second, bucket in enumerate(result["seconds"]):
        check_counts(second * RATE, bucket["frames"], bucket["missing"], clean)
    clean = {}
    for block in result.get("read_window", {}).get("reads", []):
        check_counts(block["start"], 480, block["missing"], clean)


def interrupted_pulses(text, seconds):
    """Accept only a contiguous prefix. Never fill unmeasured seconds with zeros."""
    lines = text.splitlines()
    scheduling = take_slice(lines)
    worker = take_interrupted(lines)
    dispatch_stop = take_stop(lines, worker)
    waits = take_waits(lines)
    if not lines or not 3 <= seconds <= MAX_TRACE_SECONDS:
        raise ValueError("invalid interrupted pulse duration")
    header = re.fullmatch(r"Interrupted pulse probe: (\d+) of (\d+) frames at 48000 Hz", lines[0])
    if not header:
        raise ValueError("missing interrupted pulse header")
    mixed, requested = map(int, header.groups())
    if requested != seconds * RATE or not 0 < mixed < requested or mixed % 480:
        raise ValueError("invalid interrupted mix bounds")
    count = (mixed + RATE - 1) // RATE
    ending = None
    inputs = {}
    history = None
    mix = None
    first = count + 2
    if len(lines) > first and lines[first].startswith("Longest gap on one or both inputs:"):
        # These rows precede optional per-read details and both input summaries.
        stop = next((i for i in range(first, len(lines)) if lines[i].startswith("Interrupted ")), len(lines))
        mix = lines[first:stop]
        lines = lines[:first] + lines[stop:]
    if len(lines) > count + 2 and lines[count + 2].startswith("Interrupted pulse reads:"):
        history = lines[count + 2:-4]
        if not history:
            raise ValueError("incomplete interrupted pulse reads")
        lines = lines[:count + 2] + lines[-4:]
    if len(lines) == count + 6:
        # Only the joint Linux probe retains the actual interpolator totals.
        # A stopped capture cannot establish a full-duration rate estimate.
        for index, name in enumerate(("system", "microphone")):
            start = count + 2 + 2 * index
            header, correction = lines[start:start + 2]
            pattern = rf"Interrupted {name} input: (\d+) accepted packets, (\d+) accepted frames, (\d+) resets"
            if not (match := re.fullmatch(pattern, header)):
                raise ValueError(f"invalid interrupted {name} input")
            packets, accepted, resets = map(int, match.groups())
            if not 0 <= resets < packets <= accepted <= packets * 9600:
                raise ValueError(f"inconsistent interrupted {name} counts")
            stats = resampling(correction, name, accepted, packets, resets)
            inputs[name] = dict(accepted_packets=packets, accepted_frames=accepted, resets=resets, resampling=stats)
        lines = lines[:-4]
    if len(lines) == count + 2:
        match = re.fullmatch(r"Interrupted pulse ending: system missing (\d+), microphone missing (\d+) frames",
                             lines[-1])
        if not match:
            raise ValueError("invalid interrupted probe ending")
        ending = tuple(map(int, match.groups()))
        if max(ending) > mixed:
            raise ValueError("interrupted suffix exceeds the measured mix")
    elif len(lines) != count + 1:
        raise ValueError("unexpected interrupted probe output")
    rows, shared = per_second_rows(text, "Interrupted pulse second", count, markers=True)
    buckets = []
    for i, (left, system, right, mic) in enumerate(rows):
        frames = min(RATE, mixed - i * RATE)
        for index, (missing, markers) in enumerate(((left, system), (right, mic))):
            end = i * RATE + frames
            valid_end = mixed
            if ending is not None:
                valid_end -= ending[index]
                # Every position of a reported terminal run must be missing.
                # Its predecessor, when present, ends the previous good run.
                suffix = min(frames, max(0, end - valid_end))
                if missing < suffix or (i * RATE < valid_end <= end and missing == frames):
                    raise ValueError("interrupted suffix disagrees with measured loss")
            # Only the last marker can finish in a later bucket. It cannot
            # finish its quiet guard inside the terminal loss.
            required = max(0, markers * 672 - min(671, max(0, valid_end - end)))
            if i == 0 and markers:
                # The first onset cannot borrow its leading guard from
                # before this probe. Later onsets can share valid quiet.
                required += 240
            if missing + required > frames:
                raise ValueError("impossible interrupted pulse counts")
        buckets.append(dict(frames=frames, missing=dict(system=left, microphone=right),
                            markers=dict(system=system, microphone=mic)))
        if shared is not None:
            check_intersection(left, right, shared[i], frames)
            if ending is not None:
                # Both terminal runs end on the last measured frame.
                stop = mixed - min(ending)
                suffix = min(frames, max(0, i * RATE + frames - stop))
                if shared[i] < suffix or (i * RATE < stop <= i * RATE + frames and shared[i] == frames):
                    raise ValueError("simultaneous loss disagrees with interrupted suffix")
            buckets[-1]["missing"]["both"] = shared[i]
    result = dict(interrupted=True, requested_seconds=seconds, mixed_frames=mixed, seconds=buckets)
    if dispatch_stop is not None:
        if ending is None or shared is None:
            raise ValueError("dispatch stop needs measured terminal loss")
        result["dispatch_stop"] = dispatch_stop
    if waits is not None:
        if ending is None or shared is None:
            raise ValueError("interrupted waits need a measured ending and shared loss")
        for name, source in inputs.items():
            if source["accepted_packets"] > waits[name]["runnable_waits"]["packets"]:
                raise ValueError("more accepted packets than interrupted raw packets")
        result["interrupted_waits"] = waits
    result.update(scheduling)
    if worker is not None:
        if ending is None or shared is None:
            raise ValueError("interrupted worker needs a measured ending and shared loss")
        result["interrupted_worker"] = worker
    if shared is not None:
        result["both_missing"] = sum(shared)
        if mixed >= WINDOW_SECONDS * RATE:
            result["loss_windows"] = list(loss_windows([row["missing"] for row in buckets], mixed))
    if inputs:
        for name, source in inputs.items():
            if source["resampling"]["output"] < mixed - sum(row["missing"][name] for row in buckets):
                raise ValueError(f"insufficient generated {name} frames")
        result["inputs"] = inputs
    if ending is not None:
        result["ending_frames"] = dict(system=ending[0], microphone=ending[1], both=min(ending))
    if history:
        if not inputs or shared is None or ending is None:
            raise ValueError("missing interrupted pulse read coverage")
        result["read_window"] = interrupted_reads(history, result)
    if mix:
        if not inputs or shared is None or ending is None:
            raise ValueError("missing interrupted mixer coverage")
        interrupted_mix(mix, result)
    return result
