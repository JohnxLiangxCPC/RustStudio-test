"""Verify Lite's embedded fonts and reproduce their notices from the locked crate."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CRATE = "epaint_default_fonts"
VERSION = "0.38.1"
FONT_FILES = {"Hack-Regular.ttf", "Ubuntu-Light.ttf", "egui-icons.ttf"}
OPTIONAL = {"NotoEmoji-Regular.ttf", "emoji-icon-font.ttf"}


def font_directory(target):
    content = subprocess.check_output(
        ["cargo", "metadata", "--locked", "--offline", "--format-version=1", "--filter-platform", target],
        cwd=ROOT)
    packages = [p for p in json.loads(content)["packages"] if p["name"] == CRATE]
    if (len(packages) != 1 or packages[0]["version"] != VERSION
            or packages[0]["source"] != "registry+https://github.com/rust-lang/crates.io-index"):
        raise ValueError("review changed default font source and notices")
    return Path(packages[0]["manifest_path"]).parent / "fonts"


def check_fonts(directory, binary):
    """Match complete, unmodified TTF payloads. Avoid inferring embedding from dependency names."""
    files = {p.name for p in directory.glob("*.ttf")}
    if files != FONT_FILES | OPTIONAL:
        raise ValueError("review changed font set")
    for name in sorted(files):
        data = (directory / name).read_bytes()
        if not data or (data in binary) != (name in FONT_FILES):
            raise ValueError(f"review embedded font and notices for {name}")
        if name == "Ubuntu-Light.ttf" and "Copyright 2011 Canonical Ltd.".encode("utf-16-be") not in data:
            raise ValueError("review Ubuntu Light copyright")


def notices(directory):
    def read(name):
        text = (directory / name).read_text(encoding="utf-8").strip()
        if not text:
            raise ValueError(f"empty notice {name}")
        return text

    return "\n\n".join([
        f"RustStudio Lite — Embedded fonts from {CRATE} {VERSION}",
        "Hack Regular", read("Hack-Regular.txt"),
        "Ubuntu Light\nCopyright 2011 Canonical Ltd.", read("UFL.txt"),
        "egui-icons.ttf (subset of emoji-icon-font.ttf)", read("emoji-icon-font-mit-license.txt"),
    ]) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--target", required=True, help="Cargo target triple used to build this binary")
    parser.add_argument("--check", type=Path, help="compare the generated notices with this file")
    args = parser.parse_args()
    try:
        directory = font_directory(args.target)
        check_fonts(directory, args.binary.read_bytes())
        body = notices(directory).encode("utf-8")
        if args.check:
            if args.check.read_bytes() != body:
                parser.exit(1, "embedded font notices differ from the reviewed UTF-8 file with LF line endings\n")
        else:
            sys.stdout.buffer.write(body)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
