"""Build a local Debian 13 amd64 Lite test package, without installing it."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NAME = "ruststudio-lite"
NOTICES = HERE.parent / "FONT-NOTICES.txt"
# Dynamically loaded display libraries, GStreamer plugins and capture services
# are not inferred by dpkg-shlibdeps from ELF NEEDED entries.
RUNTIME = (
    "libegl1", "libgl1", "libwayland-client0", "libx11-6", "libx11-xcb1", "libxcursor1",
    "libxi6", "libxrandr2", "libxkbcommon0", "libxkbcommon-x11-0",
    "gstreamer1.0-plugins-base", "gstreamer1.0-plugins-bad", "libopenh264-8",
    "libvo-aacenc0", "libspa-0.2-modules", "pipewire", "xdg-desktop-portal",
)


def build():
    if subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip() != "amd64":
        raise ValueError("the prototype requires a native amd64 Debian build")
    metadata = json.loads(subprocess.check_output([
        "cargo", "metadata", "--locked", "--format-version=1", "--no-deps"
    ], cwd=ROOT))
    desktop = next(p for p in metadata["packages"] if p["name"] == "desktop")
    artifacts = subprocess.check_output([
        "cargo", "build", "--locked", "--release", "-p", "desktop", "--features", "linux-recording",
        "--message-format=json-render-diagnostics"
    ], cwd=ROOT, text=True)
    binary, = [Path(row["executable"]) for row in map(json.loads, artifacts.splitlines())
               if row.get("package_id") == desktop["id"] and row.get("executable")
               and "linux-recording" in row["features"]]
    subprocess.run([sys.executable, "-B", HERE.parent / "font_notices.py", binary,
                    "--target", "x86_64-unknown-linux-gnu", "--check", NOTICES], check=True)
    return binary, desktop["version"]


def dependencies(work, binary):
    (work / "debian").mkdir()
    (work / "debian/control").write_text(f"Source: {NAME}\n")
    result = subprocess.check_output(
        ["dpkg-shlibdeps", "-O", "-e" + str(binary)], cwd=work, text=True)
    prefix = "shlibs:Depends="
    linked, = [line[len(prefix):] for line in result.splitlines() if line.startswith(prefix)]
    packages = {entry.split()[0] for entry in linked.split(", ")}
    if not {"libgstreamer1.0-0", "libpipewire-0.3-0t64"}.issubset(packages):
        raise ValueError("expected Debian 13 recording-enabled Lite binary")
    return ", ".join([linked, *RUNTIME])


def verify_tree(archive, option, directories, files):
    """Inspect dpkg's output before publishing it. Never extract archive paths."""
    raw = subprocess.check_output(["dpkg-deb", option, archive])
    pending = set(directories) | files.keys()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tree:
        for member in tree:
            if member.name not in pending:
                raise ValueError(f"unexpected or duplicate package entry: {member.name}")
            pending.remove(member.name)
            if (member.uid, member.gid) != (0, 0):
                raise ValueError(f"incorrect package ownership: {member.name}")
            if member.name in directories:
                if not member.isdir() or member.mode != 0o755:
                    raise ValueError(f"invalid package directory: {member.name}")
                continue
            source, mode = files[member.name]
            if not member.isfile() or member.mode != mode or member.size != source.stat().st_size:
                raise ValueError(f"invalid package file: {member.name}")
            with source.open("rb") as expected, tree.extractfile(member) as actual:
                if hashlib.file_digest(expected, "sha256").digest() != hashlib.file_digest(actual, "sha256").digest():
                    raise ValueError(f"package contents changed: {member.name}")
    if pending:
        raise ValueError(f"missing package entries: {sorted(pending)}")


def cargo_notices():
    return subprocess.check_output([
        sys.executable, "-B", HERE.parent / "cargo_notices.py", "--notices", "Debian",
        "--check", ROOT / "docs/measurements/lite-cargo-evidence.json"
    ], cwd=ROOT)


def third_party_notices(font, cargo):
    # Minimal Debian installations often retain only the standard copyright
    # file under /usr/share/doc. Include the texts, without relying on links.
    return (b"RustStudio Lite local prototype\n"
            b"Third-party notices for embedded fonts and Rust dependencies.\n"
            b"These terms apply to their respective components.\n\n"
            + font + b"\n\n" + cargo)


def verify_archive(archive, binary, entry, control, cargo, copyright_file):
    verify_tree(archive, "--ctrl-tarfile", {"."}, {"./control": (control, 0o644)})
    verify_tree(archive, "--fsys-tarfile",
                {".", "./usr", "./usr/bin", "./usr/share", "./usr/share/applications",
                 "./usr/share/doc", f"./usr/share/doc/{NAME}"},
                {f"./usr/bin/{NAME}": (binary, 0o755),
                 f"./usr/share/applications/{NAME}.desktop": (entry, 0o644),
                 f"./usr/share/doc/{NAME}/{NOTICES.name}": (NOTICES, 0o644),
                 f"./usr/share/doc/{NAME}/{cargo.name}": (cargo, 0o644),
                 f"./usr/share/doc/{NAME}/copyright": (copyright_file, 0o644)})


def package(binary, version, output, epoch):
    output = output.absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        work = Path(tmp)
        tree = work / NAME
        installed = tree / "usr/bin" / NAME
        entry = tree / "usr/share/applications" / (NAME + ".desktop")
        notice = tree / "usr/share/doc" / NAME / NOTICES.name
        for path in (tree / "DEBIAN", installed.parent, entry.parent, notice.parent):
            path.mkdir(parents=True)
        shutil.copyfile(binary, installed)
        shutil.copyfile(NOTICES, notice)
        cargo = work / "CARGO-NOTICES.txt"
        cargo.write_bytes(cargo_notices())
        shutil.copyfile(cargo, notice.parent / cargo.name)
        copyright_file = work / "copyright"
        copyright_file.write_bytes(third_party_notices(NOTICES.read_bytes(), cargo.read_bytes()))
        shutil.copyfile(copyright_file, notice.parent / copyright_file.name)
        shutil.copyfile(HERE / entry.name, entry)
        subprocess.run(["desktop-file-validate", entry], check=True)
        depends = dependencies(work, installed)
        # Debian Installed-Size uses KiB rounded up for each file plus
        # one KiB for each directory in the data archive.
        size = sum(1 if path.is_dir() else (path.stat().st_size + 1023) // 1024
                   for path in tree.rglob("*") if path != tree / "DEBIAN")
        (tree / "DEBIAN/control").write_text(f"""Package: {NAME}
Version: {version}~prototype1
Architecture: amd64
Section: video
Priority: optional
Maintainer: RustStudio local build <root@localhost>
Installed-Size: {size}
Depends: {depends}
Description: RustStudio Lite local recording prototype
 Preview and record a screen or window with system H.264 and AAC codecs.
 Requires a desktop portal backend supporting ScreenCast and a working
 PipeWire session manager. For local testing only.
""")
        # Preserve executable and readable modes even with a private umask.
        for path in [tree, *tree.rglob("*")]:
            path.chmod(0o755 if path.is_dir() or path == installed else 0o644)
            os.utime(path, (epoch, epoch))
        archive = work / "lite.deb"
        subprocess.run(["dpkg-deb", "--build", "--root-owner-group", "-Zxz", "-z6",
                        "--threads-max=1", tree, archive], check=True, stdout=sys.stderr,
                       env=dict(os.environ, SOURCE_DATE_EPOCH=str(epoch)))
        verify_archive(archive, binary, HERE / entry.name, tree / "DEBIAN/control", cargo, copyright_file)
        expected = f"RustStudio Lite {version} (linux x86_64) recording=enabled\n"
        if subprocess.check_output([installed, "--version"], timeout=10) != expected.encode():
            raise ValueError(f"Expected packaged executable to report {expected.rstrip()}")
        os.link(archive, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new .deb file in an existing directory")
    args = parser.parse_args()
    if args.output.suffix != ".deb":
        parser.error("choose a new .deb filename")
    epoch = os.getenv("SOURCE_DATE_EPOCH") or subprocess.check_output(
        ["git", "log", "-1", "--format=%ct"], cwd=ROOT, text=True).strip()
    binary, version = build()
    package(binary, version, args.output, int(epoch))
    print(f"{args.output}: {args.output.stat().st_size} bytes")


if __name__ == "__main__":
    main()
