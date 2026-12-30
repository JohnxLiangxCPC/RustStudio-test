"""Compare a disconnected microphone with removal of the private test source."""
import json

from pipewire_audio import verify_private
from worker_trace_pair import NODES


def check_graph(objects, graph, *, removed=False):
    """Reject reused global IDs, ambiguous names and replacement sources."""
    names = ("tone-mic", "test-output", "Dummy-Driver", *NODES)
    seen = {}
    for obj in objects:
        if obj["type"] != "PipeWire:Interface:Node":
            continue
        props = obj["info"]["props"]
        name = props.get("node.name")
        if name not in names:
            continue
        if name in seen or name == "tone-mic" and (
                props.get("factory.name") != "audiotestsrc" or props.get("media.class") != "Audio/Source"):
            raise ValueError("expected unique private test nodes")
        seen[name] = (obj["id"], props["object.serial"])
    expected = {k: graph[k] for k in names if not removed or k != "tone-mic"}
    if seen != expected:
        raise ValueError("unexpected change to private capture graph")


def check_disconnected(objects, graph, system):
    """Both original monitor links must remain active with no microphone input."""
    active = []
    for obj in objects:
        if obj["type"] != "PipeWire:Interface:Link":
            continue
        link = obj["info"]
        if link["input-node-id"] == graph[NODES[1]][0]:
            raise ValueError("microphone is still connected")
        if link["input-node-id"] == graph[NODES[0]][0]:
            if link["state"] != "active" or link["output-node-id"] != graph["test-output"][0]:
                raise ValueError("system audio route changed")
            active.append(int(link["props"]["object.serial"]))
    if sorted(active) != sorted(system.values()):
        raise ValueError("system audio links replaced")


def cut_retry_mic(env, directory, graph, run, mode):
    from pipewire_retry_recording import capture_links

    if mode not in ("unlink", "remove"):
        raise ValueError("invalid private microphone cut")
    verify_private(env, directory)
    before = json.loads(run(env, "pw-dump"))
    check_graph(before, graph)
    links = capture_links(before, graph)
    if mode == "remove":
        run(env, "pw-cli", "destroy", str(graph["tone-mic"][0]))
    else:
        for side in ("FL", "FR"):
            run(env, "pw-link", "-d", "tone-mic:capture_"+side, "ruststudio-mic:input_"+side)
    after = json.loads(run(env, "pw-dump"))
    check_graph(after, graph, removed=mode == "remove")
    check_disconnected(after, graph, links["system"])
