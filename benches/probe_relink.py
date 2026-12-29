"""Run the Linux CLI against two disposable PipeWire tones, with brief link cuts."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import tempfile
import time

from worker_trace_pair import NODES, PORTS, REMOTE, stop, wait_for

ROUTES = {"system": ("test-output:monitor", "ruststudio-system:input"),
          "microphone": ("tone-mic:capture", "ruststudio-mic:input")}


def check(output, diagnostics, row):
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        counts, = re.findall(rf"^{name} missing frames: expired (\d+), holes (\d+), underrun (\d+)$",
                             output, re.M)
        total, = re.findall(rf"^{name}: (\d+)/144000 aligned frames, missing (\d+),", output, re.M)
        stamps, = re.findall(rf"^{name} input: \d+ packets, forward gaps (\d+), widest (\d+) frames,", output, re.M)
        expired, holes, underrun = map(int, counts)
        missing = sum(map(int, counts))
        row[name] = dict(expired=expired, holes=holes, underrun=underrun, jumps=int(stamps[0]),
                         widest=int(stamps[1]))
        if missing != int(total[1]) or int(total[0]) + missing != 144000:
            raise ValueError("mix counters do not reconcile")
        for value, phrase in ((expired, "were older"), (holes, "were missing inside"),
                              (underrun, "were beyond")):
            values = re.findall(rf"^{label}: (\d+) frames {phrase}", diagnostics, re.M)
            if values != ([str(value)] if value else []):
                raise ValueError("diagnostic mismatch")
        if row["cut"] == name and not (int(stamps[0]) and 0 < missing < 24000):
            raise ValueError("expected a bounded gap and resumed input")
    row["offers"] = re.findall(r"^(System audio|Microphone): observed packets up to \d+ frames\. Try a (\d+)-frame",
                               diagnostics, re.M)
    if "Try a " in output or len(row["offers"]) > 1:
        raise ValueError("unexpected advice output")
    if row["offers"] and any(row[k]["expired"] or row[k]["underrun"] for k in ROUTES):
        raise ValueError("longer request despite expired or pending data")


def trial(binary, row):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        env = dict(os.environ, XDG_RUNTIME_DIR=str(root), PIPEWIRE_RUNTIME_DIR=str(root),
                   PIPEWIRE_REMOTE=REMOTE)

        def run(*args):
            return sp.check_output(args, env=env, cwd=root, stderr=sp.DEVNULL, timeout=3)

        def graph():
            nodes = {v["info"]["props"]["node.name"]: (v["id"], v["info"]["props"]["object.serial"])
                     for v in json.loads(run("pw-dump")) if v["type"] == "PipeWire:Interface:Node"}
            names = (*NODES, "test-output", "tone-mic", "tone-player")
            return {n: nodes[n] for n in names} if all(n in nodes for n in names) else None

        def link(source, destination, *options):
            for side in ("FL", "FR"):
                run("pw-link", *options, source + "_" + side, destination + "_" + side)

        row["stage"] = "daemon"
        daemon = sp.Popen(["pipewire", "-c", Path(__file__).with_name("pipewire-audio.conf").resolve()],
                          env=env, cwd=root, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        stack.callback(stop, daemon)
        wait_for(daemon, (root / REMOTE).is_socket)
        link("tone-player:capture", "test-output:playback")
        row["stage"] = "open"
        cli = sp.Popen([binary, "probe-audio", "--system-and-mic", "--seconds", "3"],
                       env=env, cwd=root, text=True, stdout=sp.PIPE, stderr=sp.PIPE)
        stack.callback(stop, cli)
        initial = wait_for(cli, graph)
        for name in NODES:
            run("pw-cli", "set-param", str(initial[name][0]), "PortConfig", PORTS)
        for route in ROUTES.values():
            link(*route)
        if row["cut"]:
            row["stage"] = "relink"
            time.sleep(.95)
            route = ROUTES[row["cut"]]
            link(*route, "-d")
            time.sleep(row["hold_ms"] / 1000)
            link(*route)
            if graph() != initial:
                raise ValueError("source identity changed")
        row["stage"] = "report"
        output, diagnostics = cli.communicate(timeout=6)
        if cli.returncode:
            raise RuntimeError("probe failed")
        check(output, diagnostics, row)
        row["stage"] = "complete"


if __name__ == "__main__":
    for cut, hold in [(None, 0), *[(key, ms) for ms in (25, 120) for key in ROUTES]]:
        row = dict(cut=cut, hold_ms=hold)
        try:
            trial(Path(sys.argv[1]).resolve(strict=True), row)
        finally:
            print("::notice::RELINK " + json.dumps(row, separators=(",", ":")), flush=True)
