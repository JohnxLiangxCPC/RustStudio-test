"""Compare five-minute Linux AAC edit windows against one continuous decode."""
from array import array
import json
from pathlib import Path
import subprocess
import sys

from av_sync import Timeline
from full_hd_gst import play
from linux_cut_players import mpv
from segment_tools import inventory, joined_aac, stream_output
from windows_segments import inspect_packets


def layout(directory, seconds):
    files, _ = inventory(directory, interrupted=False)
    clock = Timeline("linux", seconds, 300, aac_edits=True)
    for index, path in enumerate(files, 1):
        part = inspect_packets(path, clock.interval, linux_edits=True)
        # This fixture prepends a black frame before the first 30-frame GOP.
        # The first eligible IDR follows frame 9001, then every 9000 frames.
        expected = min(clock.target-clock.frames, clock.interval + int(index == 1))
        if part.frames != expected:
            raise ValueError("expected keyframe on five-minute cut")
        clock.append(part, index == len(files))
    if clock.frames != clock.target:
        raise ValueError("incomplete timeline")
    return files, clock.edits


def compare(samples, reference, allowance):
    if len(samples) % 2 or not reference or len(reference) % 8:
        raise ValueError("incomplete stereo PCM")
    extra = len(samples)//2 - len(reference)//8
    # Compare only audible frames, even for a player with excess output.
    # Check bytes first to avoid unpacking long stretches of silence.
    view = memoryview(samples).cast("B")
    same = view[:len(reference)] == reference
    if not same and extra >= 0:
        expected = array("f", reference)
        if sys.byteorder != "little":
            expected.byteswap()
        same = memoryview(samples)[:len(expected)] == memoryview(expected)
    return dict(extra=extra, length_ok=0 <= extra <= allowance, matches=same)


def ffmpeg(path):
    raw = subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path,
        "-map", "0:a:0", "-f", "f32le", "-"], timeout=30)
    samples = array("f", raw)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def verify(directory, seconds):
    files, edits = layout(directory, seconds)
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-f", "aac", "-i",
               "pipe:0", "-map", "0:a:0", "-f", "f32le", "-"]
    results = []
    with joined_aac(directory, files, edited=True) as packets, \
            stream_output(command, text=False, stdin=packets) as stream:
        for path, edit in zip(files, edits, strict=True):
            frames, padding = edit["frames"], edit["padding"]
            reference = stream.read(frames*8)
            if len(reference) != frames*8:
                raise ValueError("short continuous decode")
            results.append(dict(
                **edit, ffmpeg=compare(ffmpeg(path), reference, padding),
                gst=compare(play(path), reference, 1),
                mpv=compare(mpv(path), reference, padding),
                trimmed=compare(mpv(path, edit=(edit["leading"], frames)), reference, 0)))
        if len(stream.read(edits[-1]["padding"]*8+1)) != edits[-1]["padding"]*8:
            raise ValueError("incorrect continuous tail")
    return results


if __name__ == "__main__":
    print(json.dumps(dict(stage="complete", files=verify(Path(sys.argv[1]), int(sys.argv[2])))))
