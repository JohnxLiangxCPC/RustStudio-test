"""Check microphone pin reuse across successive streams on disposable PipeWire graphs."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import subprocess as sp
import tempfile

from worker_trace_pair import NODES, PORTS, REMOTE, stop, wait_for


def trial(binary, policy):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        env = dict(os.environ, XDG_RUNTIME_DIR=str(root), PIPEWIRE_RUNTIME_DIR=str(root),
                   PIPEWIRE_REMOTE=REMOTE, LC_ALL="C")
        config = Path(__file__).with_name("pipewire-audio.conf").resolve()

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
        cli = sp.Popen([binary], cwd=root, env=env, stdin=sp.PIPE, stdout=sp.PIPE, text=True)
        stack.callback(stop, cli)
        rows = []

        def attempt(command, expected="active", side=None):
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
            if not select.select([cli.stdout], [], [], 7)[0]:
                raise RuntimeError("private retry did not finish")
            reply = cli.stdout.readline().split()
            if len(reply) != 4 or reply[:2] != [expected, "true"]:
                raise ValueError(f"expected {expected} with retained pin, got {reply}")
            system, mic = map(int, reply[2:])
            if (expected == "active" and min(system, mic) < 4096) or (expected != "active" and mic):
                raise ValueError(f"unexpected delivery during {expected}: {system}, {mic}")
            wait_for(cli, lambda: not set(NODES).intersection(nodes()))
            if before != nodes():
                raise ValueError("unrelated change of synthetic sources")
            rows.append(dict(command=command, state=expected, side=side, system=system, mic=mic))

        attempt(policy)
        attempt("retry")
        for side in ("FL", "FR"):
            attempt("retry", "route", side)
            attempt("retry")
        if policy == "continuous":
            attempt("retry", "unverified")
            attempt("retry")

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
    args = parser.parse_args()
    for policy in ("fresh", "continuous"):
        trial(args.binary.resolve(strict=True), policy)
