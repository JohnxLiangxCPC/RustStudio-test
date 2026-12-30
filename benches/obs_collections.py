"""Subset for the native group and input switch checks."""
import argparse

from hashlib import sha256

import json

from pathlib import Path

import stat

import subprocess

import sys

import tempfile

MAX_BYTES = 1024 * 1024

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "obs-native"

CASES = {
    "linux-30.2.3.json": (
        "legacy", "5b436da04fd6329ced9b27cc958ba6129659531794d1cabd2801ebcda790313c"
    ),
    "linux-31.0.3-absolute.json": (
        "absolute", "83b79e14dfa8e25344afed5235cc0336abf9fc575f81d1a881009843031abeae"
    ),
    "linux-31.0.3-relative.json": (
        "relative", "8d354bd3566317b7b9d5b93576edc7e9cb1f629222266888f07f511aca7b5a3f"
    ),
    "macos-30.2.3.json": (
        "legacy", "a1cd4f7790baa8495ee413ed460091a10621679b4d66d6cd934eae19378a04da"
    ),
    "macos-31.0.3.json": (
        "absolute", "d26941ed091c4330d656dfa155910bcfeab7808678194ab35e28ad412187f23f"
    ),
    "windows-30.2.3.json": (
        "legacy", "6bf36df1379277049049959c2137d9ed6dbe32ea87d91248dd0ae087e5779aca"
    ),
    "windows-31.0.3.json": (
        "absolute", "594680516f0f68b2ec5e7b113b1b011a815e2143d4e749317cb5c496dde56156"
    ),
}

DEVICE_CASES = {
    "audio-linux-30.2.3.json": (
        "audio", "legacy", "07be07769139b7b32631e65fca31fb8c51f66788f20a4f548a5480c3f9934ff2"
    ),
    "audio-linux-31.0.3.json": (
        "audio", "absolute", "f5fd69e950b44e62db73c01ca608a25236ae800454a85c292486884aadf8d910"
    ),
    "video-linux-30.2.3.json": (
        "video", "legacy", "0841094350615c779014498e8b627560a4cd5a1a5eaa365e86623f47e0e09636"
    ),
    "video-linux-31.0.3.json": (
        "video", "absolute", "04eb2964a38c75da659f8b08c4f41a6976c5dc9873fa62c12e55899b7fe3b65f"
    ),
}

GLOBAL_AUDIO = "source[5] Global System gain=0.75 muted=false"

DISPLAY = "source[1] Display cursor=false"

PLACEMENTS = {'layers': {0: [(2, 0, False, False), (3, 0, True, True)], 3: [(1, 1, True, False)]}, 'audio': {0: [(3, 1, False, False), (4, 1, True, True)], 1: [(4, 2, True, False)], 2: [(3, 0, True, False)], 3: [(4, 0, True, False)]}, 'video': {0: [(3, 1, False, False), (4, 1, True, True)], 1: [(3, 0, True, True)], 2: [(4, 2, True, False)], 3: [(4, 0, True, False)]}}

VISIBLE_PATHS = {
    ("layers", 0): "1", ("audio", 0): "0", ("video", 0): "0", ("audio", 5): "",
    ("media", 0): "0",
}

INVENTORIES = {
    "audio": (("source[0] Scene Microphone gain=0.25 muted=true",
               "source[1] Scene System gain=1.5 muted=false", GLOBAL_AUDIO), (GLOBAL_AUDIO,)),
    "video": (("source[0] Camera", DISPLAY, "source[2] Window cursor=true"), (DISPLAY,)),
}

class CheckFailure(ValueError):
    """Only fixed diagnostic text may appear in this exception."""

def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise CheckFailure("duplicate JSON field")
    return fields

def expected_summary(mode, known):
    reasons = {
        "FadeToBlack": 1, "InactiveFilter": 1, "NestedGroup": 1,
        "SceneStructure": 2, "SolidColor": 1, "UnlistedTransition": 3,
        "VisibilityTransition": 1,
    }
    if not known:
        reasons["UnknownCanvas"] = 1
    return {
        "schema": 1, "format": mode, "canvas_known": known,
        "scenes": 2, "groups": 1, "sources": 4, "global_audio_slots": 0,
        "multi_scene_sources": 1, "layers": 3, "hidden": 1, "locked": 1,
        "unresolved": 0, "group_backups": 1,
        "findings": {"converted": 3, "reassign": 3 if known else 4,
                     "approximate": 1, "unsupported": 3},
        "reasons": reasons,
    }

def fingerprint(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise CheckFailure("expected a local regular file")
    if info.st_size > MAX_BYTES:
        raise CheckFailure("collection too large")
    with path.open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise CheckFailure("collection too large")
    return sha256(data).hexdigest()

def run_checked(cli, path, digest, command, *flags):
    def verify():
        if fingerprint(path) != digest:
            raise CheckFailure("native save missing or SHA-256 mismatch")

    verify()
    try:
        result = subprocess.run(
            [cli, command, path, *flags],
            capture_output=True, timeout=15, check=False,
        )
    finally:
        verify()
    return result

def inspect(cli, path, digest, *flags):
    result = run_checked(cli, path, digest, "inspect-obs", *flags)
    if result.returncode or result.stderr:
        raise CheckFailure("unexpected exit status or stderr")
    return result.stdout.decode("utf-8").replace("\r\n", "\n")

def check_json(result, expected, failure="summary mismatch"):
    # Compare canonical JSON, including types, without echoing discrepancies.
    parsed = json.loads(result, object_pairs_hook=unique_fields)
    if (len(result.splitlines()) != 1
            or json.dumps(parsed, sort_keys=True) != json.dumps(expected, sort_keys=True)):
        raise CheckFailure(failure)

def check_placements(cli, path, digest, kind, sources):
    for source in sources:
        index = source["source"]
        scenes = ",".join(str(a) if a == b else f"{a}-{b}" for a, b in source["scene_ranges"])
        visible = VISIBLE_PATHS.get((kind, index), scenes)
        global_audio = (kind, index) == ("audio", 5)
        placements = PLACEMENTS[kind].get(index, [])
        lines = [
            f"source[{index}] scenes=[{scenes}] visible_paths=[{visible}] "
            f"global_audio={str(global_audio).lower()} placements={len(placements)}"
        ]
        for container, item, shown, locked in placements:
            lines.append(f"  source[{container}] item[{item}] "
                         f"visible={str(shown).lower()} locked={str(locked).lower()}")
        if inspect(cli, path, digest, "--source-uses", str(index)) != "\n".join(lines) + "\n":
            raise CheckFailure("source placement mismatch")

def check_exports(cli, path, digest, kind):
    flags = ("--canvas", "1280x720")
    reference = FIXTURES / "expected" / f"{kind}.json"
    expected = json.loads(reference.read_bytes(), object_pairs_hook=unique_fields)
    report = inspect(cli, path, digest, "--repairs-json", *flags)
    check_json(report, expected, "structured repair report mismatch")
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "repairs.json"
        if inspect(cli, path, digest, "--save-repairs", output, *flags):
            raise CheckFailure("unexpected output while saving repairs")
        if (list(output.parent.iterdir()) != [output]
                or fingerprint(output) != sha256(report.encode("utf-8")).hexdigest()):
            raise CheckFailure("saved repair report mismatch")
    check_placements(cli, path, digest, kind, expected["sources"])
    return expected

def check_switches(cli, path, digest, kind):
    """Both directions must preserve source order, identity and global audio."""
    # Each controlled device collection has a three-input teaching scene
    # and a break containing only its shared display or global playback.
    # The group fixture contains no capture sources in either direction.
    teaching, shared = ((), ()) if kind == "layers" else INVENTORIES[kind]
    for start, end, change in [(0, 1, "leaving"), (1, 0, "entering")]:
        lines = [f"scene[{start}] -> scene[{end}] recognized_inputs={len(teaching)} unbound"]
        for entry in teaching:
            membership = "shared" if entry in shared else change
            lines.append(f"{membership} {entry}")
        lines.append("Check unresolved sources and effects with --repairs before binding.")
        report = inspect(cli, path, digest, "--scene-switch", str(start), str(end))
        if report != "\n".join(lines) + "\n":
            raise CheckFailure("scene switch inventory mismatch")

def check_case(cli, path, mode, digest):
    for flags in [(), ("--canvas", "1280x720")]:
        known = bool(flags) or mode == "relative"
        result = inspect(cli, path, digest, "--summary-json", *flags)
        check_json(result, expected_summary(mode, known))
    repairs = inspect(cli, path, digest, "--repairs", "--canvas", "1280x720")
    if repairs != (FIXTURES / "expected-repairs.txt").read_text(encoding="utf-8"):
        raise CheckFailure("repair report mismatch")
    check_exports(cli, path, digest, "layers")
    check_switches(cli, path, digest, "layers")

def check_inputs(cli, path, kind, mode, digest):
    for position, entries in enumerate(INVENTORIES[kind]):
        for channel in ("audio", "video"):
            selected = entries if channel == kind else ()
            report = inspect(cli, path, digest, f"--scene-{channel}", str(position))
            expected = "\n".join([
                f"scene[{position}] recognized_{channel}={len(selected)} unbound",
                *selected,
                "Check unresolved sources and effects with --repairs before binding.",
                "",
            ])
            if report != expected:
                raise CheckFailure("scene input inventory mismatch")
    audio = kind == "audio"
    reasons = {"LocalDevice": 3, "SceneStructure": 2, "UnlistedTransition": 1}
    if audio:
        reasons["SolidColor"] = 1
    check_json(inspect(cli, path, digest, "--summary-json", "--canvas", "1280x720"), {
        "schema": 1, "format": mode, "canvas_known": True, "scenes": 2, "groups": 0,
        "sources": 6 if audio else 5, "global_audio_slots": 1 if audio else 0,
        "multi_scene_sources": 4 if audio else 3, "layers": 5, "hidden": 1,
        "locked": 1 if audio else 2, "unresolved": 0, "group_backups": 0,
        "findings": {"converted": 3 if audio else 2, "reassign": 4,
                     "approximate": 0, "unsupported": 0},
        "reasons": reasons,
    })
    check_exports(cli, path, digest, kind)
    check_switches(cli, path, digest, kind)
