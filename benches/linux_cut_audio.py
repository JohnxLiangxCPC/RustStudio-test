"""Join independently decoded tone windows to mixer positions during a short stop."""
from audio_gaps import file_ranges
from recording_content import LEAD_IN, SHORT, decoded_recovery, joined_aac
from recording_xruns import report

INPUTS = ("system", "microphone")


def window_map(row, losses):
    """Keep every weak window and the window containing the first restarted sample."""
    if not losses or losses["ranges"] is None:
        raise ValueError("complete input loss traces required")
    lengths = [n * 1024 for n in row["audio_packets_by_file"]]
    frames = row["captured_frames"] * 1600
    if (row["profile"] != "720p30" or len(lengths) not in (2, 3) or row["windows"] != frames // SHORT
            or not 0 <= sum(lengths) - LEAD_IN - frames < 1024):
        raise ValueError("expected two or three 720p30 AAC tracks covering the mix")
    if "edits" in row:
        lengths = [part["frames"] for part in row["edits"]]
        if (len(lengths) != len(row["audio_packets_by_file"]) or sum(lengths) != frames + LEAD_IN
                or lengths != [n * 1600 for n in row["video_frames_by_file"]]):
            raise ValueError("unexpected AAC presentation lengths")
    restarts = [sum(lengths[:i]) - LEAD_IN for i in range(1, len(lengths))]
    restart = restarts[-1]
    bins = {pos // SHORT * SHORT: [] for pos in restarts if 0 <= pos < row["windows"] * SHORT}
    for i, weak in enumerate(row["weak_bins"]):
        start = weak["start"]
        if (start < 0 or start % SHORT or start + SHORT > frames
                or weak["files"] != file_ranges(lengths, LEAD_IN + start, SHORT)):
            raise ValueError("inconsistent weak window on the AAC timeline")
        bins.setdefault(start, []).append(i)

    totals = dict(system=0, microphone=0, both=0)
    previous = 0
    for span in losses["ranges"]:
        start, size = span["start"], span["frames"]
        owners = [name for name in INPUTS if name in span]
        if not owners or start < previous or size <= 0 or start + size > frames:
            raise ValueError("invalid or overlapping mix spans")
        previous = start + size
        for name in owners:
            totals[name] += size
        if len(owners) == 2:
            totals["both"] += size
    if totals != row["reported_missing_frames"]:
        raise ValueError("traced losses disagree with both mix totals")

    windows = []
    for start, weak in sorted(bins.items()):
        missing = dict(system=0, microphone=0, both=0)
        parts = []
        for i, span in enumerate(losses["ranges"]):
            left = max(start, span["start"])
            end = min(start + SHORT, span["start"] + span["frames"])
            if left >= end:
                continue
            parts.append(dict(range_index=i, frames=end - left))
            for name in INPUTS:
                if name in span:
                    missing[name] += end - left
            if all(name in span for name in INPUTS):
                missing["both"] += end - left
        windows.append(dict(start=start, from_restart=start - restart, weak_indices=weak,
                            missing=missing, parts=parts))
    ranges = [dict(span, files=file_ranges(lengths, LEAD_IN + span["start"], span["frames"]))
              for span in losses["ranges"]]
    return dict(restart=restart, restarts=restarts, ranges=ranges, windows=windows)


def counter_groups(source):
    """Count each rise once. Edges own transitions (before, after] on the driver clock."""
    timeline = source["counter_timeline"]
    spans = timeline["spans"]
    groups = dict(inside=0, following=0, elsewhere=0, unresolved=0)
    following = {span[1] + 1 for span in spans if span is not None}
    for item in timeline["changes"]:
        if item["gaps"] is None:
            key = "unresolved"
        elif item["gaps"]:
            key = "inside"
        elif None in spans:
            key = "unresolved"
        elif item["end"] in following:
            key = "following"
        else:
            key = "elsewhere"
        groups[key] += item["delta"]
    if sum(groups.values()) != source["xruns"]:
        raise ValueError("unaccounted counter changes")
    return groups


def recovery_windows(row, audio, pcm):
    """Check five intact 10 ms bins from each union gap end, stopping at the next loss."""
    frames = row["captured_frames"] * 1600
    runs = []
    for span in audio["ranges"]:
        start = span["start"]
        if runs and runs[-1][1] == start:
            runs[-1][1] += span["frames"]
        else:
            runs.append([start, start + span["frames"]])
    result = []
    for i, (start, end) in enumerate(runs):
        limit = runs[i + 1][0] if i + 1 < len(runs) else frames
        window = dict(start=start, end=end, available=limit - end, from_restart=end - audio["restart"])
        for mode in ("independent", "continuous"):
            check = decoded_recovery(pcm[mode], end, limit, row["audio_packets_by_file"])
            if "edits" in row and check["delay"]["both"] is not None:
                lengths = [part["frames"] for part in row["edits"]]
                check["files"] = file_ranges(lengths, LEAD_IN + end + check["delay"]["both"], 5 * SHORT)
            window[mode] = check
        if limit - end >= SHORT:
            left = 2 * (LEAD_IN + end)
            window["peak_difference"] = [
                max(abs(pcm["independent"][j] - pcm["continuous"][j])
                    for j in range(left + side, left + 2 * SHORT, 2))
                for side in (0, 1)]
        result.append(window)
    return result


def correlate(row, text, records, pcm, *, allow_prefix=False):
    # Counter changes retain their own driver clock. A window may overlap
    # several ranges belonging to the same gap. Never sum counters per window.
    from linux_cut_dispatch import delivery_details
    from recording_xrun_windows import raw_wait_coverage

    traces = report(text, records, allow_prefix=allow_prefix)
    result = window_map(row, traces["mix_loss"])
    result["recovery"] = recovery_windows(row, result, pcm)
    for name in INPUTS:
        source = traces[name]
        result[name] = {key: source[key] for key in ("cycles", "xruns", "gaps", "wake_stats",
                                                     "counter_timeline")}
        # Even one unrecorded jump can overlap an earlier mix position after
        # a clock reset. Preserve the measured waits, withhold attribution.
        omitted = source.get("omitted_gaps", 0)
        if omitted:
            result[name]["omitted_gaps"] = omitted
        if coverage := raw_wait_coverage(text, name, source["gaps"], omitted):
            result[name]["raw_gap_waits"] = coverage
        result[name]["counter_groups"] = None if omitted else counter_groups(source)
        ranges = None if omitted else result["ranges"]
        result[name]["deliveries"] = delivery_details(text, name, source["gaps"], ranges)
    return result


def compare_history(row, pcm, decode):
    """Change only decoder history, never the AAC packets or the mix positions."""
    from pipewire_retry_recording import replay_cuts

    counts = row["audio_packets_by_file"]
    frames = row["captured_frames"] * 1600
    audio = row["audio_trace"]
    reference = pcm["continuous"]
    edited = "edits" in row
    prefix = sum(e["frames"] for e in row["edits"][:-1]) if edited else sum(counts[:-1]) * 1024
    if len(counts) not in (2, 3) or audio["restart"] != prefix - LEAD_IN:
        raise ValueError("unexpected AAC restart position")
    if decode(0, sum(counts)) != reference:
        raise ValueError("packet replay disagrees with continuous audio")
    trials = []
    for history in range(4):
        replay, cuts = replay_cuts(counts, frames, history, reference, decode)
        if not edited and history == 0 and replay != pcm["independent"]:
            raise ValueError("zero history disagrees with the independent MP4 decode")
        if history == 3 and any(max(c["first_peak"], c["rest_peak"] or 0) > .001 for c in cuts):
            raise ValueError("three AAC history packets exceeded the edited playback tolerance")
        recovery = recovery_windows(row, audio, dict(independent=replay, continuous=reference))
        checks = []
        for original, now in zip(audio["recovery"], recovery, strict=True):
            if (original["end"] != now["end"] or original["continuous"] != now["continuous"]
                    or not edited and history == 0 and original != now):
                raise ValueError("changed reference recovery during AAC replay")
            checks.append(dict(end=now["end"], peak=now.get("peak_difference"),
                               delay=now["independent"]["delay"]))
        trials.append(dict(history=history, cut=cuts[-1], cuts=cuts, recovery=checks))
    return trials


def replay_history(folder, row, pcm):
    import hashlib
    from aac_adts import packet_offsets
    from pipewire_retry_recording import decode_packets

    segments = [dict(audio_packets=n) for n in row["audio_packets_by_file"]]
    with joined_aac(folder, segments, edited="edits" in row) as stream:
        offsets = list(packet_offsets(stream, sum(row["audio_packets_by_file"])))
        offsets.append(stream.tell())
        stream.seek(0)
        digest = hashlib.sha256(stream.read()).hexdigest()

        def decode(start, end):
            return decode_packets(stream, offsets, start, end)

        data = dict(adts_sha256=digest, trials=compare_history(row, pcm, decode))
        if "edits" in row:
            data["presentations"] = [verify_presentation(row, pcm, decode, index=i) for i in range(1, len(segments))]
            data["presentation"] = data["presentations"][-1]
        return data


def verify_presentation(row, pcm, decode, *, index=1):
    """Decode only the physical packets of a successor MP4, including its carried tail."""
    from retry_edits import compare_segments

    counts = row["audio_packets_by_file"]
    edits = row["edits"]
    if len(edits) != len(counts) or not 1 <= index < len(counts):
        raise ValueError("invalid AAC successor")
    packets = sum(counts[:index])
    offset = sum(e["frames"] for e in edits[:index])
    carried = edits[index - 1]["padding"]
    part = edits[index]
    leading, padding, length = part["leading"], part["padding"], part["frames"]
    if (offset + carried != packets * 1024 or edits[0]["leading"]
            or not 0 <= carried < 1024 or leading != 3072 - carried
            or not 0 <= padding < 1024 or leading + length + padding != (3 + counts[index]) * 1024):
        raise ValueError("invalid physical AAC presentation")
    raw = decode(packets - 3, packets + counts[index])
    if len(raw) != 2048 * (counts[index] + 3):
        raise ValueError("incomplete successor AAC decode")
    audible = raw[2 * leading:2 * (leading + length)]
    actual = pcm["independent"][2 * offset:2 * (offset + length)]
    check, = compare_segments(actual, audible, [length])
    return dict(leading=leading, padding=padding, frames=length,
                carried=carried, peak=check["peak"], first_peak=check["first_peak"])
