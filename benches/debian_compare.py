"""Compare download and installed-file bytes for two builds on one Debian baseline."""

import argparse
import json
from pathlib import Path
import re

from debian_installed import LITE, targets
from debian_size import DOWNLOAD_LIMIT


def size(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected non-negative integer bytes")
    return value


def digest(value):
    if not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("missing SHA-256")
    return value


def totals(report):
    expected = targets(report)
    installed = report["installed"]
    rows = installed["packages"]
    if rows.keys() != expected.keys():
        raise ValueError("installed files do not match APT plan")
    digest(report["archive_sha256"])
    for package in expected.keys() - {LITE}:
        item = report["dependencies"][package]
        digest(item["sha256"])
        size(item["download_bytes"])
    result = dict(archive=size(report["archive_bytes"]), dependencies=size(report["dependency_download_bytes"]),
                  download=size(report["cold_download_bytes"]))
    for kind in ("logical_bytes", "allocated_bytes"):
        result[kind] = sum(size(row[kind]) for row in rows.values())
        if result[kind] != installed["total"][kind]:
            raise ValueError("installed byte total differs from packages")
    if (report["download_limit_exclusive_bytes"] != DOWNLOAD_LIMIT
            or report["within_download_limit"] is not (result["download"] < DOWNLOAD_LIMIT)):
        raise ValueError("wrong strict download threshold")
    return result


def compare(before, after):
    baseline = before["baseline"]
    if (baseline != after["baseline"] or not baseline["packages"] or not baseline["indexes"]
            or not baseline["debian"] or not size(baseline["count"])):
        raise ValueError("different or incomplete desktop baseline")
    digest(baseline["package_list_sha256"])
    for sha in baseline["indexes"].values():
        digest(sha)
    left, right = totals(before), totals(after)
    a = {k: v for k, v in before["dependencies"].items() if v["new"]}
    b = {k: v for k, v in after["dependencies"].items() if v["new"]}
    for k in a.keys() & b.keys():
        if any(a[k][f] != b[k][f] for f in ("version", "architecture", "sha256", "download_bytes")):
            raise ValueError("different archives for shared dependency")
    removed = sorted(a.keys() - b.keys())
    added = sorted(b.keys() - a.keys())
    change = {k: right[k] - left[k] for k in left}
    return dict(before=left, after=right, delta=change,
                removed_downloads={k: a[k]["download_bytes"] for k in removed},
                added_downloads={k: b[k]["download_bytes"] for k in added},
                excess_bytes=max(0, right["download"] - DOWNLOAD_LIMIT + 1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt", type=Path, help="JSON containing the two installed reports under runs")
    parser.add_argument("before")
    parser.add_argument("after")
    parser.add_argument("--require-under-50mb", action="store_true")
    args = parser.parse_args()
    try:
        runs = json.loads(args.receipt.read_bytes())["runs"]
        result = compare(runs[args.before], runs[args.after])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))
    if args.require_under_50mb and result["excess_bytes"]:
        parser.exit(1, f"Reduce the candidate download by at least {result['excess_bytes']} bytes.\n")


if __name__ == "__main__":
    main()
