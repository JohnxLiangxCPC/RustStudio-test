"""Measure packet sizes on each side of a private PipeWire preview restart."""
import json
import wave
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
