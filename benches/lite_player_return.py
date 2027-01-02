"""A second silent player temporarily shortens the private Lite capture period."""
from contextlib import ExitStack
import json
from pathlib import Path

from recording_content import SHORT
from worker_trace_pair import NODES, frame_count, stop


def stable_tail(audio, frames):
    """Require both markers on both speakers after the first segment boundary."""
    count = audio["windows"]
    if type(count) is not int or count != frames//SHORT or (count-5)*SHORT < 48_000:
        raise ValueError("insufficient decoded audio after the first cut")
    result = {}
    for mode in ("independent", "continuous"):
        stable = count
        for name in ("system", "microphone"):
            for side in ("left", "right"):
                previous = -1
                for i in audio[mode][name][side]:
                    if type(i) is not int or not previous < i < count:
                        raise ValueError("invalid weak tone observations")
                    previous = i
                stable = min(stable, count-previous-1)
        if stable < 5:
            raise ValueError("weak tone in final five complete windows")
        result[mode] = stable
    return result


def compare_windows(restarted, continuous, cuts, frames):
    """Attribute only differing observations, preserving input, speaker and direction."""
    result = []
    for name in ("system", "microphone"):
        for side in ("left", "right"):
            a, b = (set(w[name][side]) for w in (restarted, continuous))
            for index in sorted(a ^ b):
                if type(index) is not int or not 0 <= index < frames//SHORT:
                    raise ValueError("invalid decoder comparison window")
                start = index*SHORT
                overlap = [cut["file"] for cut in cuts if start < cut["start"]+min(1024, cut["frames"])
                           and start+SHORT > cut["start"]]
                if len(overlap) > 1:
                    raise ValueError("ambiguous decoder restart")
                result.append(dict(source=name, speaker=side, window=index,
                                   weak="restart" if index in a else "continuous",
                                   first_packet=overlap[0] if overlap else None))
    return result


def inspect_restarts(inspect, folder, fps, count, *, edited=False):
    """Replay identical AAC bytes with zero, one and three packets of decoder history."""
    from aac_adts import packet_offsets
    from pipewire_retry_recording import decode_packets, replay_cuts
    from recording_content import joined_aac, weak_stereo_windows

    if fps != 30:
        raise ValueError("expected 30 fps Lite saves")
    frames = count*1600
    comparisons = []

    def compare(segments, lengths, independent, continuous):
        counts = [s["audio_packets"] for s in segments]
        expected = [s["video_packets"]*1600 if edited else s["audio_packets"]*1024 for s in segments]
        if lengths != expected:
            raise ValueError("unexpected AAC presentation lengths")
        reference = weak_stereo_windows(continuous, frames)
        with joined_aac(folder, segments, edited=edited) as stream:
            offsets = list(packet_offsets(stream, sum(counts)))
            offsets.append(stream.tell())

            def decode(start, end):
                return decode_packets(stream, offsets, start, end)

            if decode(0, sum(counts)) != continuous:
                raise ValueError("changed continuous AAC reference")
            for previous in (0, 1, 3):
                samples, cuts = replay_cuts(counts, frames, previous, continuous, decode)
                if previous == (3 if edited else 0) and samples[:len(independent)] != independent:
                    raise ValueError("replayed AAC differs from independent MP4 decode")
                windows = compare_windows(weak_stereo_windows(samples, frames), reference, cuts, frames)
                comparisons.append(dict(history=previous, cuts=cuts, differences=windows))

    result = inspect(folder, fps, count, edited=edited, on_decode=compare, on_audio=stable_tail)
    if len(comparisons) != 3 or any(len(c["cuts"]) != result["segments"]-1 for c in comparisons):
        raise ValueError("incomplete decoder comparisons")
    return dict(result, restarts=comparisons)


def player_switch(row, folder, start, run, nodes, link, audio, root, wait, original):
    """Adapt the two existing period checkpoints without forcing a driver quantum."""
    from full_hd_capture import playback_request
    from lite_preview_restart import EXTRA, join, verify_player
    from pipewire_retry_recording import capture_links

    initial, middle = row["lite_compare"], row["middle_period"]
    extra = reference = None
    row["link_checks"] = 0

    def snapshot(active):
        graph = nodes(audio)
        objects = json.loads(run(audio, "pw-dump"))
        playback_request(objects, graph["pw-play"], initial)
        running = {(o["id"], o["info"]["props"]["object.serial"]) for o in objects
                   if o["type"] == "PipeWire:Interface:Node" and o["info"].get("state") == "running"}
        sources = [graph[n] for n in ("pw-play", "test-output", "tone-mic", *NODES)]
        if (original.poll() is not None or not set(sources) <= running
                or (EXTRA in graph) != active or len(list(folder.glob("*/00001.partial.mp4"))) != 1):
            raise ValueError("unexpected source or recording state during player change")
        if active:
            verify_player(objects, graph, middle)
        return sources, capture_links(objects, graph)

    def change(frames):
        nonlocal extra, reference
        if frames == middle and reference is None:
            if row["link_checks"] >= 1 + int(row.get("hold_second", False) or row.get("hold_first", False)):
                raise ValueError("unexpected extra playback request")
            reference = snapshot(False)
            extra = join(start, run, nodes, link, audio, root, middle)
            return
        if frames != initial or extra is None or extra.poll() is not None:
            raise ValueError("unexpected playback transition")
        if snapshot(True) != reference:
            raise ValueError("input changed while the background player was active")
        stop(extra)
        wait(lambda: EXTRA not in nodes(audio))
        if snapshot(False) != reference:
            raise ValueError("input changed when the background player closed")
        reference = extra = None
        row["link_checks"] += 1
        row["links_retained"] = True

    return change


def run(lite, portal, initial, middle, *, hold_second=False, order=None, audit_cuts=False, preroll=False,
        trace=False, retry_slice=False):
    """Keep the original player and both capture links up during the change."""
    if type(retry_slice) is not bool or retry_slice and order is None:
        raise ValueError("scheduling retry requires both period lock settings")
    if type(trace) is not bool or trace and order is None:
        raise ValueError("paired tracing requires two extended recordings")
    if type(preroll) is not bool or preroll and (not audit_cuts or order is None):
        raise ValueError("preroll requires a five-segment cut audit")
    if type(audit_cuts) is not bool:
        raise ValueError("invalid cut audit")
    if type(hold_second) is not bool:
        raise ValueError("invalid second period setting")
    if order is not None and (hold_second or order not in ("on-first", "off-first")):
        raise ValueError("invalid period order")
    if (type(initial) is not int or type(middle) is not int or initial not in (256, 512)
            or middle not in (128, 256) or middle >= initial):
        raise ValueError("expected a shorter private playback request")
    from cut_pressure import Load
    from pipewire_retry_recording import trial

    row = dict(lite_compare=initial, middle_period=middle, temporary_playback=True, uninterrupted=True)
    if retry_slice:
        row["retry_slice"] = True
    if trace:
        row["trace_player"] = True
    if audit_cuts:
        row.update(audit_cuts=True, aac_edits=preroll)
    if hold_second:
        row.update(hold_second=True, second_request=960)
    if order is not None:
        row.update(hold_first=order == "on-first", hold_second=order == "off-first", second_request=960)
    with ExitStack() as stack:
        load = Load(stack, 0, True, None, unpinned=True, encoder_nice=0)
        before = frame_count(load.progress)
        trial(Path(lite).resolve(strict=True), Path(portal).resolve(strict=True), 30, row, profile=True)
        row["load_frames"] = frame_count(load.progress)-before
        if load.encoder.poll() is not None or row["load_frames"] <= 0:
            raise ValueError("competing encoder did not progress")
    if order is not None and any(t["decoded"]["segments"] != 5 or t["decoded"]["pictures"] < 123
                                 for t in row["takes"]):
        raise ValueError("incomplete extended player comparison")
    if (not row.get("links_retained") or row["link_checks"] != 1+int(hold_second or order is not None)
            or row["stage"] != "complete" or "pause" in row or "second_pause" in row):
        raise ValueError("incomplete uninterrupted player transition")
    return row
