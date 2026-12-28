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
    versions = {}
    for line in report.splitlines()[1:]:
        match = re.fullmatch(
            r"(.+) \(compatibility version (\d+\.\d+\.\d+), current version (\d+\.\d+\.\d+)"
            r"(?:, (?:weak|reexport|upward|lazy))?\)", line.strip())
        if not match:
            raise ValueError(f"Invalid linked library versions: {line.strip()}")
        path, compatibility, current = match.groups()
        if (not path.startswith(("/System/Library/Frameworks/", "/usr/lib/"))
                or ".." in path.split("/") or path in versions):
            raise ValueError(f"Unexpected runtime dependency: {path}")
        versions[path] = dict(compatibility=compatibility, current=current)
    for name in ("AppKit", "ScreenCaptureKit", "VideoToolbox", "AudioToolbox"):
        if not any(f"/{name}.framework/" in path for path in versions):
            raise ValueError(f"Missing expected recording framework: {name}")
    return dict(sorted(versions.items()))


def check_target(report, minimum):
    # A thin macOS executable should have one build record. Do not combine
    # a platform from one load command with a minimum or SDK from another.
    records = re.split(r"(?m)^[ \t]*Load command \d+[ \t]*$", report)[1:]
    if len(records) != 1 or not re.search(r"(?m)^\s*cmd\s+LC_BUILD_VERSION\s*$", records[0]):
        raise ValueError("Expected one Mach-O build version")
    fields = {}
    for line in records[0].splitlines():
        parts = line.split()
        if parts and parts[0] in ("platform", "minos", "sdk"):
            if len(parts) != 2 or parts[0] in fields:
                raise ValueError("Ambiguous Mach-O build version")
            fields[parts[0]] = parts[1]
    if fields.get("platform") != "MACOS" or fields.get("minos") not in (minimum, minimum + ".0"):
        raise ValueError(f"Expected macOS {minimum} deployment target")
    sdk = fields.get("sdk", "")
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", sdk):
        raise ValueError("Missing or invalid macOS SDK version")
    return sdk


def verify(binary, minimum):
    with binary.open("rb") as handle:
        check_header(handle.read(32))
    sdk = check_target(subprocess.check_output(
        ["/usr/bin/xcrun", "vtool", "-show-build", binary], text=True), minimum)
    libraries = check_dependencies(subprocess.check_output(
        ["/usr/bin/xcrun", "otool", "-L", binary], text=True))
    return dict(sdk=sdk, deployment=minimum, linked_versions=libraries)
