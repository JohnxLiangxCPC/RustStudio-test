"""Prepare and summarize five anonymous first-use observations of one Lite build."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess

BUILD = re.compile(r"RustStudio Lite [0-9]+\.[0-9]+\.[0-9]+ "
                   r"\((?:linux x86_64|macos aarch64|windows x86_64)\) recording=enabled")
COUNTS = ("actions", "picker_steps", "picker_ms", "permission_steps", "permission_ms")


def prepare(binary):
    binary = binary.resolve(strict=True)
    version = subprocess.check_output([binary, "--version"], timeout=10, text=True)
    if not BUILD.fullmatch(version.removesuffix("\n")):
        raise ValueError("expected a recording-enabled Lite package for a P0 target")
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    rows = []
    for slot in range(1, 6):
        rows.append(dict(slot=slot, first_use=None, assisted=None, audible=None, found_file=None,
                         first=dict.fromkeys(("elapsed_ms", *COUNTS)),
                         repeat=dict.fromkeys(COUNTS)))
    return dict(build=version.removesuffix("\n"), binary_sha256=digest, observations=rows)


def check_fields(value, expected):
    if type(value) is not dict or value.keys() != set(expected):
        raise ValueError("missing or unexpected worksheet fields")


def check_steps(steps, first):
    check_fields(steps, ("elapsed_ms", *COUNTS) if first else COUNTS)
    if any(type(n) is not int or n < 0 for n in steps.values()):
        raise ValueError("expected nonnegative integer counts and milliseconds")
    for prefix in ("picker", "permission"):
        if bool(steps[prefix + "_steps"]) != bool(steps[prefix + "_ms"]):
            raise ValueError("system steps and their durations must be recorded together")
    if first and (not steps["elapsed_ms"]
                  or steps["picker_ms"] + steps["permission_ms"] > steps["elapsed_ms"]):
        raise ValueError("include system dialogs in the full elapsed time")
    if not first and not steps["actions"]:
        raise ValueError("a completed repeat requires an action")


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate worksheet field")
    return obj


def summarize(sheet):
    check_fields(sheet, ("build", "binary_sha256", "observations"))
    if (type(sheet["build"]) is not str or not BUILD.fullmatch(sheet["build"])
            or type(sheet["binary_sha256"]) is not str
            or not re.fullmatch("[0-9a-f]{64}", sheet["binary_sha256"])):
        raise ValueError("invalid Lite build identity")
    rows = sheet["observations"]
    if type(rows) is not list or len(rows) != 5:
        raise ValueError("expected five observations")
    slots = set()
    success = []
    first_counts, repeat_counts = [], []
    completed = 0
    for row in rows:
        check_fields(row, ("slot", "first_use", "assisted", "audible", "found_file", "first", "repeat"))
        slot = row["slot"]
        if type(slot) is not int or not 1 <= slot <= 5 or slot in slots:
            raise ValueError("expected distinct anonymous slots 1 through 5")
        slots.add(slot)
        if row["first_use"] is not True:
            raise ValueError(f"slot {slot} must be a first-time user")
        if any(type(row[key]) is not bool for key in ("assisted", "audible", "found_file")):
            raise ValueError(f"slot {slot} needs explicit task outcomes")
        first = row["first"]
        check_steps(first, True)
        if row["audible"] or row["found_file"] or row["repeat"] is not None:
            if not first["actions"]:
                raise ValueError("recording requires at least one action")
        first_counts.append(first["actions"])
        if row["audible"] and row["found_file"]:
            completed += 1
            if not row["assisted"] and first["elapsed_ms"] <= 60_000:
                success.append(slot)
        if row["repeat"] is not None:
            check_steps(row["repeat"], False)
            repeat_counts.append(row["repeat"]["actions"])
    return dict(build=sheet["build"], binary_sha256=sheet["binary_sha256"],
                observed=len(rows), unassisted_within_60s=sorted(success),
                four_of_five=len(success) >= 4,
                completed_audible_first_and_found=completed,
                first_actions_max=max(first_counts),
                first_over_three=sum(n > 3 for n in first_counts),
                repeats_observed=len(repeat_counts),
                repeat_over_one=sum(n > 1 for n in repeat_counts))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", type=Path, metavar="TRUSTED_LITE",
                      help="run a trusted Lite executable with --version and print a blank worksheet")
    mode.add_argument("--report", type=Path, metavar="WORKSHEET",
                      help="summarize a completed JSON worksheet without launching Lite")
    args = parser.parse_args()
    try:
        if args.prepare:
            result = prepare(args.prepare)
        else:
            result = summarize(json.loads(args.report.read_bytes(), object_pairs_hook=unique_fields))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
