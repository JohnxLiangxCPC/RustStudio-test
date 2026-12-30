"""Build the two reviewed GStreamer plugins for a local Debian 13 trial only."""

import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess

import plugin_inputs
import plugin_notices


# Canonical inventory in docs/measurements/debian-plugin-notices-20261229.json.
INVENTORY = "b2900a4ae51ad9398f63f8cd18109bbc4cbe1479f71c095b8c6bec8524888ff6"
NAMES = ("openh264", "voaacenc")
PRIVATE = Path("usr/lib/ruststudio-lite")
DIRECTORY = PRIVATE / "gstreamer-1.0"
PROGRAM = PRIVATE / "desktop"
LAUNCHER = b"""#!/bin/sh
export GST_PLUGIN_PATH_1_0=/usr/lib/ruststudio-lite/gstreamer-1.0
exec /usr/lib/ruststudio-lite/desktop "$@"
"""


def review(deb, source):
    inventory = plugin_notices.inspect(deb, source)
    digest = hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
    if digest != INVENTORY:
        raise ValueError("review changed Debian plugin sources, binaries and notices")
    return inventory


def compiler_environment(source, build):
    # Ninja normally supplies relative paths to __FILE__. Other build layouts
    # can use absolute names. Normalize both without changing source lookup.
    roots = (source, os.path.relpath(source, build))
    flags = shlex.join([f"-ffile-prefix-map={root}/=gst-plugins-bad1.0/" for root in roots])
    env = os.environ.copy()
    for name in ("CFLAGS", "CXXFLAGS"):
        env[name] = f"{env.get(name, '')} {flags}".strip()
    return env


def rebuild(deb, source, work):
    """Use only a trusted source checkout extracted by APT in a disposable builder."""
    source = source.resolve(strict=True)
    inventory = review(deb, source)
    build = work.resolve(strict=True) / "plugin-build"
    if build.exists():
        raise FileExistsError(build)
    env = compiler_environment(source, build)
    subprocess.run(["meson", "setup", build, source, "--buildtype=release", "--wrap-mode=nodownload",
                    "-Dauto_features=disabled", "-Dopenh264=enabled", "-Dvoaacenc=enabled"], check=True, env=env)
    targets = [Path("ext", name, f"libgst{name}.so") for name in NAMES]
    subprocess.run(["ninja", "-C", build, *targets], check=True, env=env)
    plugins = {}
    for name, target in zip(NAMES, targets):
        record = plugin_inputs.collect(build, source, name, inventory["plugins"][name])
        path = build / target
        if record["unobserved"] or path.is_symlink() or not path.is_file():
            raise ValueError(f"unexpected plugin build inputs or output for {name}")
        plugins[target.name] = path
    if inventory != review(deb, source):
        raise ValueError("plugin source inventory changed during build")
    # Keep the Debian text plus the file-specific license headers in the
    # combined copyright file, including under dpkg documentation filters.
    notices = [b"Local test build only. GStreamer gst-plugins-bad1.0 " + inventory["version"].encode(),
               (source / "debian/copyright").read_bytes()]
    for name in NAMES:
        for relative in sorted(inventory["plugins"][name]["files"]):
            # Include the complete file to avoid accidentally truncating its license.
            notices.extend([relative.encode(), (source / relative).read_bytes()])
    return plugins, b"\n\n".join(notices)
