"""Measure the installed Lite payload and new dependencies from a verified APT plan."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess


LITE = "ruststudio-lite"


def installed(name, version, arch):
    """Only trust dpkg's file list for the exact installed package."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", name) or arch not in ("all", "amd64"):
        raise ValueError("invalid package name or architecture")
    fmt = r'--showformat=${Package} ${Version} ${Architecture} ${db:Status-Status}\n'
    row = subprocess.check_output(["dpkg-query", "-W", fmt, name], text=True)
    if row != f"{name} {version} {arch} installed\n":
        raise ValueError(f"unexpected installed version or state for {name}")
    return subprocess.check_output(["dpkg-query", "-L", name], text=True).splitlines()


def targets(report):
    deps = report["dependencies"]
    if report["package"] != LITE or LITE in deps or any(type(p["new"]) is not bool for p in deps.values()):
        raise ValueError("invalid Lite dependency list")
    new = {name: row for name, row in deps.items() if row["new"]}
    size = sum(row["download_bytes"] for row in new.values())
    if (report.get("verified_downloads") != dict(count=len(new), download_bytes=size)
            or report["new_dependencies"] != len(new) or report["dependency_download_bytes"] != size
            or report["cold_download_bytes"] != size + report["archive_bytes"]):
        raise ValueError("expected verified APT downloads")
    return {LITE: (report["version"], "amd64"),
            **{name: (row["version"], row["architecture"]) for name, row in new.items()}}


def measure(report, query=installed, inspect=os.lstat):
    """Exclude directories, don't follow symlinks or double count hard links."""
    rows = {}
    inodes = {}
    for name, (version, arch) in sorted(targets(report).items()):
        row = dict(files=0, symlinks=0, aliases=0, logical_bytes=0, allocated_bytes=0)
        rows[name] = row
        for path in query(name, version, arch):
            if not path.startswith("/") or ".." in Path(path).parts:
                raise ValueError(f"unexpected dpkg path for {name}")
            info = inspect(path)
            if stat.S_ISDIR(info.st_mode):
                continue
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                raise ValueError(f"unexpected installed file type for {name}")
            key = info.st_dev, info.st_ino
            if key in inodes:
                if inodes[key] != name:
                    raise ValueError("shared file across packages, cannot assign unique ownership")
                row["aliases"] += 1
                continue
            inodes[key] = name
            row["symlinks" if stat.S_ISLNK(info.st_mode) else "files"] += 1
            row["logical_bytes"] += info.st_size
            row["allocated_bytes"] += 512 * info.st_blocks
    if not rows[LITE]["files"]:
        raise ValueError("missing Lite payload")
    return dict(packages=rows, total={key: sum(row[key] for row in rows.values()) for key in rows[LITE]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="JSON from debian_size.py --downloaded before installation")
    args = parser.parse_args()
    try:
        print(json.dumps(measure(json.loads(args.report.read_bytes())), indent=2, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
