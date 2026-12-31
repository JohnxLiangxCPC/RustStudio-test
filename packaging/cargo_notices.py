"""Generate a Lite Cargo license evidence report or one platform's notices offline."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile

from cargo_evidence import archives, load_evidence, reconcile, repository_name
from cargo_inventory import locked_graphs, PROFILES


def digest(body):
    return hashlib.sha256(body).hexdigest()


def documents(item, review):
    status, extra = review
    paths = dict(sorted(item.documents.items()))
    if status != "archive":
        base = f"https://github.com/{repository_name(item.repository)}/blob/{item.revision}"
        for path, body in sorted(extra.items()):
            paths[f"{base}/{path}"] = body
    return paths


def notice_parts(platform, normal, evidence, reviewed):
    """Index every source separately even when the file contents are identical."""
    lines = [f"RustStudio Lite ({platform})", "Third-party Rust package notices", "",
             "This index covers normal Cargo dependencies. Relative paths refer to",
             "the published crate. Nested files can apply to individual components.",
             "License expressions are package declarations. See FONT-NOTICES.txt",
             "for additional font terms. Identical documents are printed once."]
    yield "header", (), ("\n".join(lines) + "\n").encode()
    bodies = {}
    owners = {}
    for key in sorted(normal):
        status = reviewed[key][0]
        lines = ["", f"{key[0]} {key[1]}  ({normal[key]})"]
        if status in ("guidance", "missing"):
            lines.append(f"  Review required ({status}). Full license text unavailable.")
        for path, body in documents(evidence[key], reviewed[key]).items():
            number = bodies.setdefault(body, len(bodies) + 1)
            lines.append(f"  [{number}] {path}")
            owners.setdefault(number, set()).add(key)
        yield "index", (key,), ("\n".join(lines) + "\n").encode()
    for body, number in bodies.items():
        part = f"\n----- Document [{number}] -----\n\n".encode() + body + b"\n"
        yield "document", tuple(sorted(owners[number])), part


def notices(platform, normal, evidence, reviewed):
    parts = notice_parts(platform, normal, evidence, reviewed)
    return b"".join(chunk for _, _, chunk in parts)


def sizes(platform, normal, evidence, reviewed):
    """Assign each byte once. A shared document has no unique package owner."""
    def label(key):
        return "@".join(key)

    packages = {label(k): dict(index=0, documents=0) for k in sorted(normal)}
    result = dict(platform=platform, header=0, packages=packages, shared=[])
    total = 0
    sha = hashlib.sha256()
    for kind, keys, data in notice_parts(platform, normal, evidence, reviewed):
        count = len(data)
        total += count
        sha.update(data)
        if kind == "header":
            result["header"] = count
        elif kind == "index":
            packages[label(keys[0])]["index"] = count
        elif len(keys) == 1:
            packages[label(keys[0])]["documents"] += count
        else:
            result["shared"].append(dict(bytes=count, packages=[label(k) for k in keys]))
    return dict(result, notice_bytes=total, notices_sha256=sha.hexdigest())


def report(graphs, evidence, reviewed):
    packages = []
    platforms = {}
    for platform, (normal, full) in graphs.items():
        target, feature = PROFILES[platform]
        platforms[platform] = {
            "target": target, "feature": feature,
            "normal": Counter(reviewed[k][0] for k in sorted(normal)),
            "build_only": Counter(reviewed[k][0] for k in sorted(full.keys() - normal.keys())),
            "notices_sha256": digest(notices(platform, normal, evidence, reviewed)),
        }
    for key, item in sorted(evidence.items()):
        status = reviewed[key][0]
        row = {
            "crate": key[0], "version": key[1], "license": item.license, "sha256": item.checksum,
            "roles": {platform: "normal" if key in normal else "build_only"
                      for platform, (normal, full) in graphs.items() if key in full},
            "status": status,
            "documents": {p: digest(b) for p, b in documents(item, reviewed[key]).items()},
        }
        if status != "archive":
            row["upstream"] = f"https://github.com/{repository_name(item.repository)}/tree/{item.revision}"
        packages.append(row)
    return {"platforms": platforms, "packages": packages}


def check(saved, current, profile):
    if profile:
        # A native packager needs only the crates used by this target.
        rows = []
        for item in saved["packages"]:
            if profile in item["roles"]:
                rows.append(dict(item, roles={profile: item["roles"][profile]}))
        saved = {"platforms": {profile: saved["platforms"][profile]}, "packages": rows}
    if saved != current:
        raise ValueError("Cargo license evidence differs from the saved report")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", type=Path, help="verify evidence against a saved JSON report")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--notices", choices=PROFILES, help="write notices for this profile only")
    output.add_argument("--sizes", choices=PROFILES, help="count exclusive and shared notice bytes by crate")
    args = parser.parse_args()
    try:
        profile = args.notices or args.sizes
        graphs, checksums, _ = locked_graphs(profile=profile)
        evidence = load_evidence(graphs, checksums, archives())
        reviewed = reconcile(evidence, complete=profile is None)
        current = report(graphs, evidence, reviewed)
        if args.check:
            check(json.loads(args.check.read_bytes()), current, profile)
        if args.notices:
            sys.stdout.buffer.write(notices(args.notices, graphs[args.notices][0], evidence, reviewed))
        elif args.sizes:
            counts = sizes(profile, graphs[profile][0], evidence, reviewed)
            sys.stdout.buffer.write((json.dumps(counts, indent=2) + "\n").encode())
        elif not args.check:
            sys.stdout.buffer.write((json.dumps(current, indent=2) + "\n").encode())
    except (OSError, KeyError, TypeError, ValueError, subprocess.CalledProcessError, tarfile.TarError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
