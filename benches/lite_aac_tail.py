"""Check both copied Lite tail ranges against the MP4s after two input failures."""
from audio_gaps import check_gap_publication, file_ranges
from media_probe import probe
from recording_content import LEAD_IN, SHORT, check_boundaries
from segment_tools import linux_tail_report


def copied_tails(folders, text, *, long_retry=False):
    parts = text.split("Lite finished first attempt.")
    if len(parts) != 2 or len(folders) != 2 or folders[0] == folders[1]:
        raise ValueError("expected two independent Lite recordings")
    reports = []
    for folder, part, count in zip(folders, parts, (1, 2 if long_retry else 1), strict=True):
        names = {f"{index:05d}.mp4" for index in range(1, count+1)}
        names.add(f"{count+1:05d}.partial.mp4")
        if {p.name for p in folder.iterdir() if p.is_file()} != names:
            raise ValueError("unexpected completed files or unfinished next file")
        packets = []
        for index in range(1, count+1):
            info = probe(folder / f"{index:05d}.mp4", "-count_packets", "-show_entries",
                         "stream=codec_name,nb_read_packets")
            tracks = info["streams"]
            if [t["codec_name"] for t in tracks] != ["h264", "aac"]:
                raise ValueError("expected video and audio tracks")
            video, audio = (int(t["nb_read_packets"]) for t in tracks)
            if video != 30:
                raise ValueError("expected one second of 720p30 video per completed file")
            packets.append(dict(video_packets=video, audio_packets=audio))
        check_boundaries(packets)
        counts = [p["audio_packets"] for p in packets]
        rows = [line.removeprefix("Lite copied ") for line in part.splitlines()
                if line.startswith("Lite copied Published AAC")]
        report = linux_tail_report(rows, dict(profile="720p30", interrupted=True, partial=True,
                                             frames=30*count, segments=count, audio_packets=sum(counts),
                                             audio_packets_by_file=counts))
        reports.append(report["reported_aac_tail"])
    return reports


def terminal_files(mix, tail, offsets, zeros):
    """Align pre-gain zero runs and final loss to the same published audio tracks."""
    from lite_retry_schedule import compare_zero_tail

    mixed = mix["coverage"]["mixed_frames"]
    frames = mix["ending_frames"]["microphone"]
    gap = mixed-frames
    restart = offsets["restart"]
    lengths = [tail["end"]] if restart is None else [restart+LEAD_IN, tail["end"]]
    saved = sum(lengths)-LEAD_IN-tail["frames"]
    if not 0 < gap < saved < mixed or mix["coverage"]["preroll_frames"]:
        raise ValueError("expected published terminal microphone loss")
    files = file_ranges(lengths, gap+LEAD_IN, saved-gap)
    last = files[-1]
    if last["file"] != tail["last_file"] or last["start"]+last["frames"] != tail["start"]:
        raise ValueError("terminal microphone gap must end at the AAC review boundary")
    check_gap_publication(mix.get("ending_publication", {}).get("microphone"), frames, files)

    # Weak windows use their starts relative to the gap. The zero-run
    # comparison takes distances from their exclusive ends to the gap.
    ends = {"microphone_"+side: [-delta-SHORT for delta in offsets[side]["before"]]
            for side in ("left", "right")}
    overlap = compare_zero_tail(gap, zeros, ends)
    positions = {side: file_ranges(lengths, gap+LEAD_IN-n, n) if n else []
                 for side, n in zeros.items()}
    return dict(microphone_files=files, zero_frames=zeros, zero_files=positions, zero_overlap=overlap)


def check_zero_location(part, positions):
    """These trials save the entire observed zero run before terminal loss."""
    rows = [line for line in part.splitlines() if line.startswith("Lite copied Pre-gap silence  ·  Microphone")]
    zeros = positions["zero_frames"]
    left, right = zeros["left"], zeros["right"]
    expected = []
    if abs(left-right) >= 480:
        side = "left" if left > right else "right"
        files = positions["zero_files"][side]
        first, last = files[0], files[-1]
        expected.append(f"Lite copied Pre-gap silence  ·  Microphone  ·  {side.title()}  ·  "
                        f"{zeros[side]} frames in published MP4s, 0 outside  ·  "
                        f"{first['file']} frame {first['start']} to {last['file']} "
                        f"frame {last['start']+last['frames']} (end excluded)")
    if rows != expected:
        raise ValueError("copied pre-gap silence disagrees with published microphone positions")
    return bool(rows)


def review_pair(folders, text, *, trace_loss=False):
    """Measure an interrupted single-file take followed by two complete MP4s."""
    from audio_gaps import interrupted_coverage
    from lite_retry_schedule import copied_zeros
    from pipewire_retry_recording import inspect

    tails = copied_tails(folders, text, long_retry=True)
    parts = text.split("Lite finished first attempt.")
    attempts = []
    for count, (folder, part, tail) in enumerate(zip(folders, parts, tails, strict=True), 1):
        mix = interrupted_coverage(part)
        mixed = mix["coverage"]["mixed_frames"]
        mic = mix["ending_frames"]["microphone"]
        # Exactly one black lead picture per take. The second file has none.
        saved = count*48000 - 1600
        start = mixed-mic
        if mix["coverage"]["preroll_frames"] or not 0 < start < saved < mixed:
            raise ValueError("expected terminal microphone loss in the published mix")
        decoded = inspect(folder, 30, mixed//1600, interrupted=True, lite_gap=start)
        if decoded["segments"] != count or decoded["pictures"]*1600 != saved:
            raise ValueError("unexpected published video coverage")
        positions = terminal_files(mix, tail, decoded["weak_offsets"], copied_zeros(part))
        positions["copied_zero_range"] = check_zero_location(part, positions)
        if trace_loss:
            from lite_loss_split import loss_split
            positions["loss_split"] = loss_split(part, mix, saved)
        attempts.append(dict(**positions, saved=saved, mixed=mixed, gap_start=start, saved_gap=saved-start,
                             system_loss=mix["missing"].get("System", 0),
                             other_mic_loss=mix["missing"]["Microphone"]-mic,
                             aac_tail=tail, decoded_weak=decoded["weak"], weak_offsets=decoded["weak_offsets"]))
    return attempts


def weak_offsets(audio, packets, saved, gap):
    """Compare weak 10 ms windows to terminal loss on the mix clock."""
    total = saved // SHORT
    if (not 0 < gap < saved or audio["windows"] != total or len(packets) not in (1, 2)
            or sum(packets) != (saved+LEAD_IN+1023)//1024 or min(packets) <= 0):
        raise ValueError("inconsistent terminal window coverage")
    restart = packets[0]*1024-LEAD_IN if len(packets) == 2 else None
    if restart is not None and not 0 < restart < saved:
        raise ValueError("second AAC track outside the saved mix")

    result = dict(restart=restart, inside=max(0, total-(gap+SHORT-1)//SHORT))
    for channel in ("left", "right"):
        indices = []
        for mode in ("continuous", "independent"):
            rows = audio[mode]["microphone"][channel]
            if any(type(i) is not int or not 0 <= i < total for i in rows) or rows != sorted(set(rows)):
                raise ValueError("invalid weak microphone windows")
            indices.append({i*SHORT for i in rows})
        continuous, independent = indices
        changed = continuous ^ independent
        # A cold decoder affects the first packet after a cut. Overlap
        # alone is not evidence of a capture failure or decoder artifact.
        overlap = [] if restart is None else sorted(
            i for i in changed if i < restart+1024 and i+SHORT > restart)
        result[channel] = dict(
            before=sorted(i-gap for i in continuous if i+SHORT <= gap),
            crossing=sorted(i-gap for i in continuous if i < gap < i+SHORT),
            inside=sum(i >= gap for i in continuous),
            independent_only=sorted(independent-continuous),
            continuous_only=sorted(continuous-independent),
            changed_at_restart=overlap)
    return result
