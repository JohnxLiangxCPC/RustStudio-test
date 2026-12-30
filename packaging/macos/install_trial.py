"""Test an Apple Silicon Lite installation, failed replacement and removal in a temporary profile."""

import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile

import build


def move(source, destination):
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    source.rename(destination)


def extract(archive, destination, expected):
    if hashlib.sha256(archive.read_bytes()).hexdigest() != expected["sha256"]:
        raise ValueError("ZIP differs from the locally verified build")
    destination.mkdir()
    subprocess.run(["/usr/bin/ditto", "-x", "-k", archive, destination], check=True)
    app = destination / build.APP
    if set(destination.iterdir()) != {app}:
        raise ValueError("Unexpected extraction root")
    return app


def signature(app):
    return subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--verbose=4", app],
                          capture_output=True, timeout=30, env=dict(os.environ, LC_ALL="C", LANG="C"))


def verify_rejection(app, result):
    # codesign can put the summary on stderr and the changed file on stdout.
    prefix = b"file modified: "
    paths = [Path(os.fsdecode(line[len(prefix):]))
             for stream in (result.stdout, result.stderr)
             for line in stream.splitlines() if line.startswith(prefix)]
    if (result.returncode != 1 or len(paths) != 1 or not paths[0].is_absolute()
            or not paths[0].is_file() or not paths[0].samefile(app / build.RUST)):
        raise ValueError(f"Expected codesign rejection for the modified notice "
                         f"(status {result.returncode}, modified entries {len(paths)})")


def check_payload(app, expected):
    sizes = build.measure_app(app)
    for name, row in sizes["app_files"].items():
        original = expected["app_files"][name]
        if (row["logical"], row["sha256"]) != (original["logical"], original["sha256"]):
            raise ValueError(f"Installed file differs from verified build: {name}")
    return sizes


def verify(app, expected, home):
    sizes = check_payload(app, expected)
    signature(app).check_returncode()
    build.verify_version(app / build.PROGRAM, expected["version"], home=home)
    return sizes


def exercise(root, archive, expected):
    home = root / "試用帳戶"
    apps = home / "Applications"
    apps.mkdir(parents=True)
    app = apps / build.APP
    user = {home / "Movies/試錄.mp4": b"recording fixture",
            home / "Library/Application Support/RustStudio/lite.json": b"{}\n",
            apps / "other.txt": b"unrelated application data"}
    for path, data in user.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def check_user():
        for path, data in user.items():
            if path.is_symlink() or path.read_bytes() != data:
                raise ValueError("Unexpected change to user files")

    move(extract(archive, root / "first", expected), app)
    installed = verify(app, expected, home)
    check_user()

    # Damage only a second, disposable extraction. Never execute it.
    candidate = extract(archive, root / "second", expected)
    check_payload(candidate, expected)
    signature(candidate).check_returncode()
    resource = candidate / build.RUST
    body = resource.read_bytes()
    resource.write_bytes(bytes([body[0] ^ 1]) + body[1:])
    backup = root / "backup"
    move(app, backup)
    moved = False
    try:
        move(candidate, app)
        moved = True
        verify_rejection(app, signature(app))
    finally:
        if moved:
            move(app, root / "rejected")
        move(backup, app)
    restored = verify(app, expected, home)
    check_user()
    with tempfile.TemporaryDirectory(dir=home) as trash:
        move(app, Path(trash) / build.APP)
    if set(apps.iterdir()) != {apps / "other.txt"}:
        raise ValueError("Unexpected Applications contents after removal")
    check_user()
    return dict(installed=installed, restored=restored, modified_notice_rejected=True,
                removed=True, user_files_preserved=True)


def trial():
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise ValueError("Use a native Apple Silicon shell")
    program, version = build.build()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        archive = root / "Lite.zip"
        package = build.package(program, version, archive)
        return dict(package=package, os=platform.mac_ver()[0], **exercise(root, archive, package))


if __name__ == "__main__":
    print(json.dumps(trial(), indent=2))
