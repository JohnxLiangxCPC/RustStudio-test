"""Time a second silent player relative to recording, keeping native clocks private."""
import json
import re
import time

from full_hd_player import NAME, join
from pipewire_cycles import ticks
from worker_trace_pair import wait_for


def connected(objects, graph, mode):
    seen = {}
    for obj in objects:
        if obj["type"] != "PipeWire:Interface:Node":
            continue
        props = obj["info"]["props"]
        name = props["node.name"]
        if name in ("pw-play", "test-output", NAME):
            if name in seen:
                raise ValueError("ambiguous playback graph")
            seen[name] = obj["id"], props["object.serial"]
    for name in ("pw-play", "test-output"):
        if seen.get(name) != graph[name]:
            raise ValueError("original playback graph changed")
    if mode == "absent":
        if NAME in seen:
            raise ValueError("unexpected temporary player")
        return True
    links = [obj["info"] for obj in objects if obj["type"] == "PipeWire:Interface:Link"
             and obj["info"]["output-node-id"] == seen[NAME][0]]
    return (len(links) == 2 and all(row["state"] == "active" and row["input-node-id"] == seen["test-output"][0]
                                    for row in links)
            and all(len({row[key] for row in links}) == 2 for key in ("output-port-id", "input-port-id")))


def observe(mode, epoch, graph, player, start, run, nodes, client, audio, silence):
    stamps = dict(target=round(epoch*1_000_000_000)+45_000_000_000, begin=time.monotonic_ns())

    def link(left, right):
        for side in ("FL", "FR"):
            stamps[side+"_begin"] = time.monotonic_ns()
            run(audio, "pw-link", left+"_"+side, right+"_"+side)
            stamps[side+"_end"] = time.monotonic_ns()

    extra = None
    if mode == "connect":
        extra = join(start, run, nodes, link, client, audio, silence, 128)
    wait_for(extra or player, lambda: connected(json.loads(run(audio, "pw-dump")), graph, mode))
    stamps["verified"] = time.monotonic_ns()
    return extra, stamps


def anchor(text, sizes):
    from fixture_steps import readings
    from lite_mixer_onsets import mix_origin
    from pipewire_retry_recording import zero_packets

    names = ("system", "microphone")
    origin = mix_origin(text, names, private=False)
    # A recording can contain silent packets without any timestamp gap.
    for name in names:
        if not re.search(rf"^{name} zero packets: [1-9]\d* retained, 0 omitted$", text, re.M):
            continue
        data = readings(text, name, sizes[name])
        for packet, row in zero_packets(text, name).items():
            step = data[packet]
            first = row["cycle"] - step.queued - step.buffered - step.latency
            candidate = first - row["start"]
            if candidate <= 0 or origin not in (None, candidate) or row["frames"] != step.width:
                raise ValueError("silent packet disagrees with mix anchor")
            origin = candidate
    return origin


def timing(mode, stamps, origin):
    keys = ["target", "begin"]
    if mode == "connect":
        keys.extend(("FL_begin", "FL_end", "FR_begin", "FR_end"))
    elif mode != "absent":
        raise ValueError("invalid rejoin control")
    keys.append("verified")
    if (list(stamps) != keys or list(stamps.values()) != sorted(stamps.values())
            or stamps["verified"]-stamps["target"] >= 1_000_000_000):
        raise ValueError("rejoin outside the scheduled transition")
    target = stamps["target"]
    return dict(mode=mode, elapsed_ns={k: t-target for k, t in stamps.items()},
                mix=None if origin is None else {k: ticks(t)-origin for k, t in stamps.items()})
