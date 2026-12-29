"""Record a test pattern and two tones across a real Linux CLI input retry."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess as sp
import tempfile
import time

from recording_content import check_boundaries, check_timeline, decode_stereo_frames, probe
from worker_trace_pair import NODES, PORTS, REMOTE, stop, wait_for

HERE = Path(__file__).resolve().parent
VIDEO = HERE.parent / "backends/studio-platform/tests/fixtures/test-pattern.conf"
SECONDS = 5


def inspect(folder, fps, pictures):
    paths = sorted(folder.glob("*.mp4"))
    if not paths or [p.name for p in paths] != [f"{i:05d}.mp4" for i in range(1, len(paths)+1)]:
        raise ValueError("missing, partial or misnumbered MP4")
    step = 48000 // fps
    segments = []
    for index, path in enumerate(paths):
        data = probe(path, "-show_packets", "-show_entries",
                     "packet=stream_index,pts,dts,duration,flags:stream=time_base,codec_name")
        if ([s["codec_name"] for s in data["streams"]] != ["h264", "aac"]
                or "K" not in next(p["flags"] for p in data["packets"] if p["stream_index"] == 0)):
            raise ValueError("expected independent AVC and AAC segments")
        counts = [sum(p["stream_index"] == i for p in data["packets"]) for i in (0, 1)]
        segment = dict(video_packets=counts[0], audio_packets=counts[1])
        check_timeline(data, segment, video_step=step)
        segments.append(segment)
        video = sp.check_output(["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-i", path,
                                 "-map", "0:v:0", "-vf", "scale=16:9:flags=area,format=gray",
                                 "-fps_mode", "passthrough", "-f", "rawvideo", "-"], timeout=20)
        if len(video) != counts[0] * 144:
            raise ValueError("decoded video length")
        for j in range(counts[0]):
            image = video[144*j:144*(j+1)]
            lead = index == 0 and j < fps//30
            if (lead and max(image) > 32) or (not lead and max(image)-min(image) < 64):
                raise ValueError("invalid black lead or missing video pattern")
    check_boundaries(segments, video_step=step)
    if sum(s["video_packets"] for s in segments) != pictures + fps//30:
        raise ValueError("picture count disagrees with CLI")
    audio = decode_stereo_frames(folder, pictures * step, segments)
    weak = {}
    for mode in ("independent", "continuous"):
        weak[mode] = [[len(audio[mode][src][side]) for side in ("left", "right")]
                      for src in ("system", "microphone")]
    if any(count >= audio["windows"] // 2 for pair in weak["continuous"] for count in pair):
        raise ValueError("expected both tones on each speaker")
    return dict(segments=len(paths), pictures=pictures, windows=audio["windows"], weak=weak)


def trial(cli, portal, fps, row):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        (root / "video").mkdir(mode=0o700)
        config = root / "audio.conf"
        config.write_text((HERE / "pipewire-audio.conf").read_text().replace("440.0", "660.0", 1))

        def start(args, env, log=sp.DEVNULL):
            proc = sp.Popen(args, cwd=root, env=env, stdin=sp.DEVNULL, stdout=log, stderr=log)
            stack.callback(stop, proc)
            return proc

        def run(env, *args):
            return sp.check_output(args, env=env, cwd=root, timeout=5, text=True)

        def server(config, directory, remote):
            env = dict(os.environ, XDG_RUNTIME_DIR=str(directory), XDG_CONFIG_HOME=str(directory),
                       PIPEWIRE_REMOTE=remote, PIPEWIRE_RUNTIME_DIR=str(directory), LC_ALL="C")
            daemon = start(["pipewire", "-c", config], env)
            wait_for(daemon, (directory / remote).is_socket)
            return env

        def nodes(env):
            return {o["info"]["props"]["node.name"]: (o["id"], o["info"]["props"]["object.serial"])
                    for o in json.loads(run(env, "pw-dump")) if o["type"] == "PipeWire:Interface:Node"}

        row["stage"] = "servers"
        audio = server(config, root, REMOTE)
        video = server(VIDEO, root / "video", "pipewire-0")
        pattern = nodes(video)["studio-mock"][0]
        mic = nodes(audio)["tone-mic"]

        def link(source, target, *opts):
            for side in ("FL", "FR"):
                run(audio, "pw-link", *opts, source+"_"+side, target+"_"+side)

        link("tone-player:capture", "test-output:playback")
        folder = root / "first"
        log = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
        proc = start(["dbus-run-session", "--", portal, cli, str(pattern), str(SECONDS),
                      "retry-fixed-mic", folder, "1", f"720p{fps}"], audio, log)

        def wait(read, seconds=10):
            end = time.monotonic() + seconds
            while proc.poll() is None and time.monotonic() < end:
                result = read()
                if result:
                    return result
                time.sleep(.02)
            raise RuntimeError("recording exited early or graph timeout")

        def connect(previous=None):
            def ready():
                graph = nodes(audio)
                if set(NODES) <= graph.keys() and graph[NODES[1]][1] != previous:
                    return graph
            graph = wait(ready)
            if graph["tone-mic"] != mic:
                raise ValueError("synthetic microphone changed")
            for name in NODES:
                run(audio, "pw-cli", "set-param", str(graph[name][0]), "PortConfig", PORTS)
            link("test-output:monitor", "ruststudio-system:input")
            link("tone-mic:capture", "ruststudio-mic:input")
            def ports(flag, name):
                return [s.strip() for s in run(video, "pw-link", flag).splitlines()
                        if s.strip().startswith(name+":")]
            target, = wait(lambda: ports("-i", "ruststudio-probe"))
            source, = ports("-o", "studio-mock")
            run(video, "pw-link", source, target)
            return graph[NODES[1]][1]

        try:
            row["stage"] = "first"
            serial = connect()
            row["stage"] = "publish"
            first = folder / "00001.mp4"
            wait(first.is_file)
            saved = hashlib.sha256(first.read_bytes()).digest()
            link("tone-mic:capture", "ruststudio-mic:input", "-d")
            row["stage"] = "retry"
            connect(serial)
            row["stage"] = "finish"
            if proc.wait(timeout=20):
                raise RuntimeError("recorder failed")
            if hashlib.sha256(first.read_bytes()).digest() != saved:
                raise ValueError("published segment changed")
            log.seek(0)
            text = log.read()
            row["stage"] = "report"
            submitted, remaining = map(int, re.findall(r"^Retry after (\d+) submitted frames, up to (\d+) s\.", text, re.M)[0])
            if (not fps//2 <= submitted < SECONDS*fps or remaining != SECONDS-(submitted+fps-1)//fps
                    or text.count("Retry after ") != 1 or "Recovery completed separately." not in text
                    or "Retry requires the original PipeWire microphone." not in text):
                raise ValueError("retry policy or remaining duration")
            pictures = remaining * fps
            slots, peak, slot = re.findall(r"^Playout wake: (\d+) slots, .*?peak ([\d.]+) ms at slot (\d+)", text, re.M)[-1]
            if int(slots) != pictures or int(slot) >= pictures:
                raise ValueError("retry playout slots")
            row.update(peak_ms=float(peak), slot=int(slot), remaining=remaining, submitted=submitted)
            for name in ("system", "microphone"):
                got, total, lost = map(int, re.findall(rf"^{name}: (\d+)/(\d+) aligned frames, missing (\d+)", text, re.M)[-1])
                if got+lost != total or total != remaining*48000:
                    raise ValueError("wrong retry audio budget")
                row[name] = lost
            row["stage"] = "decode-first"
            row["initial"] = inspect(folder, fps, submitted)
            row["stage"] = "decode-retry"
            row["retry"] = inspect(root / "recovered", fps, pictures)
            row["stage"] = "complete"
        except Exception:
            log.seek(0)
            lines = [s[:200] for s in log.read().splitlines() if s and "cmInitParaError" not in s]
            row["diagnostic"] = lines[:3] + lines[-5:]
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    args = parser.parse_args()
    failures = 0
    for fps in (30, 60):
        row = dict(fps=fps, stage="start")
        try:
            trial(args.cli.resolve(strict=True), args.portal.resolve(strict=True), fps, row)
        except Exception as error:
            row.update(error=type(error).__name__, reason=str(error)[:200])
            failures += 1
        print("::notice::RECORD " + json.dumps(row, separators=(",", ":")), flush=True)
    raise SystemExit(failures)
