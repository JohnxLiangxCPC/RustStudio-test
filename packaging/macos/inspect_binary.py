"""Inspect the Apple Silicon binary before signing and after ZIP extraction."""

import re
import struct
import subprocess


def check_header(header):
    # mach_header_64, CPU_TYPE_ARM64, MH_EXECUTE. Reject fat wrappers and
    # object files even if the build tool reported an arm64 target.
    if len(header) != 32:
        raise ValueError("Truncated Mach-O header")
    magic, cpu, _, kind = struct.unpack_from("<IIII", header)
    if (magic, cpu, kind) != (0xFEEDFACF, 0x0100000C, 2):
        raise ValueError("Expected a thin arm64 Mach-O executable")


def check_dependencies(report):
    paths = []
    for line in report.splitlines()[1:]:
        path, suffix, _ = line.strip().partition(" (compatibility version ")
        if (not suffix or not path.startswith(("/System/Library/Frameworks/", "/usr/lib/"))
                or ".." in path.split("/")):
            raise ValueError(f"Unexpected runtime dependency: {line.strip()}")
        paths.append(path)
    for name in ("AppKit", "ScreenCaptureKit", "VideoToolbox", "AudioToolbox"):
        if not any(f"/{name}.framework/" in path for path in paths):
            raise ValueError(f"Missing expected recording framework: {name}")
    return sorted(paths)


def check_target(report, minimum):
    if (not re.search(r"^\s*platform\s+MACOS\s*$", report, re.M)
            or not re.search(rf"^\s*minos\s+{re.escape(minimum)}(?:\.0)?\s*$", report, re.M)):
        raise ValueError(f"Expected macOS {minimum} deployment target")


def verify(binary, minimum):
    with binary.open("rb") as handle:
        check_header(handle.read(32))
    check_target(subprocess.check_output(
        ["/usr/bin/xcrun", "vtool", "-show-build", binary], text=True), minimum)
    return check_dependencies(subprocess.check_output(
        ["/usr/bin/xcrun", "otool", "-L", binary], text=True))
