"""Check the two local GStreamer plugins with finite synthetic video and audio."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


SYSTEM = Path("/usr/lib/x86_64-linux-gnu/gstreamer-1.0")


def inspect_plugin(directory, env, module, encoder):
    plugin = directory / f"libgst{module}.so"
    if not plugin.is_file() or plugin.is_symlink():
        raise ValueError(f"missing local plugin {module}")
    info = subprocess.check_output(["gst-inspect-1.0", encoder], env=env, text=True, timeout=20)
    paths = re.findall(r"^\s*Filename\s+(.+)$", info, re.M)
    if paths != [str(plugin)]:
        raise ValueError(f"unexpected {encoder} plugin path {paths}")
    return hashlib.sha256(plugin.read_bytes()).hexdigest()


def encode(directory, root, env, module, encoder, pipeline, target, expected):
    digest = inspect_plugin(directory, env, module, encoder)
    run = subprocess.run(["gst-launch-1.0", "-q", *pipeline.split(), "!", "filesink", f"location={target}"],
                         env=env, cwd=root, check=True, capture_output=True, text=True, timeout=30)
    stream, = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-count_frames", "-show_entries",
        "stream=codec_name,width,height,sample_rate,channels,nb_read_frames", "-of", "json", target
    ], cwd=root, timeout=30))["streams"]
    if any(stream.get(key) != value for key, value in expected.items()):
        raise ValueError(f"unexpected decoded {encoder} output {stream}")
    decoded = subprocess.check_output(["ffmpeg", "-v", "error", "-xerror", "-i", target,
                                       "-f", "hash", "-hash", "sha256", "-"],
                                      cwd=root, text=True, timeout=30).strip()
    if not re.fullmatch(r"SHA256=[a-f0-9]{64}", decoded):
        raise ValueError("missing decoded stream digest")
    return dict(plugin_sha256=digest, decoded_sha256=decoded.split("=")[1],
                encoded_sha256=hashlib.sha256((root / target).read_bytes()).hexdigest(),
                bytes=(root / target).stat().st_size, stream=stream,
                openh264_drain_diagnostics=run.stderr.count("cmInitParaError"),
                stderr_lines=len(run.stderr.splitlines()))


def system_pair(env):
    return dict(video=inspect_plugin(SYSTEM, env, "openh264", "openh264enc"),
                audio=inspect_plugin(SYSTEM, env, "voaacenc", "voaacenc"))


def video_trial(directory, root, env, frames):
    return encode(directory, root, env, "openh264", "openh264enc",
                  f"videotestsrc num-buffers={frames} ! video/x-raw,format=I420,width=1280,height=720,framerate=30/1 "
                  "! openh264enc bitrate=4000000 gop-size=30 enable-frame-skip=false",
                  "video.h264", dict(codec_name="h264", width=1280, height=720, nb_read_frames=str(frames)))


def compare_drain(original, candidate):
    """Compare separate, trusted plugin builds across the first two GOP boundaries."""
    rows = {}
    for label, directory in (("original", original), ("candidate", candidate)):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean = {key: value for key, value in os.environ.items() if not key.startswith("GST_")}
            directory = directory.resolve(strict=True)
            env = dict(clean, LC_ALL="C", GST_REGISTRY_1_0=str(root / "registry.bin"),
                       GST_PLUGIN_PATH_1_0=str(directory))
            rows[label] = {n: video_trial(directory, root, env, n) for n in (1, 2, 29, 30, 31, 59, 60, 61)}
    for n, before in rows["original"].items():
        after = rows["candidate"][n]
        if before["plugin_sha256"] == after["plugin_sha256"]:
            raise ValueError("expected distinct OpenH264 builds")
        if before["openh264_drain_diagnostics"] != 1 or after["openh264_drain_diagnostics"]:
            raise ValueError(f"unexpected drain diagnostics for {n} frames")
        if any(before[key] != after[key] for key in ("bytes", "stream", "encoded_sha256", "decoded_sha256")):
            raise ValueError(f"OpenH264 output changed for {n} frames")
    return rows


def trial(directory, *, coexist=False):
    directory = directory.resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        registry = root / "registry.bin"
        clean = {key: value for key, value in os.environ.items() if not key.startswith("GST_")}
        baseline = dict(clean, LC_ALL="C", GST_REGISTRY_1_0=str(registry))
        if coexist:
            if directory == SYSTEM.resolve():
                raise ValueError("expected a distinct private plugin directory")
            before = system_pair(baseline)
            if not registry.is_file() or not registry.stat().st_size:
                raise ValueError("system inspection did not populate the shared test registry")
        env = dict(baseline, GST_PLUGIN_PATH_1_0=str(directory))
        video = video_trial(directory, root, env, 30)
        audio = encode(directory, root, env, "voaacenc", "voaacenc",
                       "audiotestsrc num-buffers=48 samplesperbuffer=1024 ! "
                       "audio/x-raw,format=S16LE,channels=2,rate=48000 ! voaacenc bitrate=128000 "
                       "! audio/mpeg,mpegversion=4,stream-format=adts",
                       "audio.aac", dict(codec_name="aac", sample_rate="48000", channels=2, nb_read_frames="48"))
        result = dict(video=video, audio=audio)
        if coexist:
            if not registry.is_file() or system_pair(baseline) != before:
                raise ValueError("system plugins changed after the private encoder trial")
            result["system_plugins"] = before
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="trusted directory holding the two local plugins")
    parser.add_argument("--coexist", action="store_true",
                        help="prime the test registry with Debian amd64 system plugins and recheck them afterwards")
    parser.add_argument("--compare-drain", type=Path, metavar="ORIGINAL",
                        help="compare the affected OpenH264 build with the candidate at multiple stream lengths")
    parser.add_argument("--require-clean-openh264", action="store_true",
                        help="fail if cmInitParaError occurred during the OpenH264 trial")
    args = parser.parse_args()
    report = trial(args.directory, coexist=args.coexist)
    if args.compare_drain:
        report["drain"] = compare_drain(args.compare_drain, args.directory)
    print(json.dumps(report, sort_keys=True))
    if (args.require_clean_openh264 or args.compare_drain) and report["video"]["openh264_drain_diagnostics"]:
        parser.error("unexpected cmInitParaError in the candidate")
