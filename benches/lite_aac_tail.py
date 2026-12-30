"""Check both copied Lite tail ranges against the MP4s after two input failures."""
from media_probe import probe
from segment_tools import linux_tail_report


def copied_tails(folders, text):
    parts = text.split("Lite finished first attempt.")
    if len(parts) != 2 or len(folders) != 2 or folders[0] == folders[1]:
        raise ValueError("expected two independent Lite recordings")
    reports = []
    for folder, part in zip(folders, parts, strict=True):
        if not (folder / "00002.partial.mp4").is_file():
            raise ValueError("expected an unfinished second file")
        info = probe(folder / "00001.mp4", "-count_packets", "-show_entries", "stream=codec_name,nb_read_packets")
        tracks = info["streams"]
        if [t["codec_name"] for t in tracks] != ["h264", "aac"]:
            raise ValueError("expected video and audio tracks")
        video, audio = (int(t["nb_read_packets"]) for t in tracks)
        if video != 30:
            raise ValueError("expected one second of 720p30 video including lead")
        rows = [line.removeprefix("Lite copied ") for line in part.splitlines()
                if line.startswith("Lite copied Published AAC")]
        report = linux_tail_report(rows, dict(profile="720p30", interrupted=True, partial=True,
                                             frames=video, segments=1, audio_packets=audio,
                                             audio_packets_by_file=[audio]))
        reports.append(report["reported_aac_tail"])
    return reports
