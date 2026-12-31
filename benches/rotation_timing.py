"""Validate Linux MP4 cut timing against the encoder worker report."""
import re


def rotation_peak(output, worker, slow_frames):
    rows = [line for line in output.splitlines() if line.startswith("MP4 rotation")]
    if not rows:
        return None
    match = re.fullmatch(
        r"MP4 rotation peak: segment ([1-9]\d{0,9}) on frame (\d{1,10}) from (\d{1,20}) to (\d{1,20}) ns, "
        r"trailer (\d{1,20}) ns, sync (\d{1,20}) ns, publication (\d{1,20}) ns", rows[0])
    if len(rows) != 1 or not match:
        raise ValueError("invalid MP4 rotation trace")
    segment, frame, start, end, trailer, sync, publication = map(int, match.groups())
    total = trailer + sync + publication
    peak = worker.get("finalization")
    if (segment >= 2**32 or frame >= worker["frames"] or not start < end < 2**64
            or total > end - start or total > round(worker["slowest_ms"] * 1e6) + 500
            or (frame == worker["slowest_index"] and total > round(worker["mux_ms"] * 1e6) + 500)
            or not peak or peak["segment"] < segment or total > round(peak["total_ms"] * 1e6) + 500):
        raise ValueError("inconsistent MP4 rotation trace")
    parts = dict(trailer=trailer, sync=sync, publication=publication, total=total)
    if peak["segment"] == segment and any(
            abs(round(peak[f"{name}_ms"] * 1e6) - ns) > 500 for name, ns in parts.items()):
        raise ValueError("MP4 rotation disagrees with finalization")
    for index, left, right, work in slow_frames:
        if ((index < frame and right > start) or (index > frame and left < end)
                or (index == frame and ((left, right) != (start, end) or work < total))):
            raise ValueError("MP4 rotation disagrees with slow frames")
    return (start, end, dict(segment=segment, frame=frame, bracket_slack_ns=end - start - total,
                             **{f"{key}_ns": ns for key, ns in parts.items()}))


def file_sync_timings(output, segments, finalization, *, rotation=None, complete=True):
    """Check each phase against published files, including final cuts made during drain."""
    lines = [s for s in output.splitlines() if s.startswith("MP4 sync during")]
    phases = {}
    offset = 0
    for line in lines:
        match = re.fullmatch(
            r"MP4 sync during (encoding|drain): segments ([1-9]\d{0,9}), total (\d{1,23}\.\d{3}) ms, "
            r"peak (\d{1,23}\.\d{3}) ms on segment ([1-9]\d{0,9})", line)
        if not match or "drain" in phases or match[1] in phases:
            raise ValueError("invalid MP4 sync phase")
        name, count, segment = match[1], int(match[2]), int(match[5])
        total, peak = [int(ms.replace(".", "")) for ms in (match[3], match[4])]
        # Each rounded millisecond value has a half-microsecond uncertainty.
        if (not offset < segment <= offset + count <= segments or peak > total
                or (count == 1 and peak != total) or 2 * total - 1 > count * (2 * peak + 1)
                or peak > round(finalization["total_ms"] * 1000)):
            raise ValueError("inconsistent MP4 sync phase")
        if offset < finalization["segment"] <= offset + count:
            measured = round(finalization["sync_ms"] * 1000)
            if measured > peak or (segment == finalization["segment"] and measured != peak):
                raise ValueError("MP4 sync disagrees with finalization")
        if name == "encoding" and rotation is not None:
            delta = rotation["sync_ns"] - peak * 1000
            if (rotation["segment"] > count or delta > 500
                    or (rotation["segment"] == segment and delta < -500)):
                raise ValueError("MP4 sync disagrees with rotation")
        phases[name] = dict(segments=count, total_us=total, peak_us=peak, segment=segment)
        offset += count
    if (not 0 < segments < 2**32 or offset != segments or not 1 <= finalization["segment"] <= segments
            or (complete and "drain" not in phases) or (rotation is not None and "encoding" not in phases)):
        raise ValueError("incomplete MP4 sync coverage")
    threads = [s for s in output.splitlines() if s.startswith("MP4 sync thread")]
    if threads:
        if len(threads) != len(phases):
            raise ValueError("incomplete MP4 sync thread coverage")
        for (name, phase), line in zip(phases.items(), threads, strict=True):
            match = re.fullmatch(
                r"MP4 sync thread (encoding|drain): segment ([1-9]\d{0,9}), sync (\d{1,20}) ns, "
                r"window (\d{1,20}) ns, CPU (?:(\d{1,20}) ns|unavailable), "
                r"runnable wait (?:(\d{1,20}) ns|unavailable)", line)
            if not match or match[1] != name or int(match[2]) != phase["segment"]:
                raise ValueError("invalid MP4 sync thread")
            sync, window, cpu, wait = [int(v) if v is not None else None for v in match.groups()[2:]]
            if (abs(sync - phase["peak_us"] * 1000) > 500 or not sync <= window < 2**64
                    or max(cpu or 0, wait or 0) >= 2**64
                    or (name == "encoding" and rotation is not None and phase["segment"] == rotation["segment"]
                        and sync != rotation["sync_ns"])):
                raise ValueError("inconsistent MP4 sync thread")
            # Counters bracket the syscall. Keep raw values, including clock skew.
            residual = None if cpu is None or wait is None else max(0, sync - cpu - wait)
            phase["thread"] = dict(sync_ns=sync, window_ns=window, cpu_ns=cpu,
                                   runnable_wait_ns=wait, unexplained_ns=residual)
    return phases


def audio_end(pcm, frames, *, trimmed=False):
    """Inspect the very end of a two-tone take, excluding AAC priming and padding."""
    import math
    from recording_content import LEAD_IN, SHORT, stereo_windows

    stop = LEAD_IN + frames
    expected = stop if trimmed else ((stop + 1023) // 1024) * 1024
    if frames < SHORT or len(pcm) != 2 * expected:
        raise ValueError("inconsistent decoded audio length at stop")
    # Keep a full Hann window for frequency separation. Energy over the
    # non-overlapping remainder alone catches a silent fractional block.
    tail = frames % SHORT
    tones = stereo_windows(pcm, [frames - SHORT])
    rms = {}
    for i, side in enumerate(("left", "right")):
        if any(tones[side][source] != "1" for source in ("system", "microphone")):
            raise ValueError("missing input tone at end of saved audio")
        if tail:
            samples = pcm[2 * (stop - tail) + i:2 * stop:2]
            level = math.sqrt(math.fsum(x * x for x in samples) / tail)
            if not math.isfinite(level) or level < 0.02:
                raise ValueError("invalid or weak fractional audio block")
            rms[side] = round(level, 6)
    return dict(start=frames - SHORT, end=frames, remainder=tail, tones=tones, remainder_rms=rms or None)


class UnexpectedQueueTimeout(RuntimeError):
    """Retain only decoded metrics after the temporary recording is removed."""

    def __init__(self, prefix):
        super().__init__("encoder queue timed out during a recovery trial")
        self.prefix = prefix


def timeout_snapshot(output, submitted):
    """A concurrent dequeue can change pending depth or hide the active timer."""
    rows = [line for line in output.splitlines() if line.startswith("Encoder retry timeout")]
    if not rows:
        return None
    match = re.fullmatch(
        r"Encoder retry timeout: slot (\d+) waited (\d+\.\d{3}) ms, (\d+)/12 frames pending, "
        r"(?:frame (\d+) active for (\d+\.\d{3}) ms|active frame unavailable)", rows[0])
    if len(rows) != 1 or not match:
        raise ValueError("invalid queue timeout snapshot")
    slot, wait, pending, active, elapsed = match.groups()
    active = None if active is None else int(active)
    if (int(slot) != submitted or int(pending) > min(submitted, 12)
            or (active is not None and active + 1 + int(pending) != submitted)):
        raise ValueError("queue snapshot disagrees with published video")
    return dict(slot=submitted, waited_ms=float(wait), pending=int(pending),
                active_frame=active, active_ms=None if elapsed is None else float(elapsed))


def sync_overlap(output, syncs, blocked, *, required=False):
    """A deadline can be inside a sync even if another file has the phase peak."""
    rows = [line for line in output.splitlines() if line.startswith("MP4 sync at queue timeout")]
    if not rows and not required:
        return None
    if len(rows) != 1:
        raise ValueError("missing or repeated sync at queue timeout")
    match = re.fullmatch(
        r"MP4 sync at queue timeout: segment ([1-9]\d{0,9}), (\d{1,23}\.\d{3}) ms elapsed of "
        r"(\d{1,23}\.\d{3}) ms, (\d{1,23}\.\d{3}) ms of retry overlapped", rows[0])
    if not match or "encoding" not in syncs:
        raise ValueError("invalid sync at queue timeout")
    segment = int(match[1])
    elapsed, total, overlap = (int(v.replace(".", "")) for v in match.groups()[1:])
    active = syncs["encoding"]
    expected = min(elapsed * 1000, blocked["elapsed_ns"])
    if (segment > active["segments"] or elapsed > total or total > active["peak_us"]
            or (segment == active["segment"] and total != active["peak_us"])
            or abs(overlap * 1000 - expected) > 500):
        raise ValueError("inconsistent queue retry overlap")
    return dict(segment=segment, elapsed_us=elapsed, total_us=total, retry_overlap_us=overlap)


def timeout_loss(measured, interval, rejected_end, packets, presentation=None):
    """Intersect the longest loss with the decoded prefix and both unsaved regions."""
    from audio_gaps import check_gap_publication, file_ranges
    from recording_content import LEAD_IN

    if not measured:
        return None
    coverage = measured.get("coverage")
    if not coverage or not packets:
        raise ValueError("missing timeout loss coverage")
    gap = coverage["longest_incomplete_gap"]
    begin = gap["start"]
    stop = begin + gap["frames"]
    end, mixed = interval["end"], interval["mixed_frames"]
    lengths = [n * 1024 for n in packets]
    if not 0 <= sum(lengths) - LEAD_IN - end < 1024:
        raise ValueError("invalid timeout AAC duration")
    if presentation is not None:
        if len(presentation) != len(lengths) or min(presentation) <= 0 or sum(presentation) != LEAD_IN + end:
            raise ValueError("invalid timeout presentation duration")
        lengths = presentation
    saved = max(0, min(stop, end) - begin)
    rejected = max(0, min(stop, rejected_end) - max(begin, end))
    carry = max(0, stop - max(begin, rejected_end))
    files = file_ranges(lengths, LEAD_IN + begin, saved) if saved else []
    check_gap_publication(measured.get("publication"), gap["frames"], files)
    longest = dict(gap, saved=saved, rejected=rejected, carry=carry, files=files)

    # Never infer the location of additional gaps from the longest one.
    inputs = {}
    for label, total in measured["missing"].items():
        if label == "Both inputs":
            name, bounds = "shared", measured.get("shared_publication")
        else:
            name = label.lower()
            bounds = measured.get("input_publication", {}).get(name)
        if not bounds:
            raise ValueError("missing timeout loss bounds")
        low, high = bounds["minimum"], bounds["maximum"]
        # Each loss is a subset of the incomplete union. At least the
        # longest gap's known portions have to fit on their respective sides.
        extra = coverage["incomplete_frames"] - total
        if (low < max(0, total - (mixed - end)) or high > min(total, end)
                or high < saved - extra or low > total - (rejected + carry - extra)):
            raise ValueError("inconsistent timeout loss bounds")
        inputs[name] = dict(saved=bounds, outside=dict(minimum=total-high, maximum=total-low))
    return dict(incomplete=coverage["incomplete_frames"], longest=longest, inputs=inputs,
                breakdown=measured["breakdown"])


def timeout_mix(output, fps, submitted, decoded, packets=None, *, presentation=None):
    """Keep the rejected interval and any mixer carry outside saved audio."""
    from audio_gaps import interrupted_coverage
    from segment_tools import published_mix_range
    from video_modes import MODES

    profile = f"720p{fps}"
    mode = MODES[profile]
    media = dict(profile=profile, frames=decoded + mode.linux_lead, captured_frames=decoded)
    measured = interrupted_coverage(output)
    interval = published_mix_range(output, media, "Linux", submitted=submitted,
                                   coverage=measured.get("coverage") if measured else None)
    if not interval or decoded != submitted:
        raise ValueError("missing complete mix prefix at timeout")
    rejected_end = interval["end"] + mode.step
    carry = interval["mixed_frames"] - rejected_end
    if not 0 <= carry < 480:
        raise ValueError("queue timeout needs exactly one rejected interval")
    return dict(interval, rejected_end=rejected_end, carry_frames=carry,
                reported_missing=measured["missing"] if measured else None,
                loss=timeout_loss(measured, interval, rejected_end, packets, presentation))


def retry_clock(output, blocked):
    """Keep absolute monotonic bounds local to the profiler join."""
    rows = [line for line in output.splitlines() if line.startswith("Encoder timeout clock")]
    if len(rows) != 1:
        raise ValueError("missing or repeated queue timeout clock")
    match = re.fullmatch(r"Encoder timeout clock: slot (\d{1,10}), rejected between (\d{1,20}) and (\d{1,20}) ns",
                         rows[0])
    if not match:
        raise ValueError("invalid queue timeout clock")
    slot, lower, upper = map(int, match.groups())
    if slot != blocked["slot"] or not 0 < blocked["elapsed_ns"] <= lower <= upper < 2**64:
        raise ValueError("inconsistent queue timeout clock")
    return lower, upper


class InterruptedToneMismatch(ValueError):
    """Keep the failed windows for comparison with the other decode of the same AAC packets."""

    def __init__(self, evidence):
        super().__init__("decoded tones disagree with the interrupted input")
        self.evidence = evidence


def timeout_tones(pcm, frames, packets, loss, cut, *, presentation=None, leading=None):
    """Check an isolated input cut and the first stable return on both speakers."""
    from audio_gaps import file_ranges
    from recording_content import LEAD_IN, SHORT, decoded_recovery, stereo_windows, tone_level, tone_window

    if not loss:
        raise ValueError("no reported loss during timeout interruption")
    if set(loss["inputs"]) != {cut}:
        totals = {name: b["saved"]["minimum"] + b["outside"]["maximum"]
                  for name, b in loss["inputs"].items()}
        raise ValueError(f"expected isolated {cut} interruption, missing frames {totals}")
    gap = loss["longest"]
    start = gap["start"]
    end = start + gap["frames"]
    if gap["saved"] != gap["frames"] or end > frames or gap["frames"] < 4 * SHORT:
        raise ValueError("too few published input windows before timeout")
    # Stay away from AAC transitions at both edges of the gap.
    offsets = range(start + SHORT, end - 2*SHORT + 1, SHORT)
    inside = stereo_windows(pcm, offsets)
    mismatches = []
    for i, offset in enumerate(offsets):
        errors = {}
        for index, (side, channel) in enumerate(inside.items()):
            for name, hz in (("system", 660), ("microphone", 440)):
                if channel[name][i] != ("0" if name == cut else "1"):
                    level = tone_level(tone_window(pcm, offset, index), hz)
                    errors[f"{name}_{side}"] = round(level, 7)
        if errors:
            lengths = presentation if presentation is not None else [n*1024 for n in packets]
            files = file_ranges(lengths, LEAD_IN+offset, SHORT)
            restart = 0
            for part in files:
                index = int(part["file"][:-4])-1
                if index:
                    physical = part["start"] + (leading[index] if leading is not None else 0)
                    restart += max(0, min(part["frames"], 1024-physical))
            mismatches.append(dict(start=offset, files=files, restart_frames=restart, levels=errors))
    recovered = decoded_recovery(pcm, end, frames, packets, presentation=presentation)
    if recovered["delay"]["both"] is None:
        raise ValueError("missing stereo recovery before queue timeout")
    evidence = dict(interior=inside, recovered=recovered)
    if mismatches:
        raise InterruptedToneMismatch(dict(evidence, mismatches=mismatches))
    return evidence


def compare_history(packets, frames, reference, loss, cut, decode):
    """Vary only the number of preceding packets at a fresh AAC decoder."""
    from pipewire_retry_recording import replay_cuts

    if len(packets) != 2:
        raise ValueError("expected one physical decoder restart")
    trials = []
    for history in (0, 1, 3):
        pcm, (edge,) = replay_cuts(packets, frames, history, reference, decode)
        # File coordinates here describe the unique packet split, not an MP4 edit.
        try:
            evidence = timeout_tones(pcm, frames, packets, loss, cut, leading=[0, history*1024])
        except InterruptedToneMismatch as error:
            evidence = error.evidence
        mismatches = evidence.get("mismatches", [])
        if history == 3 and (mismatches or max(edge["first_peak"], edge["rest_peak"] or 0) > .001):
            raise ValueError("three-packet restart disagrees with uninterrupted playback")
        trials.append(dict(history=history, edge=edge, mismatches=mismatches,
                           recovery=evidence["recovered"]["delay"]))
    return trials


def interruption_history(folder, segments, frames, reference, loss, cut):
    from aac_adts import packet_offsets
    from pipewire_retry_recording import decode_packets
    from segment_tools import joined_aac

    packets = [s["audio_packets"] for s in segments]
    with joined_aac(folder, segments, edited=True) as stream:
        offsets = list(packet_offsets(stream, sum(packets)))
        offsets.append(stream.tell())

        def decode(start, end):
            return decode_packets(stream, offsets, start, end)

        if decode(0, sum(packets)) != reference:
            raise ValueError("changed continuous AAC reference")
        return compare_history(packets, frames, reference, loss, cut, decode)


def queue_timeout(output, folder, fps, *, controlled=True, cut=None, edited=False):
    """Verify the accepted prefix even if an ordinary pressure run failed."""
    from linux_encoder import finalization_report, retry_phases
    from pipewire_retry_recording import inspect

    def one(pattern):
        matches = re.findall(pattern, output, re.M)
        if len(matches) != 1:
            raise ValueError("missing or repeated queue timeout evidence")
        return matches[0]

    if fps not in (30, 60) or output.count("encoder queue full at playout deadline") != 1:
        raise ValueError("unexpected recording failure")
    saved = int(one(r"^Recording stopped early\. Saved all (\d+) submitted frames\.$"))
    segments, duration = map(int, one(rf"^Published video 720p{fps} segments=(\d+) duration_ms=(\d+)$"))
    snapshot = timeout_snapshot(output, saved)
    if (not 12 <= saved < 2 * fps or duration != (saved + fps // 30) * 1000 // fps
            or (controlled and (fps != 60 or saved != 74 or segments != 2
                                or not snapshot or snapshot["active_frame"] != 61))):
        raise ValueError("queue timeout disagrees with submitted or published video")
    failure = dict(reason="encoder_queue", encoder_retry=snapshot)
    phases = retry_phases(output, 2 * fps, interrupted=failure)
    if not phases or "timeout" not in phases or (controlled and "recovered" in phases):
        raise ValueError("missing isolated timeout")
    blocked = phases["timeout"]
    if blocked["slot"] != saved:
        raise ValueError("queue timeout disagrees with published video")
    if controlled and (not blocked["polls"] or "thread" not in blocked or "unread" not in blocked):
        raise ValueError("missing timeout audio polls")
    lower, upper = retry_clock(output, blocked)
    blocked["clock_uncertainty_ns"] = upper - lower
    syncs = file_sync_timings(output, segments, finalization_report(output))
    if controlled and (syncs["encoding"]["thread"]["sync_ns"] < 400_000_000
                       or syncs["encoding"]["segment"] != 1):
        raise ValueError("missing extended sync at timeout")
    overlap = sync_overlap(output, syncs, blocked, required=controlled)
    audio, mix = {}, {}

    def verify_end(segments, _counts, separate, continuous):
        packets = [s["audio_packets"] for s in segments]
        pictures = sum(s["video_packets"] for s in segments) - fps//30
        lengths = _counts if edited else None
        leading = [s["leading"] for s in segments] if edited else None
        mix.update(timeout_mix(output, fps, saved, pictures, packets, presentation=lengths))
        frames = saved * (48000 // fps)
        audio.update(independent=audio_end(separate, frames, trimmed=edited),
                     continuous=audio_end(continuous, frames))
        if cut:
            if mix["loss"] and set(mix["loss"]["inputs"]) != {cut}:
                # The union gap cannot identify which tone should be absent.
                # Validate the files and profile both routes before rejecting.
                mix["isolation_failure"] = dict(expected=cut, observed=sorted(mix["loss"]["inputs"]))
                return
            for mode, pcm in (("independent", separate), ("continuous", continuous)):
                try:
                    evidence = timeout_tones(pcm, frames, packets, mix["loss"], cut,
                                             presentation=lengths, leading=leading)
                except InterruptedToneMismatch as error:
                    # Defer rejection until the other decode and scheduler trace have been read.
                    evidence = error.evidence
                audio[mode]["interruption"] = evidence
            if edited:
                mix["decode_history"] = interruption_history(folder, segments, frames, continuous, mix["loss"], cut)

    decoded = inspect(folder, fps, saved, edited=edited, on_decode=verify_end)
    if edited:
        from retry_edits import presentation
        decoded["presented"] = presentation(output, decoded["edits"])
    elif "Linux AAC edits:" in output:
        raise ValueError("unexpected edited timeout")
    if not audio:
        raise ValueError("missing decoded audio at timeout")
    if decoded["segments"] != segments or decoded["pictures"] != saved:
        raise ValueError("incomplete queue timeout prefix")
    if cut:
        last = mix["loss"]["longest"]["files"][-1]
        overlap = 0 if edited or last["file"] == "00001.mp4" else max(0, min(last["frames"], 1024-last["start"]))
        notices = [line for line in output.splitlines() if line.startswith("AAC at input gap")]
        expected = (f'AAC at input gap  ·  The first packet of {last["file"]} overlaps {overlap} frames '
                    'of the longest input gap. Opening this file alone may change sound levels. '
                    'Compare with continuous playback.')
        if notices != ([expected] if overlap else []):
            raise ValueError("AAC gap notice disagrees with the presented audio")
        mix["restart_overlap"] = overlap
    state = snapshot or {}
    failed = [mode for mode, track in audio.items() if "mismatches" in track.get("interruption", {})]
    return dict(timeout=blocked, tone_failures=failed, recovered=phases.get("recovered"), pending=state.get("pending"),
                active_frame=state.get("active_frame"), active_ms=state.get("active_ms"), syncs=syncs,
                published_ms=duration, audio_end=audio, sync_overlap=overlap, mix=mix, **decoded)


def queue_recovery(output, frames):
    """Preserve the longest producer wait, including audio polls and coverage."""
    from linux_encoder import retry_phases

    phases = retry_phases(output, frames)
    summaries = [line for line in output.splitlines() if line.startswith("Encoder queue recovered")]
    if phases is None and not summaries:
        return None
    if not phases or "recovered" not in phases or len(summaries) != 1:
        raise ValueError("incomplete queue recovery")
    recovered = phases["recovered"]
    if not {"thread", "waits", "unread"} <= recovered.keys():
        raise ValueError("incomplete queue recovery trace")
    return dict(recovered, intervals=int(summaries[0].split()[4]))


def cut_frame(output, worker):
    """Pair finalization with its own worker stages, even when another frame peaks."""
    peak = rotation_peak(output, worker, ())
    rows = [line for line in output.splitlines() if line.startswith("MP4 cut frame")]
    if not peak or len(rows) != 1:
        raise ValueError("expected one MP4 cut and its frame")
    start, end, report = peak
    match = re.fullmatch(
        r"MP4 cut frame (\d{1,10}): queue (\d{1,20}) ns, video (\d{1,20}) ns, audio (\d{1,20}) ns, "
        r"output (\d{1,20}) ns, next queue (?:(\d{1,20}) ns|unavailable)", rows[0])
    if not match:
        raise ValueError("invalid MP4 cut frame")
    frame, queued, video, audio, mux, following = (int(x) if x is not None else None for x in match.groups())
    work = video + audio + mux
    residence = worker["residence"]
    if (report["frame"] != frame or work > end - start or report["total_ns"] > mux
            or (following is None) != (frame + 1 == worker["frames"])
            or max(queued, following or 0) > round(worker["max_queue_ms"] * 1e6) + 500
            or work > round(worker["slowest_ms"] * 1e6) + 500
            or queued + work > round(residence["peak_ms"] * 1e6) + 500):
        raise ValueError("inconsistent MP4 cut frame")

    def check(actual, expected):
        if any(abs(ns - round(ms * 1e6)) > 500 for ns, ms in zip(actual, expected, strict=True)):
            raise ValueError("MP4 cut disagrees with worker peak")

    if frame == worker["slowest_index"]:
        check((work, video, audio, mux),
              (worker["slowest_ms"], worker["video_ms"], worker["audio_ms"], worker["mux_ms"]))
    if frame == residence["index"]:
        stages = residence["stages_ms"]
        check((queued, work, queued + work, video, audio, mux),
              (residence["queue_ms"], residence["work_ms"], residence["peak_ms"],
               stages["video"], stages["audio"], stages["output"]))
    elif frame + 1 == residence["index"]:
        check((following,), (residence["queue_ms"],))
    return dict(report, queue_ns=queued, video_ns=video, audio_ns=audio, output_ns=mux,
                other_output_ns=mux - report["total_ns"], work_ns=work,
                residence_ns=queued + work, next_queue_ns=following)
