"""Build a local, ad-hoc signed RustStudio Lite app on Apple Silicon."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import stat
import zipfile
import subprocess
import sys
import tempfile

import inspect_binary

ROOT = Path(__file__).resolve().parents[2]
NOTICES = ROOT / "packaging/FONT-NOTICES.txt"
CARGO = "CARGO-NOTICES.txt"
TARGET = "aarch64-apple-darwin"
MINIMUM = "14.0"
APP = "RustStudio Lite.app"
EXECUTABLE = "RustStudio"
IDENTIFIER = "io.github.JohnxLiangxCPC.RustStudio.lite"
PROGRAM = f"Contents/MacOS/{EXECUTABLE}"
FONT = f"Contents/Resources/{NOTICES.name}"
RUST = f"Contents/Resources/{CARGO}"
SIGNATURE = "Contents/_CodeSignature/CodeResources"
APP_FILES = {PROGRAM, FONT, RUST, SIGNATURE, "Contents/Info.plist"}
APP_DIRS = {p.as_posix() for name in APP_FILES for p in Path(name).parents if p != Path(".")}



def metadata(version):
    if not re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}", version):
        raise ValueError("Use a three-part numeric release version")
    info = plistlib.loads((ROOT / "apps/desktop/Info.plist").read_bytes())
    if (info["CFBundleIdentifier"] != IDENTIFIER
            or not info["NSMicrophoneUsageDescription"].strip()):
        raise ValueError("Missing Lite identity or microphone purpose")
    info.update(CFBundleExecutable=EXECUTABLE, CFBundlePackageType="APPL",
                CFBundleShortVersionString=version, CFBundleVersion=version,
                CFBundleInfoDictionaryVersion="6.0", LSMinimumSystemVersion=MINIMUM,
                NSHighResolutionCapable=True)
    return info


def build():
    env = dict(os.environ, MACOSX_DEPLOYMENT_TARGET=MINIMUM)
    workspace = json.loads(subprocess.check_output(
        ["cargo", "metadata", "--locked", "--format-version=1", "--no-deps"], cwd=ROOT))
    desktop, = [p for p in workspace["packages"] if p["name"] == "desktop"]
    result = subprocess.check_output([
        "cargo", "build", "--locked", "--release", "-p", "desktop",
        "--target", TARGET, "--features", "macos-recording",
        "--message-format=json-render-diagnostics"
    ], cwd=ROOT, env=env)
    binary, = [Path(row["executable"]) for row in map(json.loads, result.splitlines())
               if row.get("package_id") == desktop["id"] and row.get("executable")
               and row["target"]["name"] == "desktop" and row["target"]["kind"] == ["bin"]
               and "macos-recording" in row["features"]]
    subprocess.run([sys.executable, "-B", ROOT / "packaging/font_notices.py", binary,
                    "--target", TARGET, "--check", NOTICES], check=True)
    return binary, desktop["version"]


def cargo_notices():
    return subprocess.check_output([
        sys.executable, "-B", ROOT / "packaging/cargo_notices.py", "--notices", "macOS",
        "--check", ROOT / "docs/measurements/lite-cargo-evidence.json"
    ], cwd=ROOT)


def stage(app, binary, info, cargo):
    contents = app / "Contents"
    executable = contents / "MacOS" / EXECUTABLE
    executable.parent.mkdir(parents=True)
    shutil.copyfile(binary, executable)
    executable.chmod(0o755)
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    notice = contents / "Resources" / NOTICES.name
    notice.parent.mkdir()
    shutil.copyfile(NOTICES, notice)
    notice.chmod(0o644)
    rust_notice = notice.with_name(CARGO)
    rust_notice.write_bytes(cargo)
    rust_notice.chmod(0o644)
    return executable


def check_destination(path):
    if path.suffix.lower() != ".zip":
        raise ValueError("Choose a new .zip file")
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)


def verify_archive(archive, app, cargo):
    """Check the signed program, metadata, notices and signature in the ZIP."""
    program, notice, rust_notice = (f"{APP}/{name}" for name in (PROGRAM, FONT, RUST))
    files = {f"{APP}/{name}" for name in APP_FILES}
    folders = {f"{APP}/"} | {f"{APP}/{name}/" for name in APP_DIRS}
    with zipfile.ZipFile(archive) as bundle:
        seen = set()
        for entry in bundle.infolist():
            name = entry.filename
            if name in seen or name not in files | folders:
                raise ValueError(f"Unexpected or duplicate ZIP entry: {name}")
            seen.add(name)
            mode = entry.external_attr >> 16
            if name in folders:
                if not stat.S_ISDIR(mode):
                    raise ValueError(f"Invalid bundle directory: {name}")
                continue
            if not stat.S_ISREG(mode) or bool(mode & 0o111) != (name == program):
                raise ValueError(f"Incorrect file type or executable permissions: {name}")
            if name == rust_notice:
                if entry.file_size != len(cargo) or bundle.read(entry) != cargo:
                    raise ValueError(f"Modified ZIP entry: {name}")
                continue
            original = NOTICES if name == notice else app.parent / name
            if (entry.file_size != original.stat().st_size
                    or bundle.read(entry) != original.read_bytes()):
                raise ValueError(f"Modified ZIP entry: {name}")
        if not files.issubset(seen):
            raise ValueError("Incomplete Lite app archive")


def measure_app(app):
    """Account for regular bundle files only, without following directory links."""
    files = {}
    directories = set()
    pending = [app]
    while pending:
        folder = pending.pop()
        if not stat.S_ISDIR(folder.lstat().st_mode):
            raise ValueError("Expected a real app directory")
        for path in folder.iterdir():
            name = path.relative_to(app).as_posix()
            info = path.lstat()
            if name in APP_DIRS and stat.S_ISDIR(info.st_mode):
                directories.add(name)
                pending.append(path)
                continue
            if (name not in APP_FILES or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_size <= 0 or bool(info.st_mode & 0o111) != (name == PROGRAM)):
                raise ValueError(f"Unexpected bundle entry or mode: {name}")
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            files[name] = dict(logical=info.st_size, allocated=info.st_blocks * 512, sha256=digest)
    if files.keys() != APP_FILES or directories != APP_DIRS:
        raise ValueError("Incomplete app after extraction")
    return dict(app_files=dict(sorted(files.items())),
                app_file_bytes=sum(row["logical"] for row in files.values()),
                app_allocated_bytes=sum(row["allocated"] for row in files.values()))


def verify_version(program, version, *, home=None):
    expected = f"RustStudio Lite {version} (macos aarch64) recording=enabled\n"
    env = dict(os.environ, HOME=str(home)) if home is not None else None
    if subprocess.check_output([program, "--version"], timeout=10, env=env) != expected.encode():
        raise ValueError(f"Expected packaged executable to report {expected.rstrip()}")


def package(binary, version, output):
    check_destination(output)
    info = metadata(version)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        app = Path(tmp) / APP
        cargo = cargo_notices()
        executable = stage(app, binary, info, cargo)
        linkage = inspect_binary.verify(executable, MINIMUM)
        subprocess.run(["/usr/bin/strip", "-x", executable], check=True)
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", app],
                       check=True)
        archive = Path(tmp) / "Lite.zip"
        subprocess.run(["/usr/bin/ditto", "-c", "-k", "--norsrc", "--keepParent", app, archive],
                       check=True)
        verify_archive(archive, app, cargo)
        unpacked = Path(tmp) / "unpacked"
        subprocess.run(["/usr/bin/ditto", "-x", "-k", archive, unpacked], check=True)
        restored = unpacked / APP
        sizes = measure_app(restored)
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", restored], check=True)
        restored_exe = restored / PROGRAM
        if (not os.access(restored_exe, os.X_OK)
                or (restored / FONT).read_bytes() != NOTICES.read_bytes()
                or (restored / RUST).read_bytes() != cargo
                or (restored / SIGNATURE).read_bytes() != (app / SIGNATURE).read_bytes()
                or restored_exe.read_bytes() != executable.read_bytes()
                or plistlib.loads((restored / "Contents/Info.plist").read_bytes()) != info):
            raise ValueError("Unexpected app contents after ZIP extraction")
        if inspect_binary.verify(restored_exe, MINIMUM) != linkage:
            raise ValueError("Mach-O dependencies changed during packaging")
        verify_version(restored_exe, version)
        result = dict(version=version, dependencies=list(linkage["linked_versions"]), **linkage,
                      architecture="arm64", signature="ad-hoc",
                      **sizes,
                      zip_bytes=archive.stat().st_size,
                      sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
        os.link(archive, output)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("Build on macOS using Apple Silicon and a native arm64 shell")
    try:
        check_destination(args.output)
        binary, version = build()
        print(json.dumps(package(binary, version, args.output), indent=2))
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(1, f"macOS packaging failed ({error})\n")


if __name__ == "__main__":
    main()
