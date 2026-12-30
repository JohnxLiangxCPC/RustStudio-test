"""Stop private Linux capture while a new one-second MP4 segment is open."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import time

from linux_cut_relink import MODES as RELINK_MODES
from linux_segments import reconcile
from segment_tools import check_stop, verify_stop
from windows_segments import verify as verify_tracks
from video_modes import MODES


AUDIO_MODES = ("observe", "pause", "near-cut", "long-cut", *RELINK_MODES)


def check_request(row, fps):
    if (set(row) != {"profile", "stop_cut", "delay_ms", "stage"}
            or row["profile"] not in MODES or MODES[row["profile"]].fps != fps
            or type(row["stop_cut"]) is not int or row["stop_cut"] not in (1, 2)
            or type(row["delay_ms"]) is not int or not 0 <= row["delay_ms"] <= 500):
        raise ValueError("expected an isolated first or second cut and 0..500 ms delay")


def prefix(folder, count, *, stopped=False):
    paths = {folder / f"{n:05d}.mp4" for n in range(1, count + 1)}
    suffix = ".mp4" if stopped else ".partial.mp4"
    current = folder / f"{count+1:05d}{suffix}"
    expected = paths | {current}
    if set(folder.iterdir()) != expected or any(p.is_symlink() or not p.is_file() for p in expected):
        raise ValueError("unexpected MP4 inventory around stop")
    return [hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)]


def reconcile_cut(profile, cut, text, segments, submitted, *, edited=False):
    mode = MODES[profile]
    if "cmInitParaError" in text or "[OpenH264]" in text and "Error:" in text:
        raise ValueError("unexpected OpenH264 diagnostic during stop")
    video = [s["video_packets"] for s in segments]
    audio = [s["audio_packets"] for s in segments]
    if (len(video) != cut + 1 or video[:-1] != [mode.fps] * cut or not 0 < video[-1] < mode.fps
            or sum(video) != submitted + mode.linux_lead or any(n <= 0 for n in audio)):
        raise ValueError("expected confirmed whole seconds and one short final file")
    # A file owns packets starting before the cut. Rounding each file
    # independently would silently add one AAC packet at some rotations.
    carry = []
    delta = 0
    for pictures, packets in zip(video, audio):
        delta += packets * 1024 - pictures * mode.step
        if not 0 <= delta < 1024:
            raise ValueError("AAC does not cover the submitted video timeline")
        carry.append(delta)
    result = dict(profile=profile, captured_frames=submitted, frames=sum(video),
                  segments=len(video), interrupted=False, video_frames_by_file=video,
                  audio_packets_by_file=audio, aac_carry_frames=carry)
    if edited:
        if (profile != "720p30" or [s["leading"] for s in segments] != [0] + [3072 - n for n in carry[:-1]]
                or [s["padding"] for s in segments] != carry):
            raise ValueError("AAC edit differs from packet ownership at the cut")
        result["aac_leading_frames"] = 0
    result.update(reconcile(text, result))
    if edited != ("reported_aac_edits" in result):
        raise ValueError("expected an edit report matching the requested layout")
    check_stop(result)
    if result["reported_encoder"] != "openh264enc" or "reported_source_pictures" not in result:
        raise ValueError("missing OpenH264 source picture evidence")
    return result


def weak_bins(review, pcm, lengths):
    """Locate weak channels in each decode on the mix and per-file AAC clocks."""
    from audio_gaps import file_ranges
    from recording_content import LEAD_IN, ORIGINAL_MIC, SHORT, tone_level, tone_window

    bins = []
    for mode, samples in pcm.items():
        for source, hz, counts in zip(("system", "microphone"), (660, ORIGINAL_MIC),
                                      review["weak"][mode], strict=True):
            for channel, count in enumerate(counts):
                if not count:
                    continue
                found = 0
                for index in range(review["windows"]):
                    start = index * SHORT
                    level = tone_level(tone_window(samples, start, channel), hz)
                    if level < 0.02:
                        found += 1
                        bins.append(dict(decode=mode, source=source, side=("left", "right")[channel],
                                         start=start, level=level,
                                         files=file_ranges(lengths, LEAD_IN + start, SHORT)))
                if found != count:
                    raise ValueError("weak tone positions disagree with the decoder")
    return bins


def stop_and_verify(row, folder, proc, log, wait, inspect, *, edited=False, on_stopped=None):
    cut = row["stop_cut"]
    row["stage"] = "rotate"
    wait(lambda: (folder / f"{cut:05d}.mp4").is_file()
         and (folder / f"{cut+1:05d}.partial.mp4").is_file())
    observed = time.monotonic_ns()
    saved = prefix(folder, cut)
    time.sleep(row["delay_ms"] / 1000)
    row["stage"] = "stop"
    sent = time.monotonic_ns()
    proc.stdin.write(b"\n")
    proc.stdin.flush()
    status = proc.wait(timeout=10)
    elapsed = time.monotonic_ns() - sent
    if status:
        raise ValueError(f"recorder failed after stop with exit {status}")
    if on_stopped is not None:
        on_stopped()
    if prefix(folder, cut, stopped=True) != saved:
        raise ValueError("published prefix changed after stop")
    row["stage"] = "decode"
    log.seek(0)
    text = log.read()
    matches = re.findall(r"^Source pictures: (\d+) submitted,", text, re.M)
    if len(matches) != 1:
        raise ValueError("expected one source picture report")
    submitted = int(matches[0])
    counts = []
    pcm = {}

    def decoded(segments, lengths, separate, continuous):
        unique = sum(s["audio_packets"] for s in segments)
        if counts or len(separate) != 2 * sum(lengths) or len(continuous) != 2048 * unique:
            raise ValueError("independent and continuous stereo lengths disagree")
        counts.extend(segments)
        pcm.update(independent=separate, continuous=continuous)

    review = inspect(folder, MODES[row["profile"]].fps, submitted, on_decode=decoded, edited=edited)
    result = reconcile_cut(row["profile"], cut, text, counts, submitted, edited=edited)
    verify_stop(result, elapsed)
    lengths = [n * 1024 for n in result["audio_packets_by_file"]]
    if edited:
        result["edits"] = review["edits"]
        lengths = [part["frames"] for part in result["edits"]]
    result["weak_bins"] = weak_bins(review, pcm, lengths)
    if row["profile"] == "720p30":
        from linux_cut_pattern import timing
        result["capture"] = timing(text, submitted)
    if edited:
        # retry_edits.segment already checked the duplicated payloads,
        # leading samples, packet timestamps and fresh seeks for each file.
        seeks = sum(s["seeks"] for s in counts)
        if not all(s["seeks"] > 0 for s in counts):
            raise ValueError("missing seeks in edited stop")
    else:
        tracks = verify_tracks(folder, 1, profile=row["profile"], check_seeks=True,
                               lead_frames=MODES[row["profile"]].linux_lead,
                               include_audio_counts=True, include_video_counts=True)
        for field in ("video_frames_by_file", "audio_packets_by_file"):
            if tracks[field] != result[field]:
                raise ValueError("packet counts disagree with independently decoded MP4 tracks")
        seeks = tracks["verified_seeks"]
    row.update(result, verified_seeks=seeks,
               prefix_sha256=saved, weak_windows=review["weak"], windows=review["windows"],
               observed_to_request_us=(sent - observed) // 1000, request_to_exit_us=(elapsed + 999) // 1000)
    return pcm


def run(cli, portal, profile, cut, delay, *, pattern=None, omit=None, audio=None, edited=False, players=False,
        load_trial=None, period=None):
    from pipewire_retry_recording import trial
    row = dict(profile=profile, stop_cut=cut, delay_ms=delay)
    if (omit not in (None, "pair", "boundary") or (omit and not pattern)
            or (pattern and profile != "720p30") or (omit and cut != 1)):
        raise ValueError("controlled omissions require a marked 720p30 source and first cut")
    if audio is not None and (audio not in AUDIO_MODES
                              or profile != "720p30" or cut not in (1, 2)):
        raise ValueError("audio observation requires the first or second 720p30 cut")
    if audio in RELINK_MODES and (not edited or cut != 2 or delay < 300):
        raise ValueError("link trials require --aac-edits, --cut 2 and at least 300 ms stop delay")
    if players and (not edited or cut != 1):
        raise ValueError("player comparison requires --aac-edits and --cut 1")
    if edited and audio is None:
        raise ValueError("edited stops require --audio")
    load = None
    if load_trial is not None or period is not None:
        from linux_cut_load import load_config
        load = (load_trial, period)
        load_config(row, audio, *load)
    option = (pattern.resolve(strict=True), omit) if pattern else None
    trial(cli.resolve(strict=True), portal.resolve(strict=True), MODES[profile].fps, row,
          stop_pattern=option, profile=audio is not None, stop_audio=audio, stop_edits=edited,
          stop_players=players, stop_load=load)
    if row["stage"] != "complete":
        raise ValueError("stop trial did not complete")
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--profile", choices=MODES, default="720p30")
    parser.add_argument("--cut", type=int, choices=(1, 2), default=1)
    parser.add_argument("--delay-ms", type=int, default=0)
    parser.add_argument("--pattern", type=Path, help="test-only pipewire_pattern binary for 720p30")
    parser.add_argument("--omit", nargs="?", const="pair", choices=("pair", "boundary"),
                        help="withhold marked source slots 14 and 29 (pair) or 29 through 31 (boundary)")
    parser.add_argument("--audio", choices=AUDIO_MODES,
                        help="trace audio with no pause, 55 ms after 600 or 820 ms, or 95 ms after 820 ms "
                             "(add one second for cut 2), or disconnect test links at cut 2. "
                             "Mixed trials reconnect twice with a 95 ms process stop in between.")
    parser.add_argument("--aac-edits", action="store_true", help="verify the real Linux MP4 edit lists with --audio")
    parser.add_argument("--players", action="store_true", help="check edited audio through mpv and GStreamer")
    parser.add_argument("--load-trial", type=int, choices=range(1, 7),
                        help="compare idle, separate and shared encoding with --audio observe --cut 2")
    parser.add_argument("--period", type=int, choices=(128, 512), help="forced driver frames for --load-trial")
    args = parser.parse_args()
    result = run(args.cli, args.portal, args.profile, args.cut, args.delay_ms, pattern=args.pattern,
                 omit=args.omit, audio=args.audio, edited=args.aac_edits, players=args.players,
                 load_trial=args.load_trial, period=args.period)
    print(json.dumps(result))
    if args.players and not all(player["matched"] for player in result["playback"].values()):
        raise SystemExit("edited playback differs from continuous audio")
