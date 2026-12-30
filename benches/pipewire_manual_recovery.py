"""Revoke one private microphone permission, then record in a new CLI session."""
import argparse
from collections import Counter
import json
from pathlib import Path

from full_hd_gst import playback
from pipewire_retry_recording import (NODES, REMOTE, capture_task, inspect, inventory, snapshot,
                                      take_report, trial, verify_recorder)
from recording_content import LEAD_IN, SHORT, stereo_windows

SOURCES = ("test-output", "tone-mic")
REASON = ("record-linux: Cannot verify the original PipeWire microphone. "
          "Check the original microphone source, its routing and the app's audio permissions.")
ADVICE = ("Restore microphone access and check the default input. Run record-linux again with "
          "a new directory and select a screen or window. A new command does not retain the previous microphone pin.")


def check_failure(status, text):
    lines = text.splitlines()
    if status != 1 or [s for s in lines if s.startswith("record-linux:")] != [REASON]:
        raise ValueError("expected a single fixed microphone failure")
    if (lines.count(ADVICE) != 1 or text.count("Retry requires the original PipeWire microphone.") != 1
            or "Retry after " in text or "Recovery completed separately." in text):
        raise ValueError("expected manual recovery only")


def active_client(objects, graph):
    clients = []
    routes = Counter()
    seen = set()
    for obj in objects:
        info = obj.get("info") or {}
        if obj["type"] == "PipeWire:Interface:Link" and info["state"] == "active":
            routes[info["output-node-id"], info["input-node-id"]] += 1
        if obj["type"] != "PipeWire:Interface:Node":
            continue
        props = info["props"]
        name = props["node.name"]
        if name not in (*SOURCES, *NODES):
            continue
        if name in seen or graph[name] != (obj["id"], props["object.serial"]):
            raise ValueError("ambiguous or changed audio node")
        seen.add(name)
        if name in NODES:
            clients.append(props["client.id"])
    if (len(seen) != 4 or len(set(clients)) != 1 or type(clients[0]) is not int or clients[0] <= 0
            or any(routes[graph[src][0], graph[dst][0]] != 2 for src, dst in zip(SOURCES, NODES, strict=True))):
        raise ValueError("expected two active stereo routes for one capture client")
    return clients[0]


def verify_fresh(before, after, old_pid, pid):
    if (old_pid == pid or any(before[k] != after[k] for k in (*SOURCES, "pw-play"))
            or any(before[k][1] == after[k][1] for k in NODES)):
        raise ValueError("expected fresh capture nodes and process on the same private sources")


def edges(samples, frames):
    # End at the last published video frame, excluding trailing AAC padding.
    width = 10*SHORT
    if frames < 2*width or len(samples) < 2*(LEAD_IN+frames):
        raise ValueError("incomplete published audio")
    return {key: stereo_windows(samples, range(start, start+width, SHORT))
            for key, start in (("first", 0), ("last", frames-width))}


def decoded(folder, *, interrupted=False, edited=False):
    report = {}

    def compare(segments, lengths, separate, continuous):
        frames = sum(s["video_packets"] for s in segments)*1600 - LEAD_IN
        report["padding"] = len(continuous)//2 - LEAD_IN - frames
        report["independent"] = edges(separate, frames)
        report["continuous"] = edges(continuous, frames)
        report["gst"] = playback(folder, segments, lengths, separate, continuous)
        if any(part["decoder_peak"] > .001 for part in report["gst"]):
            raise ValueError("GStreamer and FFmpeg presentations differ")

    result = inspect(folder, 30, 150 if interrupted else 90, interrupted=interrupted,
                     edited=edited, on_decode=compare)
    return dict(result, **report)


def exercise(row, folder, record, audio, run, portal, cli):
    root = folder.parent
    if (audio.get("PIPEWIRE_REMOTE") != REMOTE or audio.get("PIPEWIRE_RUNTIME_DIR") != str(root)
            or audio.get("XDG_RUNTIME_DIR") != str(root) or (root / REMOTE).is_symlink()
            or not (root / REMOTE).is_socket()):
        raise ValueError("expected a dedicated PipeWire socket")

    def owner(proc, graph):
        objects = json.loads(run(audio, "pw-dump"))
        client = active_client(objects, graph)
        task = capture_task(objects, graph)
        verify_recorder(task, proc, portal, cli)
        return client, int(task.parents[2].name)

    row["stage"] = "publish"
    proc, log, graph, wait = record("audio-server-fixed", folder, 5)
    wait((folder / "00002.mp4").is_file)
    published = snapshot(folder)
    row["stage"] = "revoke"
    client, pid = owner(proc, graph)
    # Let the recorder run throughout. Confirm delivery through its typed
    # failure since its client may be gone before a permissions readback.
    run(audio, "pw-cli", "--", "permissions", str(client), str(graph["tone-mic"][0]), "-----")
    code = proc.wait(timeout=10)
    log.seek(0)
    check_failure(code, log.read())
    recovered = root / "recovered"
    paths = inventory(folder, True)
    saved = snapshot(folder)
    if (recovered.exists() or len(paths) < 2 or any(saved.get(p.name) != published.get(p.name)
                                                  for p in paths[:2])):
        raise ValueError("unexpected retry or published file changed on permission loss")

    row["stage"] = "restart"
    edited = row["aac_edits"]
    try:
        proc, log, current, wait = record("trace-edits" if edited else "trace-segments", recovered, 3)
        wait((recovered / "00001.mp4").is_file)
        _, new_pid = owner(proc, current)
        verify_fresh(graph, current, pid, new_pid)
        if proc.wait(timeout=12) != 0:
            raise ValueError("fresh command failed")
    finally:
        if snapshot(folder) != saved:
            raise ValueError("interrupted files changed during recovery")

    row["preserved"] = sorted(saved)
    row["stage"] = "mix"
    log.seek(0)
    text = log.read()
    row["mix"] = take_report(text, 30, 3)
    row["stage"] = "published-playback"
    row["first"] = decoded(folder, interrupted=True)
    row["stage"] = "recovered-playback"
    row["fresh"] = decoded(recovered, edited=edited)
    if edited:
        from retry_edits import verify_report
        verify_report(text, row["fresh"]["edits"])
    row["stage"] = "complete"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--aac-edits", action="store_true", help="apply edits on the new recording")
    args = parser.parse_args()
    row = dict(manual_recovery=True, aac_edits=args.aac_edits)
    try:
        trial(args.cli.resolve(), args.portal.resolve(), 30, row)
    finally:
        print(json.dumps(row, allow_nan=False))


if __name__ == "__main__":
    main()
