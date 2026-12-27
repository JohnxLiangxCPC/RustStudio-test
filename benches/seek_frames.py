"""Compare sampled MP4 playback with fresh input seeks, using the native 48 kHz clock."""

import array
import hashlib
import re
import subprocess
import sys

from aac_sections import describe_noise
from segment_tools import packet_rows, stream_output
from video_modes import MODES


def checkpoints(frames, fps=30):
    """Include the ends, inter pictures, and both five-second flash locations."""
    if frames <= 0:
        raise ValueError("empty segment")
    return sorted({i for i in (0, 1, fps, 5 * fps, frames // 2 + 1, frames - 5 * fps, frames - 1)
                   if 0 <= i < frames})


def audio_frame(frame, step, samples):
    # AAC packets follow their starts. The previous file can own up to 1023
    # samples across a cut, more than one 60 fps video interval. In that case
    # compare the final local PCM block while still seeking the last picture.
    if samples <= 0 or (frame + 1) * step - samples >= 1024:
        raise ValueError("missing audio at seek point")
    return min(frame, (samples - 1) // step)


def parse_hashes(text, profile, targets, samples):
    """Require original local timestamps even when all selected pictures are black."""
    mode = MODES[profile]
    step = mode.step
    sizes = {}
    for frame in targets:
        ticks = frame * step
        audio_ticks = audio_frame(frame, step, samples) * step
        audible = min(step, samples - audio_ticks)
        sizes[0, ticks] = (step, mode.width * mode.height * 3 // 2)
        sizes[1, audio_ticks] = (audible, audible * 4)
    clocks = {}
    hashes = {}
    for row in text.splitlines():
        if row.startswith("#tb "):
            index, rate = row[4:].split(":")
            if int(index) in clocks:
                raise ValueError("duplicate time base")
            clocks[int(index)] = rate.strip()
        if row.startswith("#") or not row.strip():
            continue
        track, dts, pts, duration, size, digest = (field.strip() for field in row.split(","))
        key = int(track), int(pts)
        if (int(dts) != key[1] or key in hashes
                or sizes.get(key) != (int(duration), int(size))
                or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ValueError(f"unexpected decoded track {track} at tick {pts}")
        hashes[key] = digest
    if clocks != {0: "1/48000", 1: "1/48000"} or hashes.keys() != sizes.keys():
        raise ValueError("incomplete seek evidence or incorrect clock")
    return hashes


def timestamp(frame, fps):
    # Avoid rounding up a repeating fraction past the desired video frame.
    return f"{frame * 1_000_000 // fps}us"


def audio_input(frame, mode, samples, edited, *, fresh):
    start = max(0, frame - mode.fps // 10) if fresh else 0
    # An explicit -ss 0 can skip negative-PTS AAC history in a file
    # with an edit list. Open that stream at its coded beginning.
    args = ["-ss", timestamp(start, mode.fps)] if fresh and (start or not edited) else []
    skip = (frame - start) * mode.step
    keep = min(mode.step, samples - frame * mode.step)
    return args, f"atrim=start_sample={skip}:end_sample={skip + keep}", keep


def decode(path, profile, samples, targets, *, seek=False, edited=False):
    mode = MODES[profile]
    step = mode.step
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-copyts"]
    if seek:
        target, = targets
        audio = audio_frame(target, step, samples)
        args, trim, _ = audio_input(audio, mode, samples, edited, fresh=True)
        # Seek the video directly. Use a separate demuxer for audio so AAC
        # overlap can be reconstructed without changing the video seek.
        command += ["-ss", timestamp(target, mode.fps), "-i", path]
        command += args + ["-i", path, "-map", "0:v:0", "-map", "1:a:0"]
        command += ["-af", f"{trim},asetnsamples=n={step}:p=0", "-vf", "trim=end_frame=1"]
    else:
        select = "+".join(f"eq(n\\,{n})" for n in targets)
        audio_targets = sorted({audio_frame(n, step, samples) for n in targets})
        audio_select = "+".join(f"eq(n\\,{n})" for n in audio_targets)
        command += ["-i", path, "-map", "0:v:0", "-map", "0:a:0", "-vf", f"select={select}",
                    "-af", f"atrim=end_sample={samples},asetnsamples=n={step}:p=0,aselect={audio_select}"]
    command += ["-fps_mode", "passthrough", "-enc_time_base:v", "1/48000",
                "-c:v", "rawvideo", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le",
                "-f", "framehash", "-hash", "sha256", "-"]
    output = subprocess.check_output(command, timeout=60 if seek else max(60, samples // 48000 * 2),
                                     text=True)
    return parse_hashes(output, profile, targets, samples)


def covering_packets(rows, first, end, locations=None):
    """Keep only AAC packets overlapping the requested half-open PCM interval."""
    packets = []
    cursor = first
    for fields in packet_rows(rows):
        pts = int(fields["pts"])
        duration = int(fields["duration"])
        if pts >= end or pts + duration <= first:
            continue
        digest = fields["data_hash"]
        if (int(fields["dts"]) != pts or not 0 < duration <= 1024
                or max(first, pts) != cursor
                or not re.fullmatch(r"SHA256:[0-9a-f]{64}", digest)):
            raise ValueError("Invalid AAC packet at seek point")
        packets.append((pts, duration, digest))
        if locations is not None:
            locations.append(fields)
        cursor = pts + duration
    if cursor < end:
        raise ValueError("Incomplete AAC packet range at seek point")
    return packets


def packet_difference(path, profile, samples, frame, edited):
    """Independently seek the demuxer. Equal packets cannot excuse a PCM mismatch."""
    mode = MODES[profile]
    first = frame * mode.step
    end = min(first + mode.step, samples)
    windows = []
    locations = []
    for fresh in (False, True):
        args, _, _ = audio_input(frame, mode, samples, edited, fresh=fresh)
        start = args[1] if args else ""
        until = (end * 1_000_000 + 47_999) // 48_000
        command = ["ffprobe", "-v", "error", "-select_streams", "a:0",
                   "-read_intervals", f"{start}%{until}us", "-show_packets",
                   "-show_data_hash", "sha256", "-show_entries",
                   "packet=stream_index,pts,dts,duration,pos,size,data_hash:packet_side_data=",
                   "-of", "compact=p=0", path]
        with stream_output(command) as rows:
            windows.append(covering_packets(rows, first, end, locations if fresh else None))
    if windows[0] != windows[1]:
        return "covering AAC packets differ"
    return f"{len(windows[0])} covering AAC packets match, {describe_noise(path, locations)}"


def audio_difference(path, profile, samples, frame, edited, expected, actual):
    """Report only reproducible differences from the exact hashed PCM blocks."""
    mode = MODES[profile]
    blocks = []
    for fresh, digest in ((False, expected), (True, actual)):
        args, trim, keep = audio_input(frame, mode, samples, edited, fresh=fresh)
        command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-copyts"]
        command += args + ["-i", path, "-map", "0:a:0", "-af", trim, "-f", "s16le", "-"]
        raw = subprocess.check_output(command, timeout=max(60, 2 * frame // mode.fps))
        if len(raw) != 4 * keep or hashlib.sha256(raw).hexdigest() != digest:
            return "PCM diagnostics did not reproduce both hashes"
        block = array.array("h", raw)
        if sys.byteorder != "little":
            block.byteswap()
        blocks.append(block)
    differences = [abs(a - b) for a, b in zip(*blocks)]
    changed = sum(bool(v) for v in differences)
    rms = (sum(v * v for v in differences) / len(differences)) ** 0.5
    return (f"{changed}/{len(differences)} S16 samples differ, "
            f"peak={max(differences)}, rms={rms:.4f}")


def check(path, part, *, edited):
    mode = MODES[part.profile]
    step = mode.step
    targets = checkpoints(part.frames, mode.fps)
    samples = part.frames * step
    if not edited:
        samples = min(samples, part.packets * 1024)
    expected = decode(path, part.profile, samples, targets)
    for target in reversed(targets):
        actual = decode(path, part.profile, samples, [target], seek=True, edited=edited)
        for track, frame in enumerate((target, audio_frame(target, step, samples))):
            key = track, frame * step
            if actual[key] != expected[key]:
                kind = "video" if track == 0 else "audio"
                message = f"{kind} seek mismatch at frame {frame}"
                if kind == "audio":
                    try:
                        detail = audio_difference(path, part.profile, samples, frame, edited,
                                                  expected[key], actual[key])
                    except (OSError, subprocess.SubprocessError):
                        detail = "PCM diagnostics unavailable"
                    try:
                        packets = packet_difference(path, part.profile, samples, frame, edited)
                    except (KeyError, ValueError, OSError, subprocess.SubprocessError):
                        packets = "AAC packet diagnostics unavailable"
                    message += f" ({detail}, {packets})"
                raise ValueError(message)
    return targets
