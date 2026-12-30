"""Build the two reviewed GStreamer plugins for a local Debian 13 trial only."""

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from copy import deepcopy

import plugin_inputs
import plugin_notices


# Canonical inventory in docs/measurements/debian-plugin-notices-20261229.json.
INVENTORY = "b2900a4ae51ad9398f63f8cd18109bbc4cbe1479f71c095b8c6bec8524888ff6"
ENCODER = "ext/openh264/gstopenh264enc.cpp"
CHANGE = (b"RustStudio local change, 2026-12-30. Removed the OpenH264 finish callback "
          b"that submitted a null frame. Based on the drain behavior of GStreamer 1.28.1.")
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


def remove_null_drain(body):
    """Only called for the pinned Debian 1.26.2 source after inventory review."""
    declaration = b"static GstFlowReturn gst_openh264enc_finish (GstVideoEncoder * encoder);\n"
    assignment = b"  video_encoder_class->finish = GST_DEBUG_FUNCPTR (gst_openh264enc_finish);\n"
    start = b"static GstFlowReturn\ngst_openh264enc_finish (GstVideoEncoder * encoder)\n{"
    end = b"static gboolean\nopenh264enc_element_init (GstPlugin * plugin)"
    if any(body.count(marker) != 1 for marker in (declaration, assignment, start, end)):
        raise ValueError("review changed OpenH264 finish callback")
    prefix, _, rest = body.partition(start)
    callback, found, suffix = rest.partition(end)
    if not found or callback.count(b"gst_openh264enc_handle_frame (encoder, NULL)") != 1:
        raise ValueError("unexpected OpenH264 drain implementation")
    return prefix.replace(declaration, b"").replace(assignment, b"") + end + suffix


def prepare_source(deb, original, destination, inventory):
    if destination.is_relative_to(original):
        raise ValueError("build outside the plugin source tree")
    shutil.copytree(original, destination, symlinks=True)
    path = destination / ENCODER
    original_digest = inventory["plugins"]["openh264"]["files"][ENCODER]["sha256"]
    if path.resolve(strict=True) != path or plugin_notices.sha(path) != original_digest:
        raise ValueError("unexpected OpenH264 source copy")
    updated = remove_null_drain(path.read_bytes())
    path.write_bytes(updated)
    expected = deepcopy(inventory)
    expected["plugins"]["openh264"]["files"][ENCODER]["sha256"] = hashlib.sha256(updated).hexdigest()
    if plugin_notices.inspect(deb, destination) != expected:
        raise ValueError("plugin files or licensing evidence changed beyond the drain correction")
    return expected


def rebuild(deb, source, work):
    """Use only a trusted source checkout extracted by APT in a disposable builder."""
    original = source.resolve(strict=True)
    reviewed = review(deb, original)
    work = work.resolve(strict=True)
    build = work / "plugin-build"
    if build.exists():
        raise FileExistsError(build)
    source = work / "plugin-source"
    inventory = prepare_source(deb, original, source, reviewed)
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
    if inventory != plugin_notices.inspect(deb, source) or reviewed != review(deb, original):
        raise ValueError("plugin source inventory changed during build")
    # Keep the Debian text plus the file-specific license headers in the
    # combined copyright file, including under dpkg documentation filters.
    notices = [b"Local test build only. GStreamer gst-plugins-bad1.0 " + inventory["version"].encode(),
               (source / "debian/copyright").read_bytes(), CHANGE]
    for name in NAMES:
        for relative in sorted(inventory["plugins"][name]["files"]):
            # Include the complete file to avoid accidentally truncating its license.
            notices.extend([relative.encode(), (source / relative).read_bytes()])
    return plugins, b"\n\n".join(notices)
