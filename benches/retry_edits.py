"""Compare a Linux retry's edited MP4 presentations with one continuous AAC decode."""
from array import array
import math
import subprocess
import sys

import seek_frames
from segment_tools import verify_edit_line
from recording_content import LEAD_IN, SHORT, joined_aac, recovery_edges, weak_stereo_windows
from windows_segments import check_edit, inspect_packets


def verify_report(text, edits):
    return verify_edit_line(text, [s["frames"] for s in edits])


def presentation(text, edits):
    """Validate the report from just this attempt against its published MP4s."""
    result = dict(frames=verify_report(text, edits), seeks=sum(s["seeks"] for s in edits),
                  peak=max(s["peak"] for s in edits), last=edits[-1]["frames"])
    summary, = (line for line in text.splitlines() if line.startswith("Linux AAC edits"))
    if "For a full AAC decode without edits," in summary:
        start = edits[-1]["leading"]
        end = start+result["last"]
        if f"keep frames {start}..{end} (zero-based, end excluded)" not in summary:
            raise ValueError("last AAC window differs from MP4 edit")
        result["last_window"] = [start, end]
    return result


def segment(path, fps, previous, *, expected_size=None):
    part = inspect_packets(path, fps, fps=fps, linux_edits=True)
    width, height = (1280, 720) if expected_size is None else expected_size
    if (width*9 != height*16 or part.profile != f"{height}p{fps}"
            or not hasattr(part, "leading")):
        raise ValueError("missing requested Linux AAC edit")
    unique = check_edit(part, previous, linux_edits=True)
    seeks = seek_frames.check(path, part, edited=True)
    return part, dict(video_packets=part.frames, audio_packets=unique, leading=part.leading,
                      padding=part.padding, seeks=len(seeks))


def trim(pcm, length, padding):
    # Some decoders expose the entire last packet, even for an exact edit.
    if (length <= 0 or not 0 <= padding < 1024 or len(pcm) % 2
            or not length <= len(pcm)//2 <= length+padding):
        raise ValueError("edited AAC decode outside presentation bounds")
    return pcm[:2*length]


def compare_segments(separate, continuous, lengths):
    if (not lengths or min(lengths) <= 0 or len(separate) != 2*sum(lengths)
            or not len(separate) <= len(continuous) < len(separate)+2048):
        raise ValueError("edited AAC duration mismatch")
    start = 0
    result = []
    for length in lengths:
        end = start+2*length
        errors = [abs(x-y) for x, y in zip(separate[start:end], continuous[start:end], strict=True)]
        if not all(map(math.isfinite, errors)):
            raise ValueError("nonfinite edited AAC sample")
        peak = max(errors)
        if peak > .001:
            raise ValueError(f"edited AAC differs at segment {len(result)+1}, peak {peak:.7f}")
        result.append(dict(start=start//2, frames=length, first_peak=max(errors[:2048]), peak=peak))
        start = end
    return result


def decode(folder, frames, segments, step, ends, *, on_decode=None, microphone_marker=None,
           system_hz=660):
    def pcm(source, stream=None):
        values = array("f", subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", *source,
             "-map", "0:a:0", "-ac", "2", "-f", "f32le", "pipe:1"], stdin=stream, timeout=30))
        if sys.byteorder != "little":
            values.byteswap()
        return values

    lengths = [s["video_packets"]*step for s in segments]
    if sum(lengths) != frames+LEAD_IN:
        raise ValueError("edited video duration disagrees with source pictures")
    separate = array("f")
    for i, (s, length) in enumerate(zip(segments, lengths, strict=True), 1):
        samples = pcm(["-i", folder/f"{i:05d}.mp4"])
        separate.extend(trim(samples, length, s["padding"]))
    with joined_aac(folder, segments, edited=True) as packets:
        continuous = pcm(["-f", "aac", "-i", "pipe:0"], packets)
    if len(continuous) != 2048*sum(s["audio_packets"] for s in segments):
        raise ValueError("edited AAC packet count after deduplication")
    report = compare_segments(separate, continuous, lengths)
    if on_decode is not None:
        on_decode(segments, lengths, separate, continuous)
    for row, s in zip(report, segments, strict=True):
        row.update({k: s[k] for k in ("leading", "padding", "audio_packets", "seeks")})
    # The window reader expects complete packets, but analyzes only presented frames.
    separate.extend([0.] * (len(continuous)-len(separate)))
    result = dict(windows=frames//SHORT, edits=report,
                  independent=weak_stereo_windows(separate, frames, microphone_marker=microphone_marker,
                                                  system_hz=system_hz),
                  continuous=weak_stereo_windows(continuous, frames, microphone_marker=microphone_marker,
                                                 system_hz=system_hz))
    if ends is not None:
        result["edges"] = dict(independent=recovery_edges(separate, frames, ends),
                               continuous=recovery_edges(continuous, frames, ends))
    return result
