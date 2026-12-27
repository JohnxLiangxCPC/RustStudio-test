"""Independently verify Windows CLI or Lite MP4 recordings one segment at a time."""

import argparse
from dataclasses import dataclass
import json
from math import gcd
import os
from pathlib import Path
import re
import subprocess

import seek_frames
from audio_gaps import file_ranges, incomplete_gap, shared_gap, shared_loss_totals
from macos_h264 import PROFILES
from video_modes import MODES
from segment_tools import (check_stop, inventory, is_idr, packet_rows, read_report, reconcile_failure,
                           source_pictures, stop_timing, stream_output)


@dataclass(frozen=True)
class Part:
    profile: str
    frames: int
    packets: int


def metadata(streams, *, fps=30, edited=False):
    video, audio = streams
    profile = next((name for name, mode in MODES.items()
                    if mode == (video["width"], video["height"], fps)), None)
    if (profile is None or video["codec_name"] != "h264" or video["pix_fmt"] != "yuv420p"
            or int(video["nal_length_size"]) != 4 or audio["codec_name"] != "aac"
            or audio["profile"] != "LC" or audio["channels"] != 2
            or audio["sample_rate"] != "48000"):
        raise ValueError(f"Expected 720p{fps} or 1080p{fps} AVC and 48 kHz stereo AAC-LC")
    for index, (stream, step) in enumerate(zip(streams, (MODES[profile].step, 1024))):
        count = int(stream["nb_frames"])
        duration = count * step
        if edited and index == 1:
            duration = int(video["duration_ts"])
            if fps != 30 or not 1024 <= count * step - duration < 4096:
                raise ValueError("Incorrect edited AAC coverage")
        if (stream["index"] != index or count <= 0 or stream["time_base"] != "1/48000"
                or stream["start_pts"] != 0 or stream["duration_ts"] != duration):
            raise ValueError(f"Incorrect track {index} origin, rate or duration")
    return Part(profile, int(video["nb_frames"]), int(audio["nb_frames"]))


def media_bounds(file):
    """Skip the payload, including large mdat boxes, without buffering media."""
    length = file.seek(0, os.SEEK_END)
    offset = 0
    for expected in (b"ftyp", b"mdat", b"moov"):
        file.seek(offset)
        header = file.read(8)
        if len(header) != 8 or header[4:] != expected:
            raise ValueError(f"Expected MP4 box {expected.decode()}")
        size = int.from_bytes(header[:4], "big")
        if size == 1:
            size = int.from_bytes(file.read(8), "big")
        offset += size
        if not file.tell() < offset <= length:
            raise ValueError("Incomplete or empty MP4 box")
        if expected == b"mdat":
            bounds = (file.tell(), offset)
    if offset != length:
        raise ValueError("Unexpected data after movie index")
    return bounds


def coded(rows, file, part, interval, *, final_start=None):
    start, end = media_bounds(file)
    counts = [0, 0]
    for fields in packet_rows(rows):
        track = int(fields["stream_index"])
        if track not in (0, 1):
            raise ValueError("Unexpected track")
        index = counts[track]
        step = (MODES[part.profile].step, 1024)[track]
        if (int(fields["pts"]) != index * step or int(fields["dts"]) != index * step
                or int(fields["duration"]) != step):
            raise ValueError(f"Discontinuous track {track} at packet {index}")
        pos, size = int(fields["pos"]), int(fields["size"])
        if pos < start or size <= 0 or pos + size > end or "C" in fields["flags"]:
            raise ValueError(f"Invalid track {track} payload at packet {index}")
        if track == 0:
            key = is_idr(file, pos, size)
            if key != ("K" in fields["flags"]) or (index == 0 and not key):
                raise ValueError(f"Invalid IDR or keyframe flag at frame {index}")
            if key and index >= interval:
                # During drain a final 60 fps IDR stays with the preceding
                # AAC packet if no new packet starts in its 800 ticks.
                # AAC boundaries are global, even when file PTS resets.
                if final_start is None or index + 1 != part.frames:
                    raise ValueError(f"Skipped eligible IDR at frame {index}")
                start = (final_start + index) * step
                ticks_until_next_packet = (-start) % 1024
                if ticks_until_next_packet < step:
                    raise ValueError(f"Skipped eligible IDR at frame {index}")
        counts[track] += 1
    if counts != [part.frames, part.packets]:
        raise ValueError("Packet counts differ from the movie index")


def inspect_packets(path, interval, *, fps=30, final_start=None):
    streams = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries",
        "stream=index,codec_name,width,height,pix_fmt,nal_length_size,profile,channels,"
        "sample_rate,time_base,start_pts,duration_ts,nb_frames", "-of", "json", path], timeout=60)
    tracks = json.loads(streams)["streams"]
    _, audio = tracks
    edited = audio["duration_ts"] != int(audio["nb_frames"]) * 1024
    part = metadata(tracks, fps=fps, edited=edited)
    # Read the physical stream too. Playback edits must not conceal invalid
    # payload offsets, missing IDRs or discontinuities in the coded timeline.
    raw = ["-ignore_editlist", "1"] if edited else []
    command = ["ffprobe", "-v", "error", *raw, "-show_packets", "-show_entries",
               "packet=stream_index,pts,dts,duration,pos,size,flags:packet_side_data=",
               "-of", "compact=p=0", path]
    with path.open("rb") as file, stream_output(command) as rows:
        coded(rows, file, part, interval, final_start=final_start)
    if edited:
        from macos_segments import coded as edited_packets
        command = ["ffprobe", "-v", "error", "-show_packets", "-show_data_hash", "sha256",
                   "-show_entries", "packet=stream_index,pts,dts,flags,data_hash:packet_side_data=",
                   "-of", "compact=p=0", path]
        with stream_output(command) as rows:
            return edited_packets(rows, part.profile, part.frames, part.packets)
    return part


def check_edit(part, previous):
    """Return the count of new packets, retaining the first silent packet once."""
    edited = hasattr(part, "leading")
    if previous is not None and edited != hasattr(previous, "leading"):
        raise ValueError("Changed AAC edit policy across files")
    if not edited:
        return part.packets
    if previous is None:
        if part.leading != 1024:
            raise ValueError("Expected one AAC packet of Windows preroll")
        return part.packets
    if (len(part.prefix) != 3 or part.prefix != previous.suffix
            or part.leading != 3072 - previous.padding):
        raise ValueError("Changed AAC history or cut position")
    return part.packets - 3


def decoded(rows, part):
    """Check coded duration or the edited presentation and optional tail padding."""
    clocks = {}
    ends = [0, 0]
    for row in rows:
        if row.startswith("#tb "):
            index, rate = row[4:].strip().split(":")
            clocks[int(index)] = rate.strip()
        if row.startswith("#"):
            continue
        track, dts, pts, duration, size = map(int, row.split(",")[:5])
        if track not in (0, 1) or dts != pts or pts != ends[track] or duration <= 0:
            raise ValueError("Discontinuous decoded timestamps")
        if (track == 0 and (duration != 1 or size <= 0)) or (track == 1 and size != 8 * duration):
            raise ValueError("Incorrect decoded picture or stereo sample size")
        ends[track] += duration
    mode = MODES[part.profile]
    if hasattr(part, "leading"):
        audible = part.frames * mode.step
        complete = audible <= ends[1] <= audible + part.padding
    else:
        complete = ends[1] == part.packets * 1024
    if clocks != {0: f"1/{mode.fps}", 1: "1/48000"} or ends[0] != part.frames or not complete:
        raise ValueError("Decoded track rate or duration differs from the MP4 index")


def inspect(path, interval, *, fps=30, final_start=None):
    part = inspect_packets(path, interval, fps=fps, final_start=final_start)
    # A fresh decoder cannot borrow a reference picture from a previous file.
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
               "-i", path, "-map", "0:v:0", "-map", "0:a:0", "-fps_mode", "passthrough",
               "-c:v", "wrapped_avframe", "-c:a", "pcm_f32le", "-f", "framecrc", "-"]
    with stream_output(command) as rows:
        decoded(rows, part)
    return part


def verify(directory, seconds=300, interrupted=False, *, profile=None, expect_seconds=None,
           check_seeks=False, lead_frames=0, include_audio_counts=False, saved_frames=None,
           include_video_counts=False):
    """Accept one consistent Windows AAC layout or the unedited Linux layout."""
    fps = MODES[profile].fps if profile else 30
    if lead_frames not in (0, fps // 30):
        raise ValueError("Unsupported lead-in")
    if not 1 <= seconds <= 4294967295:
        raise ValueError("Expected a positive segment interval")
    if expect_seconds is not None and (interrupted or not 1 <= expect_seconds <= 4294967295 // fps):
        raise ValueError("Expected positive whole seconds for a complete recording")
    if saved_frames is not None and (interrupted or expect_seconds is not None or not 1 <= saved_frames <= 4294967295):
        raise ValueError("Expected a positive submitted frame count for a finalized prefix")
    interval = seconds * fps
    files, partial = inventory(directory, interrupted)
    frames = packets = delayed = max_delay = 0
    seeks = 0
    previous = None
    audio_counts = []
    video_counts = []
    for index, path in enumerate(files, 1):
        try:
            final = index == len(files) and partial is None
            part = inspect(path, interval, fps=fps, final_start=frames if final else None)
            if profile is None:
                profile = part.profile
            if part.profile != profile:
                raise ValueError(f"Expected {profile}, found {part.profile}")
            # A partial successor also proves this file ended on a cut.
            if not final:
                delay = part.frames - interval
                if delay < 0:
                    raise ValueError("Published segment ended before the cut target")
                delayed += int(delay > 0)
                max_delay = max(max_delay, delay)
            edited = hasattr(part, "leading")
            if lead_frames and edited:
                raise ValueError("Linux lead-in cannot use Windows edits")
            packets += check_edit(part, previous)
            previous = part
            frames += part.frames
            if include_audio_counts:
                audio_counts.append(part.packets)
            if include_video_counts or (edited and include_audio_counts):
                video_counts.append(part.frames)
            # Audio packets belong to the segment containing their start.
            # Rounding per file would accumulate drift at successive cuts.
            excess = packets * 1024 - frames * MODES[profile].step - (1024 if edited else 0)
            if not 0 <= excess < 1024:
                raise ValueError("Incorrect cumulative AAC coverage")
            if check_seeks:
                seeks += len(seek_frames.check(path, part, edited=edited))
        except (KeyError, ValueError, subprocess.SubprocessError, OSError) as error:
            raise ValueError(f"{path.name} failed verification ({error})") from error
    captured = frames - lead_frames
    # A clean stop needs a whole number of both video frames and 10 ms
    # audio blocks. Exclude the Linux lead-in before testing that boundary.
    common_rate = gcd(fps, 100)
    if saved_frames is not None:
        # A deadline can stop after any frame, unlike a normal stop. All
        # files must still be finalized and every accepted picture present.
        if captured != saved_frames:
            raise ValueError(f"Expected {saved_frames} saved pictures, found {captured}")
    elif not interrupted and (captured <= 0 or captured % (fps // common_rate)):
        raise ValueError(f"Complete recording did not stop at a {1000 // common_rate} ms boundary")
    if expect_seconds is not None and captured != fps * expect_seconds:
        raise ValueError(f"Expected {fps * expect_seconds} pictures, found {captured}")
    result = dict(profile=profile, frames=frames, seconds=frames / fps, audio_packets=packets,
                  segments=len(files), segment_seconds=seconds, delayed_cuts=delayed,
                  max_cut_delay_frames=max_delay, audio_excess_frames=excess,
                  interrupted=interrupted, partial=partial.name if partial else None)
    if saved_frames is not None:
        result.update(interrupted=True, saved_frames=captured)
    if edited:
        result["aac_leading_frames"] = 1024
    if include_audio_counts:
        result["audio_packets_by_file"] = audio_counts
    if include_video_counts or (edited and include_audio_counts):
        result["video_frames_by_file"] = video_counts
    if check_seeks:
        result["verified_seeks"] = seeks
    return result


def reconcile(path, result):
    """Cross-check file evidence, keeping the mixer's observations separate."""
    return match_completion(read_report(path), result)


def match_completion(output, result):
    if result["interrupted"]:
        raise ValueError("An interrupted recording cannot have a completion report")
    lines = [line for line in output.splitlines()
             if line.startswith("Windows recording ")]
    if len(lines) != 1:
        raise ValueError("Expected one Windows completion report")
    match = re.fullmatch(
        r"Windows recording (720p30|1080p30) frames=([0-9]+) segments=([0-9]+) "
        r"segment_seconds=([0-9]+) missing_system=([0-9]+) missing_microphone=([0-9]+) "
        r"missing_both=([0-9]+)", lines[0])
    if not match or match[1] != result["profile"]:
        raise ValueError("Invalid Windows completion report or profile mismatch")
    for field, value in zip(("frames", "segments", "segment_seconds"), match.groups()[1:4]):
        if result[field] != int(value):
            raise ValueError(f"Recording does not match reported {field}")
    system, microphone, both = map(int, match.groups()[4:])
    if min(system, microphone) < both or system + microphone - both > result["frames"] * 1600:
        raise ValueError("Impossible reported audio gap counts")
    evidence = dict(reported_missing_frames=dict(system=system, microphone=microphone, both=both))
    total = result["frames"] * 1600
    gap = shared_gap(output, both, total)
    if combined := incomplete_gap(output, total, evidence["reported_missing_frames"], gap):
        if "audio_packets_by_file" in result:
            lengths = ([n * 1600 for n in result["video_frames_by_file"]] if "aac_leading_frames" in result
                       else [n * 1024 for n in result["audio_packets_by_file"]])
            combined["files"] = file_ranges(lengths, combined["start"], combined["frames"])
        evidence["reported_longest_incomplete_gap"] = combined
    if pairs := shared_loss_totals(output, both, gap):
        evidence["reported_shared_loss_totals"] = pairs
    if gap is not None:
        evidence["reported_longest_shared_gap"] = gap
    evidence.update(stop_timing(output))
    evidence.update(source_pictures(output, result, platform="Windows"))
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--profile", choices=PROFILES, help="require this recording profile")
    parser.add_argument("--segment-seconds", type=int, default=300)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--expect-seconds", type=int, help="require this exact completed duration")
    mode.add_argument("--saved-frames", type=int, metavar="N",
                      help="require exactly N submitted pictures from an early save with no partial file")
    mode.add_argument("--interrupted", action="store_true",
                      help="check only published files, allowing one trailing partial")
    mode.add_argument("--failure-report", type=Path, metavar="FILE",
                      help="match published files against one CLI stderr or Lite failure report")
    parser.add_argument("--report", type=Path, help="stdout from one successful record-windows run")
    parser.add_argument("--check-seeks", action="store_true",
                        help="compare fresh picture and audio seeks with sequential decoding")
    parser.add_argument("--check-stop", action="store_true",
                        help="require an explicit stop through final publication within five seconds")
    args = parser.parse_args()
    if args.check_stop and not args.report:
        parser.error("--check-stop needs --report")
    if (args.interrupted or args.saved_frames is not None or args.failure_report) and args.report:
        parser.error("--report requires a normally completed recording")
    try:
        interrupted = args.interrupted or args.failure_report is not None
        result = verify(args.directory.resolve(), args.segment_seconds, interrupted,
                        profile=args.profile, expect_seconds=args.expect_seconds, saved_frames=args.saved_frames,
                        check_seeks=args.check_seeks, include_audio_counts=bool(args.report or args.failure_report),
                        include_video_counts=bool(args.report or args.failure_report))
        if args.report:
            result.update(reconcile(args.report, result))
        if args.failure_report:
            result.update(reconcile_failure(args.failure_report, result, platform="Windows"))
        result.pop("audio_packets_by_file", None)
        result.pop("video_frames_by_file", None)
        if args.check_stop:
            check_stop(result)
        print(json.dumps(result))
    except (OSError, ValueError) as error:
        parser.exit(1, f"Verification failed ({error})\n")


if __name__ == "__main__":
    main()
