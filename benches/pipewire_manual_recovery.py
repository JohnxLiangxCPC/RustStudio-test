"""Revoke or replace a private microphone, then record in a new CLI session."""
import argparse
from collections import Counter
import json
import re
from pathlib import Path
from time import monotonic_ns

from full_hd_gst import playback
from pipewire_retry_recording import (NODES, REMOTE, capture_task, inspect, inventory, retry_attempts,
                                      snapshot, take_report, trial, verify_recorder)
from recording_content import ALTERNATE_MIC, LEAD_IN, ORIGINAL_MIC, SHORT, stereo_windows

SOURCES = ("test-output", "tone-mic")
REASON = ("record-linux: Cannot verify the original PipeWire microphone. "
          "Check the original microphone source, its routing and the app's audio permissions.")
ADVICE = ("Restore microphone access and check the default input. Run record-linux again with "
          "a new directory and select a screen or window. A new command does not retain the previous microphone pin.")

REMOVED = ("record-linux: Cannot verify the original PipeWire microphone. "
           "The original microphone is no longer available. Check the default input before selecting a new microphone.")
RESELECT = ("Check the default input before starting a new recording. Run record-linux again with "
            "a new directory and select a screen or window. A new command does not retain the previous microphone pin.")


def check_refusal(status, text):
    _, after, submitted, remaining, saved = retry_attempts(text, 30)
    if (status != 1 or [s for s in text.splitlines() if s.startswith("record-linux:")] != [REMOVED]
            or REMOVED not in after or after.splitlines().count(RESELECT) != 1 or "Recovery completed" in text):
        raise ValueError("expected pinned retry to reject the replacement and suggest reselection")
    return dict(submitted=submitted, remaining=remaining, saved=saved)


def replacement_port(listing):
    names = [line.strip() for line in listing.splitlines() if line.strip().startswith("tone-mic:")]
    for prefix in ("tone-mic:capture", "tone-mic:output"):
        if sorted(names) == [prefix+"_FL", prefix+"_FR"]:
            return prefix
    raise ValueError("expected stereo ports from the replacement microphone")


def check_replacement(objects, graph, replacement):
    current = {}
    for obj in objects:
        if obj["type"] != "PipeWire:Interface:Node":
            continue
        props = obj["info"]["props"]
        name = props["node.name"]
        if name not in (*SOURCES, *NODES, "pw-play"):
            continue
        if name in current or (name == "tone-mic" and props.get("media.class") != "Audio/Source"):
            raise ValueError("unexpected replacement graph")
        current[name] = (obj["id"], props["object.serial"])
    if (replacement[1] == graph["tone-mic"][1] or current.get("tone-mic") != replacement
            or any(current.get(k) != graph[k] for k in (*NODES, "test-output", "pw-play"))):
        raise ValueError("replacement must appear while the original recorder is active")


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


def verify_fresh(before, after, old_pid, pid, replacement=None):
    expected = replacement if replacement is not None else before["tone-mic"]
    if (old_pid == pid or any(before[k] != after[k] for k in ("test-output", "pw-play"))
            or after["tone-mic"] != expected or any(before[k][1] == after[k][1] for k in NODES)):
        raise ValueError("expected fresh capture nodes and process on the selected private sources")


def edges(samples, frames, marker=None):
    # End at the last published video frame, excluding trailing AAC padding.
    width = 10*SHORT
    if frames < 2*width or len(samples) < 2*(LEAD_IN+frames):
        raise ValueError("incomplete published audio")
    return {key: stereo_windows(samples, range(start, start+width, SHORT), microphone_marker=marker)
            for key, start in (("first", 0), ("last", frames-width))}


def cut_levels(samples, frames, starts):
    """Measure the same 10 ms windows before, across and after each AAC restart."""
    from recording_content import tone_level, tone_window

    if len(samples) < 2*(LEAD_IN+frames) or not starts:
        raise ValueError("incomplete restart reference")
    levels = []
    for cut in starts:
        if not 0 < cut < frames:
            raise ValueError("invalid AAC restart position")
        center = cut//SHORT*SHORT
        for offset in range(center-SHORT, center+2*SHORT, SHORT):
            if offset < 0 or offset+SHORT > frames:
                continue
            channels = [tone_window(samples, offset, i) for i in (0, 1)]
            row = dict(cut=cut, frame=offset)
            for name, hz in (("old", ORIGINAL_MIC), ("new", ALTERNATE_MIC), ("system", 660)):
                row[name] = [tone_level(channel, hz) for channel in channels]
            levels.append(row)
    return levels


def restart_evidence(folder, segments, frames, edited, separate, reference):
    from aac_adts import packet_offsets
    from reselection_markers import classify
    from pipewire_retry_recording import decode_packets, replay_cuts
    from recording_content import joined_aac

    counts = [s["audio_packets"] for s in segments]
    with joined_aac(folder, segments, edited=edited) as stream:
        offsets = list(packet_offsets(stream, sum(counts)))
        offsets.append(stream.tell())

        def decode(start, end):
            return decode_packets(stream, offsets, start, end)

        cold, cuts = replay_cuts(counts, frames, 0, reference, decode)
        warm, history = replay_cuts(counts, frames, 3, reference, decode)
    end = 2*(frames+LEAD_IN)
    if not edited and cold[:end] != separate[:end]:
        raise ValueError("raw AAC restart did not reproduce independent MP4 playback")
    if warm[:end] != reference[:end]:
        raise ValueError("three preceding packets did not restore continuous playback")
    starts = [s["start"] for s in cuts]
    return dict(cold=cuts, warm=history, without_history=cut_levels(cold, frames, starts),
                with_history=cut_levels(warm, frames, starts),
                markers=classify(separate, reference, cold, frames, starts))


def decoded(folder, *, interrupted=False, edited=False, marker=None, evidence=None):
    report = {}

    def compare(segments, lengths, separate, continuous):
        frames = sum(s["video_packets"] for s in segments)*1600 - LEAD_IN
        if evidence is not None:
            from reselection_markers import require_clean
            evidence.update(restart_evidence(folder, segments, frames, edited, separate, continuous))
            require_clean(evidence["markers"])
        report["padding"] = len(continuous)//2 - LEAD_IN - frames
        report["independent"] = edges(separate, frames, marker)
        report["continuous"] = edges(continuous, frames, marker)
        report["gst"] = playback(folder, segments, lengths, separate, continuous)
        if any(part["decoder_peak"] > .001 for part in report["gst"]):
            raise ValueError("GStreamer and FFmpeg presentations differ")

    result = inspect(folder, 30, 150 if interrupted else 90, interrupted=interrupted,
                     edited=edited, on_decode=compare, microphone_marker=marker)
    return dict(result, **report)


def picture_cadence(text, mix):
    """Cross-check the new selections against the submitted 720p30 timeline."""
    n, repeats = mix["retry_frames"], mix["repeats"]
    rows = [s for s in text.splitlines() if s.startswith("Picture cadence")]
    if not repeats and not rows:
        return None
    unit = "selection" if n-repeats == 1 else "selections"
    prefix = (f"Picture cadence  ·  {n-repeats} new {unit} in {n} submitted frames "
              f"({(n-repeats)*30/n:.2f}/s at 30 fps)  ·  Repeat runs ")
    if len(rows) != 1 or not rows[0].startswith(prefix):
        raise ValueError("inconsistent picture cadence")
    match = re.fullmatch(r"(\d+)(?:, starts (\d+)(?:–(\d+))? frames apart)?", rows[0][len(prefix):])
    if not match:
        raise ValueError("invalid picture cadence")
    runs, low, high = (int(v) if v is not None else None for v in match.groups())
    if (not 1 <= runs <= min(repeats, n-repeats) or (runs > 1) != (low is not None)
            or low is not None and (low < 2 or (runs-1)*low > n-2)
            or high is not None and (high <= low or runs < 3 or (runs-2)*low+high > n-2)):
        raise ValueError("impossible repeat spacing")
    return dict(new_selections=n-repeats, runs=runs, spacing=[low, high or low] if low else None)


def first_publication(wait, present, started):
    """Bracket publication using the start of the last negative probe and end of the first positive."""
    lower = started

    def check():
        nonlocal lower
        before = monotonic_ns()
        if present():
            return lower, monotonic_ns()
        lower = before

    return wait(check)


def recovery_times(issued, changed, closed, started, linked, published):
    lower, upper = published
    if not (issued <= changed <= closed <= started <= linked <= upper
            and started <= lower <= upper):
        raise ValueError("invalid recording recovery clock")
    return dict(command_ns=changed-issued, exit_observed_ns=closed-changed,
                verification_ns=started-closed, launch_and_link_ns=linked-started,
                from_launch_ns=[lower-started, upper-started],
                from_command_end_ns=[lower-changed, upper-changed])


def exercise(row, folder, record, audio, run, portal, cli, replace):
    root = folder.parent
    if (audio.get("PIPEWIRE_REMOTE") != REMOTE or audio.get("PIPEWIRE_RUNTIME_DIR") != str(root)
            or audio.get("XDG_RUNTIME_DIR") != str(root) or (root / REMOTE).is_symlink()
            or not (root / REMOTE).is_socket()):
        raise ValueError("expected a dedicated PipeWire socket")

    def owner(proc, graph):
        objects = json.loads(run(audio, "pw-dump"))
        client = active_client(objects, graph)
        if graph["tone-mic"] == original and replacing:
            props, = [obj["info"]["props"] for obj in objects if obj["id"] == original[0]]
            if props.get("factory.name") != "audiotestsrc" or props.get("media.class") != "Audio/Source":
                raise ValueError("expected disposable test microphone")
        task = capture_task(objects, graph)
        verify_recorder(task, proc, portal, cli)
        return client, int(task.parents[2].name)

    replacing = row["manual_recovery"] == "replace"
    row["stage"] = "publish"
    scenario = "retry-missing-mic" if replacing else "audio-server-fixed"
    proc, log, graph, wait = record(scenario, folder, 5)
    original = graph["tone-mic"]
    wait((folder / "00002.mp4").is_file)
    published = snapshot(folder)
    client, pid = owner(proc, graph)
    replacement = None
    refused = root / "recovered"
    if replacing:
        row["stage"] = "replace"
        issued = monotonic_ns()
        run(audio, "pw-cli", "destroy", str(original[0]))
        changed = monotonic_ns()
        replacement = replace()
        check_replacement(json.loads(run(audio, "pw-dump")), graph, replacement)
        row["stage"] = "refuse"
    else:
        row["stage"] = "revoke"
        # A permissions readback may race the CLI exit. Require the typed failure.
        issued = monotonic_ns()
        run(audio, "pw-cli", "--", "permissions", str(client), str(original[0]), "-----")
        changed = monotonic_ns()
    code = proc.wait(timeout=12)
    closed = monotonic_ns()
    log.seek(0)
    if replacing:
        row["refusal"] = check_refusal(code, log.read())
    else:
        check_failure(code, log.read())
    paths = inventory(folder, True)
    saved = snapshot(folder)
    if (len(paths) < 2 or any(saved.get(p.name) != published.get(p.name) for p in paths[:2])
            or (refused.exists() and (not replacing or any(refused.iterdir())))):
        raise ValueError("unexpected retry output or published file changed on interruption")

    recovered = root / "selected" if replacing else refused
    row["stage"] = "restart"
    edited = row["aac_edits"]
    try:
        if recovered.exists():
            raise ValueError("expected a fresh recording directory")
        started = monotonic_ns()
        proc, log, current, wait = record("trace-edits" if edited else "trace-segments", recovered, 3)
        linked = monotonic_ns()
        bounds = first_publication(wait, (recovered / "00001.mp4").is_file, started)
        row["publication"] = recovery_times(issued, changed, closed, started, linked, bounds)
        _, new_pid = owner(proc, current)
        verify_fresh(graph, current, pid, new_pid, replacement)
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
    from linux_cut_pattern import timing
    row["cadence"] = picture_cadence(text, row["mix"])
    row["video"] = timing(text, row["mix"]["retry_frames"])
    row["stage"] = "published-playback"
    row["first"] = decoded(folder, interrupted=True, marker=ORIGINAL_MIC if replacing else None)
    if replacing and row["first"]["pictures"] != row["refusal"]["saved"]:
        raise ValueError("saved picture count differs from published prefix")
    row["stage"] = "recovered-playback"
    row["fresh"] = decoded(recovered, edited=edited, marker=ALTERNATE_MIC if replacing else None,
                           evidence=row.setdefault("restart", {}) if replacing else None)
    if edited:
        from retry_edits import verify_report
        verify_report(text, row["fresh"]["edits"])
    row["stage"] = "complete"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--aac-edits", action="store_true", help="apply edits on the new recording")
    parser.add_argument("--replace-mic", action="store_true", help="replace the microphone under its original name")
    args = parser.parse_args()
    row = dict(manual_recovery="replace" if args.replace_mic else "revoke", aac_edits=args.aac_edits)
    try:
        trial(args.cli.resolve(), args.portal.resolve(), 30, row)
    finally:
        print(json.dumps(row, allow_nan=False))


if __name__ == "__main__":
    main()
