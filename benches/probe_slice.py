"""Check the probe's scheduling request on generated stereo inputs, without a portal."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import subprocess as sp
import tempfile
import time

from capture_slice import read_slice, SHORT_NS
from pipewire_audio import verify_private
from worker_trace_pair import NODES, PORTS, REMOTE, stop, wait_for


def observe(proc):
    leader = Path("/proc") / str(proc.pid)
    workers = [t for t in (leader/"task").iterdir() if (t/"comm").read_text().strip() == "pipewire-audio"]
    if len(workers) != 1:
        raise ValueError("expected a single capture thread")
    worker, = workers
    for task in (worker, leader):
        tid = int(task.name)
        if os.sched_getscheduler(tid) != os.SCHED_OTHER or os.getpriority(os.PRIO_PROCESS, tid) != 0:
            raise ValueError("expected ordinary nice 0 scheduling")
    return [read_slice((t/"sched").read_text()) for t in (worker, leader)]


def calibration(path):
    """One private stereo reference, microphone lagging system by 2 ms."""
    from audio_pulses import BURST, RATE
    import struct
    import wave

    block = bytearray(4*RATE)
    for i, sample in enumerate(BURST):
        struct.pack_into("<h", block, 4*(RATE//2+i), sample)
        struct.pack_into("<h", block, 4*(RATE//2+i+96)+2, sample)
    with wave.open(str(path), "wb") as f:
        f.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
        f.writeframes(block*5)


def trial(cli, *, short, fixed, frames, trace, pulses=False):
    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        root = Path(directory)
        env = dict(PATH=os.environ["PATH"], LC_ALL="C", HOME=directory, XDG_RUNTIME_DIR=directory,
                   XDG_CONFIG_HOME=directory, PIPEWIRE_RUNTIME_DIR=directory, PIPEWIRE_REMOTE=REMOTE)

        def start(*command, output=sp.DEVNULL):
            child = sp.Popen(command, cwd=root, env=env, stdout=output, stderr=sp.DEVNULL)
            stack.callback(stop, child)
            return child

        def run(*command):
            verify_private(env, directory)
            return sp.check_output(command, cwd=root, env=env, timeout=4, stderr=sp.DEVNULL)

        def nodes():
            found = {}
            for obj in json.loads(run("pw-dump")):
                if obj["type"] != "PipeWire:Interface:Node":
                    continue
                props = obj["info"]["props"]
                name = props.get("node.name")
                if name in NODES:
                    if name in found or props.get("node.latency") != f"{frames}/48000":
                        raise ValueError("unexpected probe latency request")
                    found[name] = obj["id"]
            return found if len(found) == len(NODES) else None

        def connect(source, target):
            for side in ("_FL", "_FR"):
                run("pw-link", source+side, target+side)

        config = Path(__file__).resolve().with_name("pipewire-audio.conf")
        if pulses:
            # Fixed microphone selection requires a source. A normal output
            # monitor would correctly be rejected by the capture worker.
            definition = config.read_text().replace("media.class = Audio/Sink", "media.class = Audio/Source/Virtual")
            config = root/"calibration.conf"
            config.write_text(definition)
        daemon = start("pipewire", "-c", config)
        wait_for(daemon, (root/REMOTE).is_socket)
        run("pw-metadata", "-n", "settings", "0", "clock.force-quantum", "512" if pulses else "128")
        if pulses:
            source = root/"calibration.wav"
            calibration(source)
            player = start("pw-play", "--target", "0", source)

            def playback():
                return next((v["id"] for v in json.loads(run("pw-dump"))
                             if v["type"] == "PipeWire:Interface:Node"
                             and v["info"]["props"].get("node.name") == "pw-play"), None)

            run("pw-cli", "set-param", str(wait_for(player, playback)), "PortConfig", PORTS.replace("Input", "Output"))
        else:
            connect("tone-player:capture", "test-output:playback")
        flags = ["--short-audio-slice"] if short else []
        if fixed:
            flags.append("--same-microphone")
        if frames != 960:
            flags.extend(["--audio-frames", str(frames)])
        if pulses:
            flags.append("--trace-pulses")
        if trace:
            flags.append("--trace-gaps")
        log = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
        proc = start(cli, "probe-audio", "--system-and-mic", "--seconds", "3", *flags, output=log)
        graph = wait_for(proc, nodes)
        for node in graph.values():
            run("pw-cli", "set-param", str(node), "PortConfig", PORTS)
        if pulses:
            objects = json.loads(run("pw-dump"))
            adapter, = [obj["id"] for obj in objects if obj["type"] == "PipeWire:Interface:Node"
                        and obj["info"]["props"].get("node.name") == "test-output"]
            ports = {(props["port.direction"], props["audio.channel"]): str(obj["id"])
                     for obj in objects if obj["type"] == "PipeWire:Interface:Port"
                     and (props := obj["info"]["props"]).get("node.id") == adapter}
            for node, side in zip(NODES, ("FL", "FR"), strict=True):
                for port in ("FL", "FR"):
                    run("pw-link", ports["out", side], node+":input_"+port)
            for side in ("FL", "FR"):
                run("pw-link", "pw-play:output_"+side, ports["in", side])
        else:
            connect("test-output:monitor", "ruststudio-system:input")
            connect("tone-mic:capture", "ruststudio-mic:input")
        time.sleep(.35)
        worker, leader = observe(proc)
        if worker != (SHORT_NS if short else leader):
            raise ValueError("unexpected worker time slice")
        time.sleep(.3)
        if observe(proc) != [worker, leader]:
            raise ValueError("changed scheduling configuration")
        if proc.wait(timeout=10):
            raise ValueError("private dual-input probe failed")
        log.seek(0)
        text = log.read()
        labels = re.findall(r"^PipeWire audio worker CPU time slice: (.*)$", text, re.M)
        if labels != (["500 us"] if short else []):
            raise ValueError("incorrect scheduling disclosure")
        missing, = re.findall(r"^Both inputs missing: (\d+) stereo frames$", text, re.M)
        peak, = re.findall(r"^limited mix peak (\d+\.\d+)$", text, re.M)
        if not 0 < float(peak) <= 1 or int(missing) >= 3*48000:
            raise ValueError("no usable generated audio")
        result = dict(short=short, fixed=fixed, frames=frames, trace=trace, worker_ns=worker, leader_ns=leader,
                      shared_missing=int(missing))
        if pulses:
            pairs = re.findall(r"^Pulse pair (\d+): system (\d+), microphone (\d+)$", text, re.M)
            if [int(i) for i, _, _ in pairs] != [0, 1, 2] or any(int(b)-int(a) != 96 for _, a, b in pairs):
                raise ValueError(f"calibration pulse lag or coverage changed: {pairs}")
            result["lag_frames"] = [int(b)-int(a) for _, a, b in pairs]
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    cli = parser.parse_args().cli.resolve(strict=True)
    rows = [trial(cli, short=short, fixed=fixed, frames=size, trace=trace)
            for short, fixed, size, trace in [(False, False, 960, False), (True, False, 960, False),
                                               (True, True, 1024, True), (False, False, 960, False)]]
    rows.append(trial(cli, short=True, fixed=True, frames=2048, trace=True, pulses=True))
    if len({r["leader_ns"] for r in rows}) != 1 or rows[0]["leader_ns"] <= SHORT_NS:
        raise ValueError("need a stable inherited time slice above 500 us")
    print(json.dumps(rows))
