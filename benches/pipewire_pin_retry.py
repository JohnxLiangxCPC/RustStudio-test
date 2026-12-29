"""Check microphone pin reuse across successive streams on disposable PipeWire graphs."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import signal
import subprocess as sp
import tempfile
import time

from worker_trace_pair import NODES, PORTS, REMOTE, counters, stop, wait_for


def compare(records, trace, totals, graph):
    """Match only cycles inside this open stream, never across a restart."""
    if len(trace) != 2 or any(len(channel) < 2 for channel in trace):
        raise ValueError("incomplete retry trace")
    first = max(channel[0][0] for channel in trace)
    last = min(channel[-1][0] for channel in trace)
    if first >= last:
        raise ValueError("no common graph interval")
    # Invert the nearest-frame rounding used by GraphTime and tick_index.
    lower = (first * 10**9 - 500_000_000 + 47999) // 48000
    upper = ((last + 1) * 10**9 - 500_000_001) // 48000
    for item in records:
        if (item.get("type") == "follower" and item["name"] in NODES
                and item["id"] != graph[item["name"]][0]):
            raise ValueError("unexpected follower identity")
    matched = {}
    profile = counters(records, lower, upper, matched=matched)
    result = {}
    for name, channel, total in zip(("system", "microphone"), trace, totals, strict=True):
        if (channel[0][3] is not None or sum(row[2] for row in channel) != total
                or any(n <= 0 for _, _, n, _ in channel)):
            raise ValueError("inconsistent startup packets")
        ticks = matched[name]
        waits, missing, edges, jumps = [], 0, 0, []
        for (before, start, size, _), (after, actual, _, wait) in zip(channel, channel[1:]):
            a, b = ticks.get(before), ticks.get(after)
            paired = a is not None and b is not None and before < after
            if paired:
                edges += 1
                if wait is not None:
                    waits.append(wait)
            length = actual - (start + size)
            if length > 0:
                missing += length
                jumps.append([length, b - a if paired else None, wait])
        if not edges:
            raise ValueError("no paired startup packets")
        result[name] = dict(xruns=profile[name], edges=edges, unpaired=len(channel)-1-edges,
                            waits=len(waits), peak_ns=max(waits, default=None), missing=missing,
                            jumps=jumps)
    return result


def compare_mix(trace, coverage):
    """Compare positions, not just counts. Never publish absolute graph time."""
    first, end, ranges, both = coverage
    if (len(trace) != 2 or first != max(channel[0][1] for channel in trace)
            or not 0 < end-first <= 5*48000 or (end-first) % 480):
        raise ValueError("invalid mix extent")
    losses = []
    for channel, intervals in zip(trace, ranges, strict=True):
        raw = set()
        for before, after in zip(channel, channel[1:]):
            raw.update(range(max(first, before[1]+before[2]), min(end, after[1])))
        mixed = set()
        previous = first-1
        for a, b in intervals:
            if not previous < a < b <= end:
                raise ValueError("invalid mix gap")
            mixed.update(range(a, b))
            previous = b
        losses.append((raw, mixed))

    def counts(raw, mixed):
        return [len(raw & mixed), len(raw - mixed), len(mixed - raw)]

    (sa, sm), (ma, mm) = losses
    if len(sm & mm) != both:
        raise ValueError("incorrect simultaneous loss")
    # Rows are system, microphone, intersection. Columns are matched, raw only, mix only.
    return [end-first, counts(sa, sm), counts(ma, mm), counts(sa & ma, sm & mm)]


def trial(binary, policy, profile, mixing):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        env = dict(os.environ, XDG_RUNTIME_DIR=str(root), PIPEWIRE_RUNTIME_DIR=str(root),
                   PIPEWIRE_REMOTE=REMOTE, LC_ALL="C")
        config = Path(__file__).with_name("pipewire-audio.conf").resolve()

        if profile:
            marker = "{ name = libpipewire-module-metadata }"
            text = config.read_text()
            config = root / "profile.conf"
            config.write_text(text.replace(marker, marker + "\n    { name = libpipewire-module-profiler }"))

        def run(*args):
            return sp.check_output(args, cwd=root, env=env, timeout=3, stderr=sp.DEVNULL)

        def nodes():
            return {v["info"]["props"]["node.name"]: (v["id"], v["info"]["props"]["object.serial"])
                    for v in json.loads(run("pw-dump")) if v["type"] == "PipeWire:Interface:Node"}

        def link(source, target):
            for side in ("FL", "FR"):
                run("pw-link", source + "_" + side, target + "_" + side)

        def start():
            daemon = sp.Popen(["pipewire", "-c", config], cwd=root, env=env, stdout=sp.DEVNULL,
                              stderr=sp.DEVNULL)
            stack.callback(stop, daemon)
            wait_for(daemon, (root / REMOTE).is_socket)
            wait_for(daemon, lambda: "tone-mic" in nodes())
            link("tone-player:capture", "test-output:playback")
            return daemon

        daemon = start()
        args = [binary, "--mix" if mixing else "--profile"] if profile else [binary]
        cli = sp.Popen(args, cwd=root, env=env, stdin=sp.PIPE, stdout=sp.PIPE, text=True)
        stack.callback(stop, cli)
        rows = []

        def attempt(command, expected="active", side=None, pause_ms=0):
            measure = profile and expected == "active"
            if measure:
                raw = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
                profiler = sp.Popen(["pw-profiler", "-J", "-r", REMOTE], env=env, cwd=root,
                                    stdout=raw, stderr=sp.DEVNULL)
                stack.callback(stop, profiler)
            before = nodes()
            cli.stdin.write(command + "\n")
            cli.stdin.flush()
            if expected not in ("removed", "server"):
                wait_for(cli, lambda: set(NODES).issubset(nodes()))
                graph = nodes()
                for name in NODES:
                    run("pw-cli", "set-param", str(graph[name][0]), "PortConfig", PORTS)
                link("test-output:monitor", "ruststudio-system:input")
                if expected == "route":
                    # The worker may shut down while pw-link awaits its reply.
                    result = sp.run(["pw-link", f"tone-player:capture_{side}", f"ruststudio-mic:input_{side}"],
                                    cwd=root, env=env, capture_output=True, timeout=3)
                    if result.returncode and (result.returncode != 255 or
                                              result.stderr.strip() != b"failed to link ports: Invalid argument"):
                        result.check_returncode()
                elif expected == "unverified":
                    client, = [v["id"] for v in json.loads(run("pw-dump"))
                               if v["type"] == "PipeWire:Interface:Client"
                               and v["info"]["props"].get("pipewire.sec.pid") == cli.pid]
                    run("pw-cli", "--", "permissions", str(client), str(graph["tone-mic"][0]), "-----")
                else:
                    link("tone-mic:capture", "ruststudio-mic:input")
            if pause_ms:
                time.sleep(.35)
                cli.send_signal(signal.SIGSTOP)
                try:
                    time.sleep(pause_ms / 1000)
                finally:
                    cli.send_signal(signal.SIGCONT)
            if not select.select([cli.stdout], [], [], 7)[0]:
                raise RuntimeError("private retry did not finish")
            state, bound, (system, mic), trace, coverage = json.loads(cli.stdout.readline())
            if (coverage is not None) != (mixing and measure):
                raise ValueError("unexpected mix on a rejected or unmeasured stream")
            if state != expected or bound is not True:
                raise ValueError(f"expected {expected} with retained pin, got {state} {bound}")
            minimum = 48000 if measure else 4096
            if (expected == "active" and min(system, mic) < minimum) or (expected != "active" and mic):
                raise ValueError(f"unexpected delivery during {expected}: {system}, {mic}")
            wait_for(cli, lambda: not set(NODES).intersection(nodes()))
            if before != nodes():
                raise ValueError("unrelated change of synthetic sources")
            if measure:
                # Allow the profiler to publish its last batch before closing.
                time.sleep(.35)
                profiler.send_signal(signal.SIGINT)
                if profiler.wait(timeout=3):
                    raise RuntimeError("profiler exit")
                raw.seek(0)
                detail = compare(json.load(raw), trace, (system, mic), graph)
                raw.close()
                if mixing:
                    baseline, deadlines = coverage
                    detail["mix"] = compare_mix(trace, baseline)
                    detail["deadlines"] = deadlines
                print("::notice::START " + json.dumps(dict(policy=policy, index=len(rows),
                      pause_ms=pause_ms, **detail), separators=(",", ":")), flush=True)
            rows.append(dict(command=command, state=expected, side=side, system=system, mic=mic))

        attempt(policy)
        attempt("retry")
        for side in ("FL", "FR"):
            attempt("retry", "route", side)
            attempt("retry")
        if policy == "continuous":
            attempt("retry", "unverified")
            attempt("retry")

        if mixing:
            attempt("retry", pause_ms=55)
        if profile:
            attempt("retry", pause_ms=95)
        original = nodes()["tone-mic"]
        run("pw-cli", "destroy", str(original[0]))
        wait_for(daemon, lambda: "tone-mic" not in nodes())
        attempt("retry", "removed")
        properties = ('{ factory.name = audiotestsrc node.name = tone-mic media.class = Audio/Source '
                      'node.group = pipewire.dummy node.driver = false object.linger = true '
                      'audio.channels = 2 audio.rate = 48000 audio.position = "FL,FR" '
                      'node.param.Props = { live = false frequency = 440.0 volume = 0.5 } '
                      'node.param.PortConfig = ' + PORTS.replace("direction: Input", "direction: Output") + ' }')
        run("pw-cli", "create-node", "adapter", properties)
        new = wait_for(daemon, lambda: nodes().get("tone-mic"))
        if new[1] == original[1]:
            raise ValueError("replacement did not get a fresh serial")
        attempt("retry", "removed")
        attempt(policy)
        stop(daemon)
        start()
        attempt("retry", "server")
        attempt(policy)
        cli.stdin.close()
        if cli.wait(timeout=5):
            raise RuntimeError("private test process failed")
        print("::notice::PIN " + json.dumps(dict(policy=policy, attempts=rows), separators=(",", ":")),
              flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mix", action="store_true", help="profile coverage in a new mixer for each retry")
    mode.add_argument("--profile", action="store_true", help="sample one second per recovery and add a stopped-process control")
    args = parser.parse_args()
    for policy in ("fresh", "continuous"):
        trial(args.binary.resolve(strict=True), policy, args.profile or args.mix, args.mix)
