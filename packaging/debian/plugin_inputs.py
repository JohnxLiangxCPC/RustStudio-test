"""Trace local sources of the two rebuilt plugins through Ninja link and dependency records."""

import argparse
import json
from pathlib import Path
import re

from plugin_notices import command, inspect, sha


def link_objects(report):
    objects = []
    for line in report.splitlines():
        if line.startswith("  outputs:"):
            break
        if line.startswith("    ") and line.endswith(".o"):
            item = line.strip()
            if item.startswith("|"):
                continue
            objects.append(item)
    if not objects or len(objects) != len(set(objects)):
        raise ValueError("expected distinct object inputs for plugin link")
    return sorted(objects)


def dependencies(report, obj, build, folder):
    header, *paths = report.splitlines()
    if not (header.startswith(obj + ": #deps ") and header.endswith("(VALID)")):
        raise ValueError("missing or stale compiler dependencies")
    found = set()
    for line in paths:
        if not line:
            continue
        if not line.startswith("    "):
            raise ValueError("unexpected compiler dependency record")
        path = (build / line.strip()).resolve(strict=True)
        if path.is_relative_to(folder):
            found.add(path.relative_to(folder).as_posix())
    return sorted(found)


def collect(build, root, name, inventory):
    rel = Path("ext", name)
    target = rel / f"libgst{name}.so"
    folder = (root / rel).resolve(strict=True)
    linked = {}
    query = command("ninja", "-C", build, "-t", "query", target)
    for obj in link_objects(query):
        report = command("ninja", "-C", build, "-t", "deps", obj)
        files = dependencies(report, obj, build, folder)
        units = [path for path in files if path.endswith((".c", ".cc", ".cpp"))]
        if len(units) != 1 or units[0] in linked:
            raise ValueError(f"ambiguous source for {obj}")
        for path in files:
            key = (rel / path).as_posix()
            if inventory["files"][key]["sha256"] != sha(folder / path):
                raise ValueError(f"changed file {path}")
        linked[units[0]] = dict(object=obj, headers=[path for path in files if path != units[0]])
    used = {(rel / path).as_posix() for source, info in linked.items()
            for path in [source, *info["headers"]]}
    return dict(linked=linked, unobserved=sorted(set(inventory["files"]) - used),
                rebuilt_sha256=sha(build / target), package_sha256=inventory["sha256"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("deb", "source", "build"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    data = inspect(args.deb, args.source)
    results = {name: collect(args.build, args.source, name, files)
               for name, files in data["plugins"].items()}
    print(json.dumps(dict(version=data["version"], deb_sha256=data["deb_sha256"],
                          meson=command("meson", "--version"), ninja=command("ninja", "--version"),
                          plugins=results), sort_keys=True))


if __name__ == "__main__":
    main()
