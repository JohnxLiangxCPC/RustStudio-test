"""Compare independently decoded and uninterrupted AAC at actual Full HD mixer losses."""
from array import array
from itertools import accumulate
import math
import subprocess
import sys

from empty_mix import shared_parts
from recording_content import LEAD_IN, ORIGINAL_MIC, SHORT, joined_aac, stereo_windows, tone_level, tone_window
from recording_xruns import mixer_report


def input_windows(losses, frames, cuts, separate, joined, tracks):
    """Measure each restored tone even while the other source is still missing."""
    for name, hz in (("system", 660), ("microphone", ORIGINAL_MIC)):
        following = frames
        measured = []
        for i in range(len(losses)-1, -1, -1):
            row = losses[i]
            if name not in row["inputs"]:
                continue
            end = row["start"] + row["frames"]
            available = following-end
            following = row["start"]
            if not available and end < frames:
                continue  # The same input is missing in the adjacent partition.
            measured.append((end, available))
            if available < SHORT:
                continue
            stop = end + SHORT
            # Any intersecting loss in this complete window belongs to the peer.
            peer = 0
            for j in range(i+1, len(losses)):
                other = losses[j]
                if other["start"] >= stop:
                    break
                peer += min(stop-other["start"], other["frames"])
            restart = sum(max(0, min(stop, cut+1024)-max(end, cut)) for cut in cuts)
            sample = dict(peer_missing=peer, restart_frames=restart)
            for mode, pcm in (("independent", separate), ("continuous", joined)):
                sample[mode] = [tone_level(tone_window(pcm, end, ch), hz) for ch in (0, 1)]
            row.setdefault("input_returns", {})[name] = sample
        if tracks is not None and "mix_returns" in tracks[name]:
            expected = [(r["end"], r["continuous"]) for r in tracks[name]["mix_returns"]]
            if expected != measured[::-1]:
                raise ValueError("decoded return windows disagree with mixer coverage")


def measure(separate, joined, counts, frames, ranges, *, presented=None, cut_report=None, tracks=None):
    """Use one lead-in across the whole recording, including cuts inside a loss."""
    if (frames <= 0 or any(type(n) is not int or n <= 0 for n in counts)
            or sum(counts) != (frames + LEAD_IN + 1023)//1024
            or len(joined) != sum(counts)*2048):
        raise ValueError("incorrect Full HD AAC coverage")
    lengths = [n*1024 for n in counts] if presented is None else presented
    if (len(lengths) != len(counts) or any(type(n) is not int or n <= 0 for n in lengths)
            or len(separate) != 2*sum(lengths)
            or presented is not None and sum(lengths) != frames + LEAD_IN):
        raise ValueError("incorrect Full HD presentation length")
    for packets, end in zip(accumulate(counts), accumulate(lengths), strict=True):
        if not 0 <= packets*1024 - end < 1024:
            raise ValueError("incorrect Full HD AAC packet boundary")
    cuts = [end - LEAD_IN for end in accumulate(lengths[:-1])]

    def window(start, end, *, tones=False):
        left, right = 2*(LEAD_IN+start), 2*(LEAD_IN+end)
        overlap = sum(max(0, min(end, cut+1024)-max(start, cut)) for cut in cuts)
        sample = dict(restart_frames=overlap)
        for label, pcm in (("independent", separate), ("continuous", joined)):
            levels = [math.sqrt(math.fsum(x*x for x in pcm[left+i:right:2])/(end-start)) for i in (0, 1)]
            if not all(math.isfinite(x) for x in levels):
                raise ValueError("nonfinite decoded AAC")
            sample[label] = dict(rms=levels)
            if tones:
                sample[label]["tones"] = stereo_windows(pcm, [start])
        sample["max_difference"] = max(abs(separate[i]-joined[i]) for i in range(left, right))
        return sample

    result = []
    previous = 0
    for i, part in enumerate(ranges):
        start, size = part["start"], part["frames"]
        end = start + size
        following = ranges[i+1]["start"] if i+1 < len(ranges) else frames
        inputs = {key: part[key]["gaps"] for key in ("system", "microphone") if key in part}
        if not inputs or not previous <= start < end <= following <= frames:
            raise ValueError("invalid mixer loss partition")
        # Only compare full adjacent windows where neither input was missing.
        result.append(dict(start=start, frames=size, inputs=inputs, missing=window(start, end),
                           before=window(start-SHORT, start, tones=True) if start-previous >= SHORT else None,
                           after=window(end, end+SHORT, tones=True) if following-end >= SHORT else None))
        # The RMS of the entire loss cannot distinguish a declared EMPTY
        # suffix from preceding missing audio. Decode on the same timeline,
        # including any decoder restart that falls within one of the parts.
        if tracks is not None and len(inputs) == 2:
            def holes(a, b):
                spans = tracks.get("buffered_holes")
                if spans is None:
                    return None
                return sum(max(0, min(b, s["start"]+s["frames"])-max(a, s["start"])) for s in spans)

            result[-1]["buffered_holes"] = holes(start, end)
            pieces = list(shared_parts(tracks, start, end, inputs))
            if len(pieces) > 1:
                result[-1]["empty_windows"] = [
                    dict(start=a, frames=b-a, marked=label, buffered_holes=holes(a, b), **window(a, b))
                    for label, a, b in pieces
                ]
        previous = end
    input_windows(result, frames, cuts, separate, joined, tracks)
    if cut_report is not None:
        for index, cut in enumerate(cuts, 2):
            if not SHORT <= cut <= frames-1024:
                raise ValueError("incomplete AAC cut window")
            # Compare identical mix positions within each recording. A restart
            # can attenuate tones even when the mixer received every sample.
            missing = sum(max(0, min(cut+1024, r["start"]+r["frames"]) - max(cut-SHORT, r["start"]))
                          for r in ranges)
            cut_report.append(dict(file=index, start=cut, missing=missing,
                                   before=window(cut-SHORT, cut, tones=True),
                                   after=window(cut, cut+SHORT, tones=True),
                                   first_1024=window(cut, cut+1024)))
    return result


def pause_recovery(start, frames, ranges, separate, joined, counts, presented):
    """Compare the first 50 ms of sustained coverage against both AAC decode paths."""
    from recording_content import decoded_recovery

    if type(start) is not int or not 0 <= start < frames:
        raise ValueError("invalid private pause reference")
    stop = min(frames, start+48_000)
    until = dict(system=start, microphone=start, both=start)
    last = 0
    for part in ranges:
        a, b = part["start"], part["start"]+part["frames"]
        if not last <= a < b <= frames or not ("system" in part or "microphone" in part):
            raise ValueError("invalid pause mixer coverage")
        last = b
        for name, cursor in until.items():
            if (name == "both" or name in part) and cursor < b and a < cursor+5*SHORT:
                until[name] = b
    delay = {name: end-start if end+5*SHORT <= stop else None for name, end in until.items()}
    result = dict(start=start, checked_frames=stop-start, mixer=delay)
    for mode, pcm in (("independent", separate), ("continuous", joined)):
        result[mode] = decoded_recovery(pcm, start, stop, counts, presentation=presented)
    return result


def decode_losses(folder, segments, separate, text, tracks, frames, *, edited=False, gst=False, pause_end=None):
    total, mix = mixer_report(text, tracks)
    if total != frames or not mix or mix["ranges"] is None:
        raise ValueError("need complete mixer coverage for AAC comparison")
    counts = [s["audio_packets"] for s in segments]
    with joined_aac(folder, segments, edited=edited) as source:
        joined = array("f", subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-f", "aac", "-i", "pipe:0",
             "-map", "0:a:0", "-f", "f32le", "pipe:1"], stdin=source, timeout=30))
    if sys.byteorder != "little":
        joined.byteswap()
    presented = [s["presented"] for s in segments] if edited else None
    report = dict(edited=edited, cuts=[])
    losses = measure(separate, joined, counts, frames, mix["ranges"], presented=presented,
                     cut_report=report["cuts"], tracks=tracks)
    if pause_end is not None:
        report["pause_recovery"] = pause_recovery(pause_end, frames, mix["ranges"], separate, joined,
                                                  counts, presented)
    if edited:
        from retry_edits import compare_segments
        report["segments"] = compare_segments(separate, joined, presented)
    if gst:
        from full_hd_gst import playback
        lengths = presented if edited else [n*1024 for n in counts]
        report["gstreamer"] = playback(folder, segments, lengths, separate, joined)
    return losses, report
