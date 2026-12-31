"""Locate submitted picture repeats in the actual MP4s of one saved Lite take."""

from fractions import Fraction
import re

from gst_trace import HARDWARE_TYPES
import linux_segments
import windows_segments
import macos_segments
from linux_encoder import finalization_report, verify_worker
from rotation_timing import file_sync_timings
from segment_tools import linux_edit_report, read_report, source_pictures
from video_modes import MODES


ENCODERS = {
    "Microsoft H.264 (software) + AAC": "Windows",
    "VideoToolbox (hardware) + Apple AAC": "macOS",
    "VideoToolbox (software) + Apple AAC": "macOS",
    "OpenH264 (software) + VisualOn AAC": "Linux",
    **{f"{factory} (hardware) + VisualOn AAC": "Linux" for factory in HARDWARE_TYPES},
}


def verify(directory, text, seconds=300, *, check_seeks=False):
    lines = text.splitlines()
    if len(lines) < 3 or not lines[1].startswith("Source pictures: "):
        raise ValueError("Expected one saved Lite encoder report with source picture counts")
    header = lines[0].split("  ·  ")
    if len(header) != 3 or header[0] != "Saved take" or header[2] not in ENCODERS:
        raise ValueError("Expected a saved Lite take with a recognized encoder")
    profile, encoder = header[1:]
    platform = ENCODERS[encoder]
    if profile not in MODES or (platform != "Linux" and MODES[profile].fps != 30):
        raise ValueError("Unknown Lite recording mode for this encoder")
    fps = MODES[profile].fps
    skips = re.fullmatch(r"Preview updates skipped  ·  ([0-9]{1,10}) for encoder backlog "
                         r"\(([0-9]{1,10}) early\), ([0-9]{1,10}) for deadlines", lines[-1])
    if not skips or sum(line.startswith("Saved take") for line in lines) != 1:
        raise ValueError("Incomplete or combined Lite reports")
    backlog, early, deadlines = map(int, skips.groups())
    worker = lines[2:-1]
    if worker and worker[0].startswith("Picture cadence"):
        worker.pop(0)  # Validated against submitted pictures below.
    edited = platform == "Linux" and bool(worker) and worker[-1].startswith("Linux AAC edits:")
    if edited:
        worker.pop()
    # Older saved takes predate the shared MP4 timing row.
    timing = finalization_report(text)
    if timing:
        if not worker or not worker[-1].startswith("Slowest MP4 finalization: "):
            raise ValueError("Misplaced MP4 finalization timing")
        worker.pop()
    syncs = [line for line in worker if line.startswith("MP4 sync during")]
    if syncs:
        if platform != "Linux" or not timing or worker[-len(syncs):] != syncs:
            raise ValueError("Misplaced MP4 sync timing")
        del worker[-len(syncs):]
    if platform != "Linux" and worker:
        raise ValueError("Unexpected Linux timing in a different platform report")

    verifier = {"Windows": windows_segments, "Linux": linux_segments, "macOS": macos_segments}[platform]
    result = verifier.verify(directory, seconds, profile=profile, check_seeks=check_seeks,
                             include_video_counts=True, **({"aac_edits": True} if edited else {}))
    pictures = source_pictures(text, result, platform=platform, lite=True)["reported_source_pictures"]
    frames = pictures["submitted"]
    # At most one skip per 10 Hz opportunity starting at frame zero.
    # The macOS preview has a deadline guard but no backlog guard.
    if (early > backlog or (platform == "macOS" and backlog)
            or backlog + deadlines > 1 + (frames - 1) // (fps // 10)):
        raise ValueError("Impossible preview skip counts")
    evidence = dict(platform=platform, profile=profile, encoder=encoder, segments=result["segments"],
                    reported_source_pictures=pictures,
                    preview_skips=dict(backlog=backlog, early=early, deadlines=deadlines))
    if timing:
        if timing["segment"] > result["segments"]:
            raise ValueError("Finalization refers to a missing MP4")
        evidence["finalization"] = timing
    if platform == "Linux":
        if worker and worker[0].startswith("Encoder queue recovered"):
            summary = re.fullmatch(
                r"Encoder queue recovered on ([1-9]\d{0,9}) intervals, longest retry (\d{1,3}\.\d{3}) ms",
                worker.pop(0))
            if not summary or int(summary[1]) > frames - 12 or float(summary[2]) > 100:
                raise ValueError("Invalid encoder queue recovery")
            evidence["queue_recovery"] = dict(intervals=int(summary[1]), longest_ms=float(summary[2]))
        if syncs:
            evidence["syncs"] = file_sync_timings(text, result["segments"], timing)
        if edited:
            evidence.update(linux_edit_report(text, result))
        codec = encoder.split()[0]
        expected = ["Encoder worker: ", "Encoder residence: ", "Encoder p95 upper bounds: "]
        if frames >= 12:
            expected.append("Encoder windows: ")
            if codec == "OpenH264":
                expected.append("OpenH264 window ")
        expected.append(codec + " on frame ")
        if frames >= 12 and codec == "OpenH264" and worker and worker[-1].startswith("OpenH264 runnable wait: "):
            if len(worker) >= 2 and worker[-2].startswith("Residence stages: "):
                expected.append("Residence stages: ")
            expected.append("OpenH264 runnable wait: ")
        if len(worker) != len(expected) or any(not line.startswith(prefix) for line, prefix in zip(worker, expected)):
            raise ValueError("Incomplete or mismatched Lite encoder timing")
        hardware = None if codec == "OpenH264" else codec
        evidence["encoder_timing"] = verify_worker("\n".join(worker), Fraction(frames, fps),
                                                  hardware, fps=fps, allow_missing_probe=True)
    if check_seeks:
        evidence["verified_seeks"] = result["verified_seeks"]
    return evidence
