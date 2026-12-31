"""Measure packet sizes on each side of a private PipeWire preview restart."""
import argparse
import json
from pathlib import Path
import re
import time
import wave

from full_hd_lock import verify_locks
from worker_trace_pair import NODES, PORTS, stop, wait_for

EXTRA = "studio-preview-background"


def join(start, run, nodes, link, audio, root, frames=128, *, long_pair=False):
    if type(frames) is not int or frames not in (128, 256, 512):
        raise ValueError("invalid extra playback period")
    # Leave the original audible test source in place on both selections.
    silence = root / "extra.wav"
    with wave.open(str(silence), "wb") as output:
        output.setparams((2, 2, 48000, 0, "NONE", ""))
        output.writeframes(bytes((100 if long_pair else 45) * 48000 * 4))
    player = start(["pw-play", "--target", "0", "--latency", str(frames), "-P",
                    "{ node.name=" + EXTRA + " }", silence], audio)
    node, serial = wait_for(player, lambda: nodes(audio).get(EXTRA))
    props, = [o["info"]["props"] for o in json.loads(run(audio, "pw-dump")) if o["id"] == node]
    if props["object.serial"] != serial or props["node.latency"] != f"{frames}/48000":
        raise ValueError("missing short playback request")
    run(audio, "pw-cli", "set-param", str(node), "PortConfig", PORTS.replace("Input", "Output"))
    link(EXTRA + ":output", "test-output:playback")
    return player


def verify_player(objects, graph, frames):
    """Check both node identity and the actual request after the links are up."""
    node, serial = graph[EXTRA]
    info, = [o["info"] for o in objects if o["id"] == node and o["type"] == "PipeWire:Interface:Node"]
    props = info["props"]
    if (props.get("object.serial") != serial or props.get("node.name") != EXTRA
            or info.get("state") != "running" or props.get("node.latency") != f"{frames}/48000"):
        raise ValueError("background player is not running at the requested latency")


def lengths(text, removed):
    matches = re.findall(r"^Preview lengths (\d+) (\d+) (\d+) (\d+) (\d+)$", text, re.M)
    if [a for a, *_ in matches] != ["1"] * 12 + ["2"] * 12:
        raise ValueError("incomplete preview samples")
    result = []
    for index, period in enumerate([128, 512 if removed else 128], 1):
        selected = [(int(s), int(m), int(ds), int(dm)) for a, s, m, ds, dm in matches if int(a) == index]
        if any(s != period or m != period or not (ds or dm) for s, m, ds, dm in selected):
            raise ValueError(f"unexpected native packet lengths or absent gap on preview {index}: {selected[-1]}")
        if any(ds > s2 or dm > m2 for (_, _, ds, dm), (_, _, s2, m2) in zip(selected, selected[1:])):
            raise ValueError("missing frame totals decreased during preview")
        result.append(dict(system=selected[-1][0], microphone=selected[-1][1], readings=len(selected),
                           last_missing=list(selected[-1][2:])))
    return result


def exercise(row, markers, folder, proc, log, connect, wait, dump, portal, cli, extra, player, nodes, *, watch=None):
    from pipewire_retry_recording import capture_task, pause_recorder

    def observe(attempt):
        graph = connect()
        time.sleep(.45)
        objects = json.loads(dump())
        row["owners"].append(verify_locks(objects, True))
        active = attempt == 1 or not row["preview_restart"]
        if (EXTRA in graph) != active or player.poll() is not None:
            raise ValueError("unexpected playback state")
        if "extra_period" in row:
            verify_player(objects, graph, row["extra_period"])
        task = capture_task(objects, graph)
        if watch is not None:
            watch.measure(attempt, graph, task, proc)
            return graph
        row["pauses"].append(pause_recorder(task, proc, portal, cli, 95))
        (markers / f"resumed-{attempt}").touch(exist_ok=False)
        return graph

    try:
        row.update(owners=[], pauses=[], request=960)
        first = observe(1)
        wait((markers / "closed").is_file)
        wait(lambda: not set(NODES).intersection(nodes()))
        row["owners"].append(verify_locks(json.loads(dump()), False))
        if extra.poll() is not None:
            raise ValueError("second player exited early")
        if row["preview_restart"]:
            stop(extra)
            wait(lambda: EXTRA not in nodes())
        time.sleep(.55)
        (markers / "reopen").touch(exist_ok=False)
        second = observe(2)
        if any(first[n][1] == second[n][1] for n in NODES) or first["pw-play"] != second["pw-play"]:
            raise ValueError("unexpected stream reuse or original player changed")
        if "extra_period" in row:
            if (first[EXTRA] != second[EXTRA] or extra.poll() is not None
                    or first["tone-mic"] != second["tone-mic"]):
                raise ValueError("playback or microphone replaced during reselection")
            verify_player(json.loads(dump()), second, row["extra_period"])
        if proc.wait(timeout=12) or list(folder.rglob("*.mp4")):
            raise ValueError("preview trial failed or saved a file")
        row["owners"].append(verify_locks(json.loads(dump()), False))
        log.seek(0)
        analyze = watch.report if watch is not None else lengths
        row["previews"] = analyze(log.read(), row["preview_restart"])
    except Exception:
        log.seek(0)
        panic = re.search(r"panicked at ([a-zA-Z0-9/_.:-]+)", log.read())
        if panic:
            raise ValueError(f"preview failed at {panic[1]}") from None
        raise


def run(lite, portal, remove, *, observe=False):
    from pipewire_retry_recording import trial
    row = dict(preview_restart=remove, observe_preview=observe)
    trial(lite.resolve(strict=True), portal.resolve(strict=True), 30, row, profile=True)
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lite", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--observe", action="store_true",
                        help="watch both previews without deliberately pausing capture")
    args = parser.parse_args()
    for mode in (False, True):
        print(json.dumps(run(args.lite, args.portal, mode, observe=args.observe)), flush=True)
