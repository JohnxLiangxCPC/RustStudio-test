"""Compare one release test binary with and without worker tracing on generated audio."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import signal
import subprocess as sp
import tempfile
import time

REMOTE = "ruststudio-audio-test"
NODES = ("ruststudio-system", "ruststudio-mic")
PORTS = ("{ direction: Input, mode: dsp, format: { mediaType: audio, "
         "mediaSubtype: raw, format: F32P, rate: 48000, channels: 2, position: [ FL, FR ] } }")


def stop(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=2)
        except sp.TimeoutExpired:
            child.kill()
            child.wait()


def wait_for(child, read):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and child.poll() is None:
        value = read()
        if value:
            return value
        time.sleep(.02)
    raise RuntimeError("private graph not ready")


def worker(proc):
    names = {str(t / "schedstat") for t in (proc / "task").iterdir()
             if (t / "comm").read_bytes().strip() == b"pipewire-audio"}
    opened = set()
    for fd in (proc / "fd").iterdir():
        try:
            opened.add(os.readlink(fd))
        except FileNotFoundError:
            continue
    found = names & opened
    if len(found) > 1:
        raise ValueError("ambiguous worker")
    return found.pop() if found else None


def sample(handle):
    start = time.monotonic_ns()
    values = tuple(map(int, os.pread(handle.fileno(), 128, 0).split()))
    end = time.monotonic_ns()
    if len(values) != 3 or min(values) < 0:
        raise ValueError("invalid schedstat")
    return start, end, values


def observe(probe):
    proc = Path("/proc") / str(probe.pid)
    path = wait_for(probe, lambda: worker(proc))
    with open(path, "rb") as handle:
        time.sleep(.1)
        start, lower, first = sample(handle)
        time.sleep(2)
        upper, end, last = sample(handle)
        if worker(proc) != path or any(a > b for a, b in zip(first, last)):
            raise ValueError("worker changed or counters reset")
    cpu, wait, slices = (b - a for a, b in zip(first, last))
    return lower, upper, dict(cpu_ns=cpu, wait_ns=wait, slices=slices,
                              inner_ns=upper-lower, outer_ns=end-start)


def counters(records, lower, upper):
    """Require uninterrupted observations of both followers inside the sample."""
    def number(item, key):
        value = item[key]
        if type(value) is not int or value < 0:
            raise ValueError("invalid counter")
        return value

    rows = []
    count = current = None
    for item in records:
        kind = item.get("type")
        if kind == "info":
            count = number(item, "count")
            current = None
        elif kind == "clock":
            stamp = number(item, "nsec")
            current = None
            if lower <= stamp <= upper:
                if count is None or item["rate"] != "1/48000":
                    raise ValueError("unmatched clock")
                current = {}
                rows.append((stamp, count, number(item, "id"), current))
            count = None
        elif kind == "follower" and current is not None and item["name"] in NODES:
            name = item["name"]
            if name in current:
                raise ValueError("duplicate follower")
            current[name] = (number(item, "id"), number(item, "xrun_count"))
    if len(rows) < 2:
        raise ValueError("no complete interval")
    for (t, n, clk, a), (u, m, other, b) in zip(rows, rows[1:]):
        if u <= t or m != n + 1 or clk != other:
            raise ValueError("profiler discontinuity")
        for name in NODES:
            if a[name][0] != b[name][0] or a[name][1] > b[name][1]:
                raise ValueError("follower discontinuity")
    return dict(cycles=len(rows), span_ns=rows[-1][0]-rows[0][0],
                **{key: rows[-1][3][name][1] - rows[0][3][name][1]
                   for key, name in zip(("system", "microphone"), NODES)})


def parse_audio(text):
    pattern = r"pair polls (\d+) peak_other_ns (\d+)"
    polls, peak = map(int, re.search(pattern, text).groups())
    result = dict(polls=polls, peak_other_ns=peak)
    for key in ("system", "microphone"):
        values = re.search("pair " + key + r"((?: \d+){6})", text)[1]
        fields = ("packets", "frames", "gaps", "missing", "overlaps", "traced")
        result[key] = dict(zip(fields, map(int, values.split()), strict=True))
    return result


def measure(binary, row):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        env = dict(os.environ, PIPEWIRE_REMOTE=REMOTE, PIPEWIRE_RUNTIME_DIR=str(root),
                   XDG_RUNTIME_DIR=str(root), RUSTSTUDIO_PRIVATE_OBSERVE_WORKER="1",
                   RUSTSTUDIO_PRIVATE_TRACE_GAPS=str(int(row["trace"])))

        def spawn(*args, out=sp.DEVNULL):
            child = sp.Popen(args, env=env, cwd=root, stdout=out, stderr=sp.STDOUT)
            stack.callback(stop, child)
            return child

        def run(*args):
            return sp.check_output(args, env=env, cwd=root, stderr=sp.DEVNULL, timeout=3)

        def nodes():
            graph = {v["info"]["props"].get("node.name"): v["id"]
                     for v in json.loads(run("pw-dump")) if v["type"] == "PipeWire:Interface:Node"}
            return graph if all(k in graph for k in NODES) else None

        def link(source, dest):
            for channel in ("FL", "FR"):
                run("pw-link", source + "_" + channel, dest + "_" + channel)

        row["stage"] = "daemon"
        config = Path(__file__).with_name("pipewire-audio.conf").read_text()
        marker = "{ name = libpipewire-module-metadata }"
        conf = root / "profile.conf"
        conf.write_text(config.replace(marker, marker + "\n    { name = libpipewire-module-profiler }"))
        daemon = spawn("pipewire", "-c", conf)
        wait_for(daemon, (root / REMOTE).is_socket)
        row["stage"] = "playback"
        link("tone-player:capture", "test-output:playback")
        raw = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
        profile = spawn("pw-profiler", "-J", "-r", REMOTE, out=raw)
        output = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
        row["stage"] = "discovery"
        probe = spawn(binary, "--ignored", "--nocapture", "--test-threads=1",
                      "compare_private_audio_worker", out=output)
        graph = wait_for(probe, nodes)
        row["stage"] = "links"
        for key in NODES:
            run("pw-cli", "set-param", str(graph[key]), "PortConfig", PORTS)
        link("test-output:monitor", "ruststudio-system:input")
        link("tone-mic:capture", "ruststudio-mic:input")
        row["stage"] = "sampling"
        lower, upper, row["worker"] = observe(probe)
        row["stage"] = "delivery"
        code = probe.wait(timeout=6)
        output.seek(0)
        row.update(parse_audio(output.read()))
        if code:
            raise RuntimeError("probe failed")
        row["xruns"] = None
        if profile.poll() is None:
            profile.send_signal(signal.SIGINT)
            try:
                if profile.wait(timeout=3):
                    raise ValueError("profiler exit")
                raw.seek(0)
                row["xruns"] = counters(json.load(raw), lower, upper)
            except (ValueError, KeyError, TypeError, AttributeError, sp.TimeoutExpired) as error:
                row["profiler"] = type(error).__name__
        else:
            row["profiler"] = "unavailable"
        row["stage"] = "complete"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    args = parser.parse_args()
    failed = False
    for index, trace in enumerate((False, True, True, False), 1):
        row = dict(attempt=index, trace=trace)
        try:
            measure(args.binary.resolve(strict=True), row)
        except (OSError, ValueError, RuntimeError, sp.SubprocessError, TypeError,
                KeyError, AttributeError) as error:
            failed = True
            row["error"] = type(error).__name__
        level = "error" if "error" in row else "notice"
        print(f"::{level}::PAIR {json.dumps(row, separators=(',', ':'))}", flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
