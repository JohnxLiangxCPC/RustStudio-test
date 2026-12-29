"""Compare Debian copyright stanzas with source headers for the two recording plugins."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


PACKAGE = "gstreamer1.0-plugins-bad"
SOURCE = "gst-plugins-bad1.0"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def matches(pattern, name):
    # DEP-5 matches the entire relative path. A slash is an ordinary character.
    parts = []
    chars = iter(pattern)
    for char in chars:
        if char == "\\":
            char = next(chars, None)
            if char not in ("*", "?", "\\"):
                raise ValueError("invalid copyright wildcard escape")
            parts.append(re.escape(char))
        elif char == "*":
            parts.append(".*")
        elif char == "?":
            parts.append(".")
        else:
            parts.append(re.escape(char))
    return re.fullmatch("".join(parts), name) is not None


def rules(text):
    for paragraph in re.split(r"\n[ \t]*\n", text):
        fields = re.sub(r"\n[ \t]+", " ", paragraph)
        paths = re.findall(r"^Files: +(.+)$", fields, re.M | re.I)
        if paths:
            names, = paths
            license_name, = re.findall(r"^License: +(.+)$", paragraph, re.M | re.I)
            yield names.split(), license_name.strip()


def coverage(stanzas, name):
    hits = []
    for patterns, license_name in stanzas:
        for pattern in patterns:
            if matches(pattern, name):
                hits.append([pattern, license_name])
                break
    if not hits:
        raise ValueError(f"no copyright stanza for {name}")
    return hits


def markers(path):
    # Preserve clues for manual review. Do not infer a license grant.
    text = path.read_text()[:6000]
    clues = {"redistribution": "Redistribution and use in source and binary forms",
             "endorsement": "Neither the name",
             "lgpl": r"GNU (?:Lesser|Library) General Public",
             "version_2": r"version 2(?!\.)\b",
             "version_2_1": r"version 2\.1\b",
             "or_later": r"any later version"}
    text = " ".join(text.replace("*", " ").split())
    return [key for key, pattern in clues.items() if re.search(pattern, text, re.I)]


def inspect(deb, root):
    def field(key):
        return command("dpkg-deb", "-f", deb, key)

    version = field("Version")
    source = field("Source")
    if (field("Package") != PACKAGE or field("Architecture") != "amd64"
            or source not in (SOURCE, f"{SOURCE} ({version})")):
        raise ValueError("expected an amd64 GStreamer plugins-bad package without a binary rebuild")
    changelog = (root / "debian/changelog").read_text().splitlines()[0]
    if not changelog.startswith(f"{SOURCE} ({version}) "):
        raise ValueError("source version mismatch")
    notice = root / "debian/copyright"
    stanzas = list(rules(notice.read_text()))
    plugins = {}
    with TemporaryDirectory() as tmp:
        command("dpkg-deb", "-x", deb, tmp)
        actual = Path(tmp) / "usr/share/doc" / PACKAGE / "copyright"
        if sha(actual) != sha(notice):
            raise ValueError("different source and binary copyright documents")
        for name in ("openh264", "voaacenc"):
            binary = Path(tmp) / "usr/lib/x86_64-linux-gnu/gstreamer-1.0" / f"libgst{name}.so"
            folder, = [p for p in root.glob("*/" + name) if (p / "meson.build").is_file()]
            files = {}
            for path in sorted(folder.iterdir()):
                if path.suffix not in (".c", ".cpp", ".cc", ".h", ".hpp"):
                    continue
                rel = path.relative_to(root).as_posix()
                files[rel] = dict(sha256=sha(path), matches=coverage(stanzas, rel),
                                  header_markers=markers(path))
            if not files:
                raise ValueError(f"missing plugin sources for {name}")
            plugins[name] = dict(sha256=sha(binary), files=files)
    return dict(package=PACKAGE, source=SOURCE, version=version, deb_sha256=sha(deb),
                copyright_sha256=sha(notice), plugins=plugins)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deb", type=Path)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    print(json.dumps(inspect(args.deb, args.source), sort_keys=True))
