"""Check both copied Lite tail ranges against the MP4s after two input failures."""
from media_probe import probe
from recording_content import check_boundaries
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


def review_pair(folders, text):
    """Measure an interrupted single-file take followed by two complete MP4s."""
    from audio_gaps import interrupted_coverage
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
        decoded = inspect(folder, 30, mixed//1600, interrupted=True)
        if decoded["segments"] != count or decoded["pictures"]*1600 != saved:
            raise ValueError("unexpected published video coverage")
        attempts.append(dict(saved=saved, mixed=mixed, gap_start=start, saved_gap=saved-start,
                             system_loss=mix["missing"].get("System", 0),
                             other_mic_loss=mix["missing"]["Microphone"]-mic,
                             aac_tail=tail, decoded_weak=decoded["weak"]))
    return attempts
