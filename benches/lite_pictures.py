"""Locate submitted picture repeats in the actual MP4s of one saved Lite take."""

import argparse
from fractions import Fraction
import json
from pathlib import Path
import re
import subprocess

from gst_trace import HARDWARE_TYPES
import linux_segments
from linux_encoder import finalization_report, verify_worker
import macos_segments
from segment_tools import read_report, source_pictures
from video_modes import MODES
import windows_segments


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
    # Older saved takes predate the shared MP4 timing row.
    timing = finalization_report(text)
    if timing:
        if not worker or not worker[-1].startswith("Slowest MP4 finalization: "):
            raise ValueError("Misplaced MP4 finalization timing")
        worker.pop()
    if platform != "Linux" and worker:
        raise ValueError("Unexpected Linux timing in a different platform report")

    verifier = {"Windows": windows_segments, "Linux": linux_segments, "macOS": macos_segments}[platform]
    result = verifier.verify(directory, seconds, profile=profile, check_seeks=check_seeks,
                             include_video_counts=True)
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
