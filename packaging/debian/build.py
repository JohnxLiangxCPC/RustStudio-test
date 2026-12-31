"""Build a local Debian 13 amd64 Lite test package, without installing it."""

import argparse
from contextlib import contextmanager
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


def section_hashes(binary, directory):
    """Extract from a read-only input. objcopy needs a separate ELF output too."""
    sections = (".text", ".rodata", ".dynsym", ".dynstr")
    directory.mkdir()
    args = ["objcopy"]
    for section in sections:
        args.extend(["--dump-section", f"{section}={directory / section}"])
    subprocess.run([*args, binary, directory / "copy"], check=True)
    result = {}
    for section in sections:
        path = directory / section
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"missing ELF section {section}")
        with path.open("rb") as source:
            result[section] = hashlib.file_digest(source, "sha256").hexdigest()
    return result


@contextmanager
def payload(binary, *, keep_symbols=False):
    """Strip only a disposable packaging copy. Never rewrite Cargo's output."""
    if keep_symbols:
        yield binary
        return
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        output = work / "desktop"
        subprocess.run(["strip", "--strip-all", "-o", output, binary], check=True)
        if (output.stat().st_size > binary.stat().st_size
                or section_hashes(binary, work / "original") != section_hashes(output, work / "stripped")):
            raise ValueError("stripped program grew or changed a required ELF section")
        yield output


def dependencies(work, binary, plugins=()):
    (work / "debian").mkdir()
    (work / "debian/control").write_text(f"Source: {NAME}\n")
    result = subprocess.check_output(
        ["dpkg-shlibdeps", "-O", *("-e" + str(path) for path in (binary, *plugins))], cwd=work, text=True)
    prefix = "shlibs:Depends="
    linked, = [line[len(prefix):] for line in result.splitlines() if line.startswith(prefix)]
    packages = {entry.split()[0] for entry in linked.split(", ")}
    if not {"libgstreamer1.0-0", "libpipewire-0.3-0t64"}.issubset(packages):
        raise ValueError("expected Debian 13 recording-enabled Lite binary")
    runtime = RUNTIME
    if plugins:
        if not {"libopenh264-8", "libvo-aacenc0"}.issubset(packages) or "gstreamer1.0-plugins-bad" in packages:
            raise ValueError("expected two system codec libraries without the full plugin collection")
        runtime = [name for name in runtime if name != "gstreamer1.0-plugins-bad" and name not in packages]
    return ", ".join([linked, *runtime])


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


def verify_archive(archive, files, control):
    verify_tree(archive, "--ctrl-tarfile", {"."}, {"./control": (control, 0o644)})
    directories = {"./" + str(parent) for key in files for parent in key.parents if parent != Path(".")}
    verify_tree(archive, "--fsys-tarfile", directories | {"."},
                {"./" + str(key): value for key, value in files.items()})


def package(binary, version, output, epoch, *, plugin_sources=None):
    output = output.absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        work = Path(tmp)
        tree = work / NAME
        (tree / "DEBIAN").mkdir(parents=True)
        program = Path("usr/bin", NAME)
        entry = Path("usr/share/applications", NAME + ".desktop")
        doc = Path("usr/share/doc", NAME)
        cargo = work / "CARGO-NOTICES.txt"
        cargo.write_bytes(cargo_notices())
        copyright_file = work / "copyright"
        body = third_party_notices(NOTICES.read_bytes(), cargo.read_bytes())
        files = {entry: (HERE / entry.name, 0o644), doc / NOTICES.name: (NOTICES, 0o644),
                 doc / cargo.name: (cargo, 0o644), doc / "copyright": (copyright_file, 0o644)}
        modules = []
        suffix = "~prototype1"
        if plugin_sources is not None:
            import local_plugins

            plugins, notices = local_plugins.rebuild(*plugin_sources, work)
            if set(plugins) != {"libgstopenh264.so", "libgstvoaacenc.so"} or not notices:
                raise ValueError("expected both codec plugins and notices")
            launcher = work / "launcher"
            launcher.write_bytes(local_plugins.LAUNCHER)
            files[program] = (launcher, 0o755)
            program = local_plugins.PROGRAM
            for filename, path in plugins.items():
                files[local_plugins.DIRECTORY / filename] = (path, 0o644)
                modules.append(tree / local_plugins.DIRECTORY / filename)
            body += b"\n\n" + notices
            suffix = "~prototype1+localcodecs2"
        files[program] = (binary, 0o755)
        copyright_file.write_bytes(body)
        for key, (source, mode) in files.items():
            (tree / key).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, tree / key)
            (tree / key).chmod(mode)
        installed = tree / program
        subprocess.run(["desktop-file-validate", tree / entry], check=True)
        depends = dependencies(work, installed, modules)
        # Debian Installed-Size uses KiB rounded up for each file plus
        # one KiB for each directory in the data archive.
        size = sum(1 if path.is_dir() else (path.stat().st_size + 1023) // 1024
                   for path in tree.rglob("*") if path != tree / "DEBIAN")
        (tree / "DEBIAN/control").write_text(f"""Package: {NAME}
Version: {version}{suffix}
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
            if path.is_dir():
                path.chmod(0o755)
            elif path == tree / "DEBIAN/control":
                path.chmod(0o644)
            os.utime(path, (epoch, epoch))
        archive = work / "lite.deb"
        subprocess.run(["dpkg-deb", "--build", "--root-owner-group", "-Zxz", "-z6",
                        "--threads-max=1", tree, archive], check=True, stdout=sys.stderr,
                       env=dict(os.environ, SOURCE_DATE_EPOCH=str(epoch)))
        verify_archive(archive, files, tree / "DEBIAN/control")
        expected = f"RustStudio Lite {version} (linux x86_64) recording=enabled\n"
        if subprocess.check_output([installed, "--version"], timeout=10) != expected.encode():
            raise ValueError(f"Expected packaged executable to report {expected.rstrip()}")
        os.link(archive, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new .deb file in an existing directory")
    parser.add_argument("--local-plugins", type=Path, nargs=2, metavar=("DEB", "SOURCE"),
                        help="local trial only, rebuild the reviewed pair from trusted APT sources")
    parser.add_argument("--keep-symbols", action="store_true",
                        help="package the original Cargo executable for diagnostics")
    args = parser.parse_args()
    if args.output.suffix != ".deb":
        parser.error("choose a new .deb filename")
    epoch = os.getenv("SOURCE_DATE_EPOCH") or subprocess.check_output(
        ["git", "log", "-1", "--format=%ct"], cwd=ROOT, text=True).strip()
    binary, version = build()
    with payload(binary, keep_symbols=args.keep_symbols) as program:
        package(program, version, args.output, int(epoch), plugin_sources=args.local_plugins)
    print(f"{args.output}: {args.output.stat().st_size} bytes")


if __name__ == "__main__":
    main()
