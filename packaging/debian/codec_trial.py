"""Check the two local GStreamer plugins with finite synthetic video and audio."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def encode(directory, root, env, module, encoder, pipeline, target, expected):
    plugin = directory / f"libgst{module}.so"
    if not plugin.is_file() or plugin.is_symlink():
        raise ValueError(f"missing local plugin {module}")
    info = subprocess.check_output(["gst-inspect-1.0", encoder], env=env, text=True, timeout=20)
    paths = re.findall(r"^\s*Filename\s+(.+)$", info, re.M)
    if paths != [str(plugin)]:
        raise ValueError(f"unexpected {encoder} plugin path {paths}")
    run = subprocess.run(["gst-launch-1.0", "-q", *pipeline.split(), "!", "filesink", f"location={target}"],
                         env=env, cwd=root, check=True, capture_output=True, text=True, timeout=30)
    stream, = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-count_frames", "-show_entries",
        "stream=codec_name,width,height,sample_rate,channels,nb_read_frames", "-of", "json", target
    ], cwd=root, timeout=30))["streams"]
    if any(stream.get(key) != value for key, value in expected.items()):
        raise ValueError(f"unexpected decoded {encoder} output {stream}")
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", target, "-f", "null", "-"],
                   cwd=root, check=True, timeout=30)
    return dict(plugin_sha256=hashlib.sha256(plugin.read_bytes()).hexdigest(),
                bytes=(root / target).stat().st_size, stream=stream,
                openh264_drain_diagnostics=run.stderr.count("cmInitParaError"),
                stderr_lines=len(run.stderr.splitlines()))


def trial(directory):
    directory = directory.resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = dict(os.environ, LC_ALL="C", GST_PLUGIN_PATH_1_0=str(directory),
                   GST_REGISTRY_1_0=str(root / "registry.bin"))
        video = encode(directory, root, env, "openh264", "openh264enc",
                       "videotestsrc num-buffers=30 ! video/x-raw,format=I420,width=1280,height=720,framerate=30/1 "
                       "! openh264enc bitrate=4000000 gop-size=30 enable-frame-skip=false",
                       "video.h264", dict(codec_name="h264", width=1280, height=720, nb_read_frames="30"))
        audio = encode(directory, root, env, "voaacenc", "voaacenc",
                       "audiotestsrc num-buffers=48 samplesperbuffer=1024 ! "
                       "audio/x-raw,format=S16LE,channels=2,rate=48000 ! voaacenc bitrate=128000 "
                       "! audio/mpeg,mpegversion=4,stream-format=adts",
                       "audio.aac", dict(codec_name="aac", sample_rate="48000", channels=2, nb_read_frames="48"))
        return dict(video=video, audio=audio)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="trusted directory holding the two local plugins")
    print(json.dumps(trial(parser.parse_args().directory), sort_keys=True))
