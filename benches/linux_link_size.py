"""Attribute Linux release .text and .rodata bytes to the owning Cargo archives."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import unquote

SECTIONS = (".text", ".rodata")
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index#"


def sections(lines):
    result = {}
    for line in lines:
        m = re.match(r"\s*\[\s*\d+\]\s+(\S+)\s+PROGBITS\s+(\w+)\s+\w+\s+(\w+)\s", line)
        if m and m[1] in SECTIONS:
            if m[1] in result or int(m[3], 16) == 0:
                raise ValueError("duplicate or empty ELF section")
            result[m[1]] = int(m[2], 16), int(m[3], 16)
    if set(result) != set(SECTIONS):
        raise ValueError("missing readelf section")
    return result


def archive_owners(lines):
    """Use Cargo IDs, not normalized Rust library names which can collide."""
    owners = {}
    complete = False
    app = None
    for line in lines:
        row = json.loads(line)
        if row["reason"] == "build-finished":
            complete = row["success"] is True
        if row["reason"] != "compiler-artifact":
            continue
        identity = row["package_id"]
        if identity.startswith(REGISTRY):
            key = identity[len(REGISTRY):]
        elif identity.startswith("path+file:"):
            path, _, version = identity.rpartition("#")
            key = version if "@" in version else unquote(path.rsplit("/", 1)[1])+"@"+version
        else:
            raise ValueError("unexpected Cargo package source")
        if row.get("executable") and row["target"]["name"] == "desktop" and "bin" in row["target"]["kind"]:
            if app is not None or "linux-recording" not in row["features"] or not key.startswith("desktop@"):
                raise ValueError("expected one recording desktop binary")
            app = key
        for file in row["filenames"]:
            name = Path(file).name
            if name.endswith(".rlib") and owners.setdefault(name, key) != key:
                raise ValueError("ambiguous Cargo archive")
    if not complete or not owners or not app:
        raise ValueError("incomplete Cargo build")
    return owners, app


def owner(source, owners, app):
    archive = re.search(r"(?:^|/)([^/()]+\.rlib)\(", source)
    if archive:
        return owners.get(archive[1], "other-rlib")
    if re.search(r"(?:^|/)desktop(?:-[0-9a-f]+)?\.[^/]+\.rcgu\.o:\(", source):
        return app
    if source.startswith("<internal>:"):
        return "linker"
    return "other-input"


def measure_map(lines, expected, owners, app):
    """Count input sections once. Symbols, aliases and padding are not inputs."""
    lines = iter(lines)
    header = next(lines, "")
    if header.split() != ["VMA", "LMA", "Size", "Align", "Out", "In", "Symbol"]:
        raise ValueError("expected LLD ELF map")
    out_col, in_col = header.index("Out"), header.index("In")
    seen = set()
    totals = {section: Counter() for section in expected}
    active = None
    for line in lines:
        if not line.strip():
            continue
        body = line[out_col:].rstrip()
        if not body:
            continue
        if body[0].isspace():
            if active is None or len(line) <= in_col or line[in_col].isspace():
                continue  # Outside the measured sections or in the symbol column.
        fields = line[:out_col].split()
        if len(fields) != 4:
            raise ValueError("invalid LLD map prefix")
        start, size = int(fields[0], 16), int(fields[2], 16)
        if not body[0].isspace():
            active = body if body in expected else None
            if active:
                if active in seen or expected[active] != (start, size):
                    raise ValueError("LLD map disagrees with ELF section")
                seen.add(active)
                cursor, end = start, start+size
            continue
        if not size:
            continue
        if start < cursor or start+size > end:
            raise ValueError("overlapping or out-of-range input section")
        cursor = start+size
        totals[active][owner(line[in_col:].rstrip(), owners, app)] += size
    if seen != set(expected):
        raise ValueError("missing LLD output section")
    for key, rows in totals.items():
        rows["unassigned"] = expected[key][1]-sum(rows.values())
    return totals


def measure(bom, cargo, elf, link):
    props = {p["name"]: p["value"] for p in bom["metadata"]["properties"]}
    if (props.get("ruststudio:target") != "x86_64-unknown-linux-gnu"
            or props.get("ruststudio:feature") != "linux-recording"):
        raise ValueError("expected Linux recording inventory")
    components = [bom["metadata"]["component"], *bom["components"]]
    names = {unquote(c["bom-ref"].split(":", 1)[1].removeprefix("cargo/")) for c in components}
    owners, app = archive_owners(cargo)
    if len(names) != len(components) or app not in names:
        raise ValueError("ambiguous component or wrong desktop version")
    expected = sections(elf)
    totals = measure_map(link, expected, owners, app)
    rest = {"other-rlib", "other-input", "linker", "unassigned"}
    keys = set().union(*totals.values())
    if keys - names - rest or not keys.intersection(owners.values()):
        raise ValueError("linked Cargo archives disagree with inventory")
    return dict(section_bytes={k: expected[k][1] for k in SECTIONS},
                columns=list(SECTIONS),
                packages={k: [totals[s][k] for s in SECTIONS] for k in sorted(names)},
                other={k: [totals[s][k] for s in SECTIONS] for k in sorted(rest)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sbom", type=Path)
    parser.add_argument("artifacts", type=Path, help="cargo rustc --message-format=json-render-diagnostics")
    parser.add_argument("sections", type=Path, help="readelf -WS output")
    parser.add_argument("link_map", type=Path, help="LLD -Map output")
    args = parser.parse_args()
    data = args.sbom.read_bytes()
    with (args.artifacts.open(encoding="utf-8") as cargo, args.sections.open(encoding="utf-8") as elf,
          args.link_map.open(encoding="utf-8") as link):
        result = measure(json.loads(data), cargo, elf, link)
    result["sbom_sha256"] = hashlib.sha256(data).hexdigest()
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
