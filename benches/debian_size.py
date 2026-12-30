"""Account for a local Lite .deb and a Debian amd64 APT simulation, offline."""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


# The installation target is in decimal MB and is strictly less than 50.
DOWNLOAD_LIMIT = 50_000_000


def additions(plan):
    """Only new installations can be summed without subtracting replaced files."""
    count = None
    result = {}
    for line in plan.splitlines():
        if line.startswith(("Remv ", "Purg ")):
            raise ValueError("plan removes installed packages")
        if line.startswith("Inst "):
            match = re.match(r"Inst ([a-z0-9.+-]+)(?::amd64)? \((\S+) (.+) \[(amd64|all)\]\)", line)
            if not match or match[1] in result:
                raise ValueError("unsupported, upgraded or repeated APT package")
            if match[1] == "ruststudio-lite" and (match[3], match[4]) != ("local-deb", "amd64"):
                raise ValueError("expected the local amd64 Lite archive in the APT plan")
            result[match[1]] = (match[2], match[4])
        if match := re.match(r"0 upgraded, (\d+) newly installed, 0 to remove and ", line):
            if count is not None:
                raise ValueError("repeated APT summary")
            count = int(match[1])
    if count != len(result):
        raise ValueError("missing or inconsistent APT summary")
    return result


def index_lines(paths):
    """Keep package stanzas separate even when an index lacks a final blank line."""
    for path in paths:
        with path.open(encoding="utf-8") as source:
            yield from source
        yield "\n"


def records(lines):
    fields = {}
    for line in lines:
        if line.strip():
            name, _, value = line.partition(": ")
            if name in ("Package", "Version", "Architecture", "Size", "Installed-Size", "SHA256"):
                if name in fields:
                    raise ValueError(f"duplicate Debian package field {name}")
                fields[name] = value.strip()
        elif fields:
            yield fields
            fields = {}
    if fields:
        yield fields


def installed_versions(names):
    if not names:
        return {}
    result = subprocess.check_output(
        ["dpkg-query", "-W", "-f", "${Package} ${Version} ${Installed-Size} ${db:Status-Status}\\n", *sorted(names)],
        text=True)
    return {name: (version, int(size))
            for name, version, size, status in (line.split() for line in result.splitlines())
            if status == "installed"}


def verify_downloads(directory, packages):
    """Match a fresh APT download directory by digest, independent of filenames."""
    if not directory.is_dir():
        raise ValueError("expected an APT download directory")
    pending = {}
    for key, row in packages.items():
        if not row["new"]:
            continue
        digest = row.get("sha256", "")
        if not re.fullmatch("[a-f0-9]{64}", digest) or digest in pending:
            raise ValueError(f"invalid or repeated index SHA256 for {key}")
        pending[digest] = key
    total = count = 0
    for path in directory.glob("*.deb"):
        if path.is_symlink() or not path.is_file():
            raise ValueError("expected regular downloaded package files")
        with path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            size = os.fstat(source.fileno()).st_size
        key = pending.pop(digest, None)
        if key is None or size != packages[key]["download_bytes"]:
            raise ValueError(f"unexpected or changed downloaded package {path.name}")
        total += size
        count += 1
    if pending:
        raise ValueError(f"missing downloads for {sorted(pending.values())}")
    return dict(count=count, download_bytes=total)


def estimate(archive, plan, index, installed=installed_versions, *, downloaded=None):
    def field(key):
        return subprocess.check_output(["dpkg-deb", "-f", archive, key], text=True).strip()

    added = additions(plan)
    name = field("Package")
    if (name != "ruststudio-lite" or field("Architecture") != "amd64"
            or added.pop(name, None) != (field("Version"), "amd64")):
        raise ValueError("expected this Lite build in the APT plan")
    deps = field("Depends").split(",")
    if any("|" in dep for dep in deps):
        raise ValueError("unresolved alternative dependency")
    direct = {dep.strip().split()[0] for dep in deps}
    present = installed(direct - added.keys())
    if present.keys() != direct - added.keys():
        raise ValueError("missing installed direct dependency")
    # Installed versions may predate the selected repository snapshot.
    # Use the actual dpkg size for these and charge zero for the download.
    packages = {key: dict(version=version, direct=True, new=False, download_bytes=0,
                          installed_kib=size) for key, (version, size) in present.items()}
    matches = Counter()
    for row in records(index):
        key = row["Package"]
        if key not in added or (row["Version"], row["Architecture"]) != added[key]:
            continue
        size, installed_size = int(row["Size"]), int(row["Installed-Size"])
        if size <= 0 or installed_size < 0:
            raise ValueError(f"invalid package size for {key}")
        candidate = dict(version=row["Version"], architecture=row["Architecture"], direct=key in direct, new=True,
                         download_bytes=size, installed_kib=installed_size)
        if downloaded is not None:
            candidate["sha256"] = row.get("SHA256", "")
        # The main and security indexes can list the same binary. Only merge
        # matching records when the downloaded archive will also be verified.
        if key in packages and (downloaded is None or candidate != packages[key]):
            raise ValueError(f"ambiguous archive for {key}")
        packages[key] = candidate
        matches[key] += 1
    if missing := added.keys() - packages.keys():
        raise ValueError(f"missing exact package versions for {sorted(missing)}")
    with archive.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    archive_bytes = archive.stat().st_size
    # An APT plan may explicitly add a portal backend or policy daemon.
    # Do not attribute those packages to the Lite dependency tree.
    groups = {}
    for label, keys in (("direct", added.keys() & direct), ("other", added.keys() - direct)):
        groups[label] = dict(count=len(keys), download_bytes=sum(packages[k]["download_bytes"] for k in keys),
                             installed_kib=sum(packages[k]["installed_kib"] for k in keys))
    dependency_bytes = sum(g["download_bytes"] for g in groups.values())
    total = archive_bytes + dependency_bytes
    installed_kib = int(field("Installed-Size"))
    if installed_kib < 0:
        raise ValueError("negative Lite installed size")
    report = dict(package=name, version=field("Version"), archive_bytes=archive_bytes, archive_sha256=digest,
                  installed_kib=installed_kib, new_dependencies=len(added),
                  dependency_download_bytes=dependency_bytes, cold_download_bytes=total,
                  download_limit_exclusive_bytes=DOWNLOAD_LIMIT, within_download_limit=total < DOWNLOAD_LIMIT,
                  added_kib=installed_kib + sum(g["installed_kib"] for g in groups.values()),
                  new_by_group=groups, dependencies=packages)
    if downloaded is not None:
        report["verified_downloads"] = verify_downloads(downloaded, packages)
        report["repeated_index_matches"] = {key: count for key, count in matches.items() if count > 1}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("simulation", type=Path, help="LC_ALL=C apt-get -s install output")
    parser.add_argument("packages", type=Path, nargs="+", help="matching uncompressed Debian Packages indexes")
    parser.add_argument("--downloaded", type=Path,
                        help="verify new dependency .deb files in a separate, initially empty APT cache")
    parser.add_argument("--require-under-50mb", action="store_true",
                        help="exit nonzero after printing JSON if the complete download reaches 50,000,000 bytes")
    args = parser.parse_args()
    result = estimate(args.archive.resolve(), args.simulation.read_text(), index_lines(args.packages),
                      downloaded=args.downloaded)
    print(json.dumps(result, indent=2, sort_keys=True))
    if args.require_under_50mb and not result["within_download_limit"]:
        raise SystemExit(f"Lite and required downloads total {result['cold_download_bytes']} bytes, "
                         f"expected less than {DOWNLOAD_LIMIT} bytes")


if __name__ == "__main__":
    main()
