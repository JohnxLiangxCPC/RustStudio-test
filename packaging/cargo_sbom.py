"""Emit a reproducible CycloneDX 1.6 inventory of Lite's normal Cargo graph."""

import argparse
from collections import deque
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tomllib
from urllib.parse import quote

from cargo_evidence import archives, load_evidence, reconcile
from cargo_inventory import PROFILES, ROOT, locked_graphs
from cargo_notices import check, report


def edges(text, workspace, normal):
    """Keep all incoming edges to (*) nodes. Never export Cargo's checkout paths."""
    graph = {}
    stack = []
    root = None
    for line in text.splitlines():
        match = re.fullmatch(r"(\d+)\|([\w-]+) v([\w.+-]+)(?: \((.*)\))?", line.removesuffix(" (*)"))
        if not match:
            raise ValueError("unrecognized Cargo dependency edge")
        depth = int(match[1])
        key = match[2], match[3]
        if depth > len(stack) or (depth == 0 and root is not None):
            raise ValueError("invalid Cargo tree depth")
        if key in workspace:
            if key in normal or not match[4]:
                raise ValueError("ambiguous workspace dependency")
        elif key not in normal or match[4]:
            raise ValueError("unexpected external dependency")
        del stack[depth:]
        if key in stack:
            raise ValueError("cycle in normal Cargo dependencies")
        if depth:
            graph[stack[-1]].add(key)
        else:
            root = key
        graph.setdefault(key, set())
        stack.append(key)
    if not root or root not in workspace or root[0] != "desktop":
        raise ValueError("missing desktop root")
    if graph.keys() - workspace != set(normal):
        raise ValueError("normal Cargo inventory differs from dependency tree")
    return root, graph


def prop(name, value):
    return {"name": "ruststudio:" + name, "value": value}


def component(key, package):
    name, version = key
    identity = quote(name) + "@" + quote(version)
    if package is None:
        return {"type": "library", "bom-ref": "workspace:" + identity, "name": name, "version": version}
    if (package["crate"], package["version"]) != key:
        raise ValueError("package evidence identity changed")
    purl = "pkg:cargo/" + identity
    # Cargo historically accepted '/' for a choice of licenses.
    declaration = package["license"]
    expression = re.sub(r"\s*/\s*", " OR ", declaration)
    return {"type": "library", "bom-ref": purl, "purl": purl, "name": name, "version": version,
            "hashes": [{"alg": "SHA-256", "content": package["sha256"]}],
            "licenses": [{"expression": expression}],
            "properties": [prop("cargo-license", declaration), prop("license-evidence", package["status"])]}


def build(profile, text, workspace, evidence, lock_digest):
    normal = {(r["crate"], r["version"]): r for r in evidence["packages"]
              if r["roles"].get(profile) == "normal"}
    root, graph = edges(text, workspace, normal)
    parts = {key: component(key, normal.get(key)) for key in sorted(graph)}
    refs = {key: item["bom-ref"] for key, item in parts.items()}
    app = parts.pop(root)
    app.update(type="application", name="RustStudio Lite")
    target = evidence["platforms"][profile]
    properties = [prop("scope", "normal Cargo dependencies only"),
                  prop("target", target["target"]), prop("feature", target["feature"] or "default"),
                  prop("cargo-lock-sha256", lock_digest), prop("cargo-notices-sha256", target["notices_sha256"])]
    deps = [{"ref": refs[key], "dependsOn": sorted(refs[k] for k in graph[key])} for key in refs]
    return {"bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1,
            "metadata": {"component": app, "properties": properties},
            "components": list(parts.values()), "dependencies": deps,
            "compositions": [{"aggregate": "incomplete", "assemblies": [refs[root]]}]}


def review_paths(bom):
    """Find one shortest path and every immediate parent for each unresolved crate."""
    root = bom["metadata"]["component"]["bom-ref"]
    children = {r["ref"]: r["dependsOn"] for r in bom["dependencies"]}
    parents = {ref: [] for ref in children}
    paths = {root: [root]}
    queue = deque([root])
    while queue:
        current = queue.popleft()
        for child in sorted(children[current]):
            parents[child].append(current)
            if child not in paths:
                paths[child] = paths[current] + [child]
                queue.append(child)
    if paths.keys() != children.keys():
        raise ValueError("unreachable Cargo components")
    pending = []
    for c in bom["components"]:
        if "purl" not in c:
            continue
        props = {p["name"]: p["value"] for p in c["properties"]}
        status = props["ruststudio:license-evidence"]
        if status in ("archive", "text"):
            continue
        ref = c["bom-ref"]
        pending.append(dict(package=ref, status=status, license=props["ruststudio:cargo-license"],
                            via=paths[ref], parents=sorted(parents[ref])))
    return pending


def generate(profile, saved):
    graphs, checksums, _ = locked_graphs(profile=profile)
    items = load_evidence(graphs, checksums, archives())
    evidence = report(graphs, items, reconcile(items, complete=False))
    check(saved, evidence, profile)
    lock = (ROOT / "Cargo.lock").read_bytes()
    workspace = {(r["name"], r["version"]) for r in tomllib.loads(lock.decode())["package"] if "source" not in r}
    target, feature = PROFILES[profile]
    args = ["cargo", "tree", "--locked", "--offline", "--color", "never", "-p", "desktop",
            "--target", target, "--edges", "normal,no-proc-macro", "--prefix", "depth", "--format", "|{p}"]
    if feature:
        args += ["--features", feature]
    text = subprocess.check_output(args, cwd=ROOT, text=True)
    return build(profile, text, workspace, evidence, hashlib.sha256(lock).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=PROFILES)
    parser.add_argument("--evidence", type=Path, default=ROOT / "docs/measurements/lite-cargo-evidence.json")
    parser.add_argument("--check", type=Path, help="check a previously exported SBOM byte for byte")
    parser.add_argument("--review", action="store_true", help="list paths to packages with unresolved license text")
    args = parser.parse_args()
    try:
        bom = generate(args.profile, json.loads(args.evidence.read_bytes()))
        data = (json.dumps(bom, indent=2, ensure_ascii=False) + "\n").encode()
        if args.check:
            if args.check.read_bytes() != data:
                raise ValueError("saved Cargo SBOM differs")
        if args.review:
            paths = review_paths(bom)
            sys.stdout.buffer.write((json.dumps(paths, indent=2) + "\n").encode())
        elif not args.check:
            sys.stdout.buffer.write(data)
    except (OSError, KeyError, TypeError, ValueError, subprocess.CalledProcessError, tarfile.TarError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
