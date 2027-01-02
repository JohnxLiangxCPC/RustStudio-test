"""One minute of 1080p30 recording from isolated PipeWire video and stereo tones."""
import argparse
from array import array
from collections import deque
from contextlib import ExitStack, nullcontext
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess as sp
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import NamedTuple

from linux_encoder import verify_worker
from pipewire_retry_recording import (VIDEO, capture_task, inventory, take_report, worker_intervals)
from recording_xruns import DriverTickBreak
from recording_content import check_boundaries, check_timeline, check_video, probe, tone_level
from worker_trace_pair import NODES, PORTS, REMOTE, ProfileBreak, counters, sample, stop, wait_for

SECONDS = 60
SEGMENT = 10
FPS = 30
RATE = 48000


def validate_tracks(info, frames):
    video, audio = info["streams"]
    if ((video["codec_name"], video["width"], video["height"]) != ("h264", 1920, 1080)
            or (audio["codec_name"], audio["channels"], int(audio["sample_rate"])) != ("aac", 2, RATE)):
        raise ValueError("unexpected recording format")
    first = next(p for p in info["packets"] if p["stream_index"] == 0)
    if "K" not in first["flags"]:
        raise ValueError("missing video keyframe")
    segment = dict(video_packets=frames, audio_packets=int(audio["nb_frames"]))
    check_timeline(info, segment)
    return segment


def verify_files(folder, *, decoded=None, edited=False):
    files = inventory(folder, False)
    # The black VisualOn lead adds one picture after the last whole cut.
    expected = [SEGMENT * FPS] * (SECONDS // SEGMENT) + [1]
    segments = []
    previous = None
    for i, (path, frames) in enumerate(zip(files, expected, strict=True)):
        if edited:
            from retry_edits import trim
            from windows_segments import check_edit, inspect_packets
            part = inspect_packets(path, SEGMENT * FPS, fps=FPS, linux_edits=True)
            if part.profile != "1080p30" or part.frames != frames or not hasattr(part, "leading"):
                raise ValueError("invalid Full HD edited segment")
            unique = check_edit(part, previous, linux_edits=True)
            segment = dict(video_packets=frames, audio_packets=unique, leading=part.leading,
                           padding=part.padding, presented=frames*(RATE//FPS))
            previous = part
        else:
            segment = validate_tracks(probe(path, "-show_streams", "-show_packets"), frames)
        segments.append(segment)
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path]
        luma = sp.check_output(cmd + ["-vf", "scale=16:9:flags=area", "-pix_fmt", "gray",
                                      "-fps_mode", "passthrough", "-f", "rawvideo", "-"], timeout=30)
        check_video(luma, frames, i == 0)
        pcm = array("f")
        pcm.frombytes(sp.check_output(cmd + ["-f", "f32le", "-"], timeout=15))
        if edited:
            pcm = trim(pcm, segment["presented"], segment["padding"])
        elif len(pcm) != 2 * segment["audio_packets"] * 1024:
            raise ValueError("incorrect decoded stereo length")
        if sys.byteorder != "little":
            pcm.byteswap()
        if decoded is not None:
            decoded.extend(pcm)
        if frames > 1:
            # A mid-segment check is independent of AAC history at file starts.
            start = len(pcm)//4
            for channel in (0, 1):
                samples = pcm[2*start+channel:2*(start+4800):2]
                if any(tone_level(samples, hz) < .005 for hz in (440, 660)):
                    raise ValueError("missing decoded test tone")
    check_boundaries(segments)
    return segments


def verify_gap_trace(text, expected):
    for name in ("system", "microphone"):
        headers = re.findall(rf"^{name} gap trace:", text, re.M)
        if len(headers) != int(expected):
            raise ValueError("unexpected recorder gap trace")
    return expected


def recording(text, *, traced=True):
    timing = take_report(text, FPS, SECONDS)
    report, = re.findall(r"^PipeWire 1080p30: (\d+) output frames, (\d+) repeated, "
                         r"(\d+) capture queue drops,", text, re.M)
    frames, repeats, drops = map(int, report)
    count, = re.findall(r"^PipeWire source: 1920x1080 VideoFormat::RGB, (\d+) conversions", text, re.M)
    missing = timing["system"] + timing["microphone"] - timing["both"]
    if (not int(count) or frames != FPS*SECONDS or repeats != timing["repeats"]
            or not 0 <= missing <= SECONDS*RATE):
        raise ValueError("inconsistent Full HD capture counters")
    worker = verify_worker(text, SECONDS, fps=FPS, allow_missing_probe=not traced)
    return dict(conversions=int(count), drops=drops, repeats=repeats, frames=frames,
                missing=missing, system=timing["system"], microphone=timing["microphone"],
                both=timing["both"], peak_wake_ms=timing["peak_ms"], late_slots=timing["over"],
                encoder={k: worker[k] for k in ("mean_ms", "over_budget", "max_queue_ms",
                                                "slowest_index", "slowest_ms", "video_ms",
                                                "audio_ms", "mux_ms")})


def capture_requests(objects):
    """Verify both published requests independently of the driver period."""
    requests = {}
    for obj in objects:
        if obj["type"] != "PipeWire:Interface:Node":
            continue
        props = obj["info"]["props"]
        name = props["node.name"]
        if name in NODES:
            if name in requests or props.get("node.latency") != f"960/{RATE}":
                raise ValueError("unexpected Full HD capture latency")
            requests[name] = props["node.latency"]
    if set(requests) != set(NODES):
        raise ValueError("missing Full HD capture node")
    return requests


def playback_request(objects, original, frames):
    """Match the connected player by both ID and serial, independent of capture."""
    player, = [obj for obj in objects if obj["type"] == "PipeWire:Interface:Node"
               and obj["info"]["props"]["node.name"] == "pw-play"]
    props = player["info"]["props"]
    if ((player["id"], props.get("object.serial")) != original
            or props.get("node.latency") != f"{frames}/{RATE}"):
        raise ValueError("unexpected playback node or latency request")
    return props["node.latency"]


def input_sizes(text):
    """Include all raw packets, even those outside the profiler window."""
    from probe_drivers import INPUTS, packet_sizes
    tracks = {}
    for name in INPUTS:
        count, = re.findall(rf"^{name} input: (\d+) packets, forward gaps ", text, re.M)
        (raw, rejected), = re.findall(rf"^{name} packet sizes: (\d+) raw frames, (\d+) rejected frames,", text, re.M)
        if not 0 < int(count) < 2**64 or not 0 <= int(rejected) <= int(raw) < 2**64:
            raise ValueError("invalid Full HD packet totals")
        tracks[name] = dict(packets=int(count), raw=int(raw), rejected_frames=int(rejected))
    packet_sizes(text, tracks)
    return tracks


def recording_hints(output, diagnostics, sizes, *, recorder_lock=False):
    """The portal uses the recorder default, independent of the player request."""
    from probe_relink import playback_hint
    result = {}
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        track = sizes[name]
        jumps, = re.findall(rf"^{name} input: \d+ packets, forward gaps (\d+),", output, re.M)
        holes, = re.findall(rf"^{name} missing frames: expired \d+, holes (\d+), underrun \d+$", output, re.M)
        if int(jumps) >= track["packets"]:
            raise ValueError("impossible packet gap count")
        result[name] = playback_hint(output, diagnostics, label, 960,
                                     (track["min_frames"], track["max_frames"]),
                                     dict(holes=int(holes), jumps=int(jumps)))
    # Only the recorder option is known to the CLI. An external client
    # rule can request the same lock without setting that option.
    expected = recorder_lock and any(hint["shown"] for hint in result.values())
    prefix = "--lock-quantum asks"
    note = ("--lock-quantum asks PipeWire to keep the current period, which may already be short. "
            "Adjust playback before starting the next recording, then compare packet sizes and gaps.")
    notes = [line for line in diagnostics.splitlines() if line.startswith(prefix)]
    if prefix in output or notes != ([note] if expected else []):
        raise ValueError("unexpected recorder lock advice")
    return result


class QuotaSample(NamedTuple):
    group: Path
    quota_us: int | None
    period_us: int
    start: int
    end: int
    values: dict


def quota_sample(*members):
    """Check membership at each read. Keep host paths and PIDs out of the report."""
    from lite_cpu import current_group, quota_values
    try:
        group = current_group(*members)
        limit, period = (group / "cpu.max").read_text().split()
        quota = None if limit == "max" else int(limit)
        period = int(period)
        if period <= 0 or (quota is not None and quota <= 0):
            return None
        start = time.monotonic_ns()
        values = quota_values((group / "cpu.stat").read_text())
        return QuotaSample(group, quota, period, start, time.monotonic_ns(), values)
    except (OSError, KeyError, ValueError):
        return None


def quota_report(first, last, points):
    """The two cpu.stat reads must enclose both capture worker samples."""
    if first is None or last is None or first[:3] != last[:3]:
        return None
    if not first.start <= first.end <= points[0][0] < points[1][1] <= last.start <= last.end:
        return None
    changes = {key: value - first.values[key] for key, value in last.values.items()}
    if min(changes.values()) < 0:
        return None
    return dict(quota_us=first.quota_us, period_us=first.period_us, inner_ns=last.start-first.end,
                outer_ns=last.end-first.start, **changes)


def capture_schedule(first, last):
    """Bound the schedstat sample interval without any profiler timestamps."""
    for start, end, counters_at_read in (first, last):
        if any(type(x) is not int or not 0 <= x < 2**64 for x in (start, end, *counters_at_read)):
            raise ValueError("invalid capture worker sample")
    (span, cpu, wait, slices), = worker_intervals([first, last])
    if span < (SECONDS-5)*10**9 or not slices:
        raise ValueError("insufficient capture worker coverage")
    return dict(inner_ns=span, outer_ns=last[1]-first[0], cpu_ns=cpu, wait_ns=wait, slices=slices)


def observe(records, graph, first, last, quantum):
    # Profile actual driver periods, independent of the requested node latency.
    periods = {}
    previous = None
    changes = 0
    for row in records:
        if row.get("type") == "clock" and first[1] <= row["nsec"] <= last[0]:
            frames = row.get("duration")
            if (type(frames) is not int or not 0 < frames < 2**32
                    or quantum is not None and frames != quantum
                    or row["id"] != graph["Dummy-Driver"][0]):
                raise ValueError("unexpected audio period or driver")
            periods[frames] = periods.get(frames, 0) + 1
            if previous is not None and previous != frames:
                changes += 1
            previous = frames
        elif row.get("type") == "follower" and row["name"] in NODES:
            if row["id"] != graph[row["name"]][0]:
                raise ValueError("changed capture follower")
    ticks = counters(records, first[1], last[0])
    schedule = capture_schedule(first, last)
    if ticks["span_ns"] < (SECONDS-5)*10**9:
        raise ValueError("insufficient profiler coverage")
    if sum(periods.values()) != ticks["cycles"]:
        raise ValueError("driver period coverage disagrees with worker interval")
    return dict(periods=[dict(frames=n, cycles=count) for n, count in sorted(periods.items())],
                period_changes=changes, cycles=ticks["cycles"], xruns=[ticks["system"], ticks["microphone"]],
                span_us=schedule["inner_ns"]//1000, graph_us=ticks["span_ns"]//1000,
                cpu_us=schedule["cpu_ns"]//1000, wait_us=schedule["wait_ns"]//1000, slices=schedule["slices"])


def first_input(graph):
    """Creation order comes from the server serial, never the reusable node ID."""
    system, mic = (graph[name][1] for name in NODES)
    if (not all(type(n) is int and 0 < n < 2**64 for n in (system, mic))
            or system == mic):
        raise ValueError("ambiguous input serials")
    return "system" if system < mic else "microphone"


def checkpoints(reference_pause, advance_ms):
    """Move only the 55 ms test pause. The two schedstat samples stay fixed."""
    if type(advance_ms) is not int or not 0 <= advance_ms <= 55:
        raise ValueError("pause advance must be between 0 and 55 ms")
    if advance_ms and not reference_pause:
        raise ValueError("pause advance requires --reference-pause")
    return (1, 30-advance_ms/1000, SECONDS-2) if reference_pause else (1, SECONDS-2)


def trial(cli, portal, pattern, quantum, report, *, extra_encoder=False, trace_cycles=False,
          reference_pause=False, player_frames=None, encoder_fps=30, trace_encoder=False, encoder_nice=None,
          trace_wakeups=False, decode_audio_gaps=False, pause_advance_ms=0, aac_edits=False, gst_aac=False,
          temporary_player=None, lock_period=False, recorder_lock=False, player_first=False,
          recorder_nice=None, no_gap_trace=False, expect_first=None, server_pause_ms=None, paired_workers=False,
          paired_delay_us=None, encoder_batch=False, capture_slice=None, no_profiler=False,
          trace_driver_timers=False, player_pause_ms=None, packet_clocks_only=False, numbered_returns=False,
          rejoin_check=None, compact_gap_tail=False, compact_xruns=False):
    from cut_pressure import Load
    from native_priority import recorder_error
    compact_slice = (compact_xruns and numbered_returns and player_frames == 128
                     and expect_first == "system" and encoder_fps == 30 and player_pause_ms is None)
    if compact_xruns:
        if no_profiler or compact_gap_tail:
            raise ValueError("choose one compact recording mode")
        compact_gap_tail = True
    if compact_gap_tail:
        if packet_clocks_only or player_frames not in (128, 256, 512):
            raise ValueError("compact gaps need one explicit player and a separate recorder-only trial")
        if capture_slice is not None and not compact_slice:
            raise ValueError("compact slices need uninterrupted numbered 128-frame xrun capture")
        packet_clocks_only = True
    if packet_clocks_only:
        if no_gap_trace or capture_slice not in (None, "inherited", "native"):
            raise ValueError("packet clocks require gap tracing and a stable slice from startup")
        no_profiler = not compact_xruns
    # The player is already active when the recorder starts. Locking keeps
    # that negotiated period, without a second player or an AAC layout change.
    profile_lock = (recorder_lock and quantum is None and trace_cycles and decode_audio_gaps
                    and temporary_player is None and server_pause_ms is None and player_pause_ms is None
                    and not (aac_edits or reference_pause or trace_wakeups or paired_workers or trace_encoder
                             or trace_driver_timers or gst_aac or numbered_returns or no_gap_trace))
    steady_player = ((packet_clocks_only or profile_lock) and player_frames in (128, 256, 512)
                     and (capture_slice is None or compact_slice and not recorder_lock)
                     and not (player_first or lock_period))
    if (no_gap_trace or packet_clocks_only) and (
            trace_cycles or trace_wakeups or trace_encoder or reference_pause or decode_audio_gaps
            or aac_edits or temporary_player is not None or (recorder_lock and not steady_player)
            or recorder_nice is not None):
        mode = "ordinary recording" if no_gap_trace else "packet clock recording"
        raise ValueError(f"{mode} cannot use tracing scenarios")
    if trace_driver_timers and (not trace_cycles or temporary_player is not None
                                or not (quantum == 128 or quantum is None and player_frames == 128)):
        raise ValueError("driver timers require cycle tracing and a continuous 128-frame period")
    schedule = checkpoints(reference_pause, pause_advance_ms)
    if recorder_nice is not None and (type(recorder_nice) is not int or recorder_nice not in (0, 5)
                                     or not trace_cycles or temporary_player is not None
                                     or lock_period or recorder_lock or reference_pause):
        raise ValueError("need a continuous traced recorder priority trial")
    if temporary_player is not None:
        from full_hd_player import SCHEDULE, join, leave
        if (temporary_player not in (128, 256, 512) or quantum is not None
                or (player_frames is not None and (player_frames not in (256, 512)
                                                   or player_frames <= temporary_player))
                or reference_pause or not (trace_cycles and decode_audio_gaps and aac_edits)):
            raise ValueError("need negotiated recording with traced edited audio and a single temporary player")
        schedule = SCHEDULE
    if recorder_lock and lock_period:
        raise ValueError("choose the recorder or the private client rule")
    if not steady_player and (lock_period or recorder_lock or player_first) and temporary_player not in (128, 256):
        raise ValueError("period lock or early playback needs a temporary short-period player")
    if paired_delay_us is not None and not paired_workers:
        raise ValueError("sampling delay requires paired workers")
    if paired_workers and not trace_cycles:
        raise ValueError("paired workers require cycle tracing")
    if (no_profiler or compact_xruns) and (not (no_gap_trace or packet_clocks_only) or quantum is not None
                                         or server_pause_ms is not None or paired_workers or gst_aac):
        raise ValueError("ordinary and compact recordings require negotiated periods and stable playback")
    # Keep the same encoder, requested period and AAC layout as the
    # recorder-only trial. Add pw-profiler without continuous worker reads.
    cycle_control = (trace_cycles and not paired_workers and not no_profiler
                     and capture_slice in ("inherited", "native", "short", "100us") and player_frames == 128
                     and quantum is None and expect_first == "system" and encoder_fps == 30
                     and not (trace_wakeups or trace_encoder or trace_driver_timers
                              or decode_audio_gaps or aac_edits or gst_aac))
    labelled_switch = numbered_returns and player_frames == 256 and temporary_player == 128
    if rejoin_check is not None:
        from fixture_rejoin import observe as observe_rejoin
    if rejoin_check is not None and (rejoin_check not in ("connect", "absent") or server_pause_ms is not None
                                     or not (labelled_switch and paired_workers and player_first and recorder_lock)):
        raise ValueError("rejoin comparison needs paired locked 128-frame labelled recording without a pause")
    period_control = (numbered_returns and paired_workers and decode_audio_gaps and aac_edits
                      and temporary_player is None and quantum is None and player_frames in (128, 256)
                      and server_pause_ms is None and player_pause_ms is None and capture_slice is None
                      and not (reference_pause or trace_encoder or gst_aac))
    compact_labels = compact_xruns and numbered_returns and player_frames == 128
    if numbered_returns and not (cycle_control or labelled_switch or period_control or compact_labels):
        raise ValueError("numbered returns require a supported control or a 256/128 player switch")
    if capture_slice is not None and (capture_slice not in ("inherited", "short", "native", "100us")
                                      or (capture_slice == "100us" and not cycle_control)
                                      or (capture_slice == "native" and paired_workers
                                          and not (aac_edits and decode_audio_gaps))
                                      or not (paired_workers or no_profiler or cycle_control or compact_slice)
                                      or not extra_encoder or encoder_nice != 0 or encoder_batch
                                      or server_pause_ms is not None or reference_pause
                                      or recorder_nice is not None or temporary_player is not None):
        raise ValueError("slice comparison needs a normal nice 0 encoder and paired, cycle-only, compact or unprofiled capture")
    if player_pause_ms is not None:
        if (type(player_pause_ms) is not int or not 1 <= player_pause_ms <= 100
                or player_frames != 128 or server_pause_ms is not None
                or reference_pause or trace_encoder or no_profiler
                or not numbered_returns and (not trace_driver_timers or capture_slice is not None)):
            raise ValueError("need a single traced 1 to 100 ms private player pause with 128-frame playback")
        schedule = (1, 25, SECONDS-2)
    audio_stop = None
    pause_load = None
    if server_pause_ms is not None:
        controlled = (labelled_switch and paired_workers and player_first and recorder_lock
                      and (not extra_encoder or encoder_nice == 0 and not encoder_batch and encoder_fps in (25, 30)))
        if (type(server_pause_ms) is not int or not 1 <= server_pause_ms <= 100 or not trace_cycles
                or temporary_player is not None and not controlled or reference_pause or trace_encoder):
            raise ValueError("need a traced 1 to 100 ms test audio server pause with stable playback")
        # The temporary client has left by second 16 and will not rejoin until 45.
        schedule = tuple(sorted((*schedule, 25)))
    if trace_encoder and (not extra_encoder or not trace_cycles or reference_pause):
        raise ValueError("encoder timing requires a continuous encoder and cycle trace")
    phase_points = []
    release = None
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        video_dir = root / "video"
        video_dir.mkdir(mode=0o700)

        def start(cmd, env, **options):
            proc = sp.Popen(cmd, cwd=root, env=env, **options)
            stack.callback(stop, proc)
            return proc

        def run(env, *args):
            return sp.check_output(args, cwd=root, env=env, text=True, timeout=5)

        def nodes(env):
            return {obj["info"]["props"]["node.name"]: (obj["id"], obj["info"]["props"]["object.serial"])
                    for obj in json.loads(run(env, "pw-dump")) if obj["type"] == "PipeWire:Interface:Node"}

        def server(directory, config, remote):
            env = dict(os.environ, XDG_RUNTIME_DIR=str(directory), XDG_CONFIG_HOME=str(directory),
                       PIPEWIRE_REMOTE=remote, PIPEWIRE_RUNTIME_DIR=str(directory), LC_ALL="C")
            daemon_env, sink = env, sp.DEVNULL
            if (trace_wakeups or trace_driver_timers) and remote == REMOTE:
                if trace_driver_timers:
                    import driver_deadlines
                    daemon_env = driver_deadlines.logging_env(env, trace_nodes=trace_wakeups)
                else:
                    from node_wakeups import logging_env
                    daemon_env = logging_env(env, 4)
                sink = stack.enter_context((root / "audio.log").open("wb"))
            daemon = start(["pipewire", "-c", config], daemon_env, stdout=sp.DEVNULL, stderr=sink)
            wait_for(daemon, (directory / remote).is_socket)
            return env, daemon

        def link(left, right):
            for side in ("FL", "FR"):
                run(audio, "pw-link", left+"_"+side, right+"_"+side)

        report["stage"] = "servers"
        config = root / "audio.conf"
        marker = "{ name = libpipewire-module-metadata }"
        template = Path(__file__).with_name("pipewire-audio.conf").read_text()
        if template.count(marker) != 1:
            raise ValueError("unexpected audio configuration")
        if no_profiler and "libpipewire-module-profiler" in template:
            raise ValueError("unexpected profiler in base audio config")
        config.write_text(template if no_profiler else template.replace(
            marker, marker+"\n    { name = libpipewire-module-profiler }"))
        audio_config = config
        audio, audio_daemon = server(root, audio_config, REMOTE)
        if quantum is not None:
            run(audio, "pw-metadata", "-r", REMOTE, "-n", "settings", "0", "clock.force-quantum", str(quantum))
        config = root / "video.conf"
        config.write_text("\n".join(s for s in VIDEO.read_text().splitlines() if "videotestsrc" not in s)+"\n")
        if "studio-mock" in config.read_text():
            raise ValueError("conflicting video fixture")
        video, video_daemon = server(video_dir, config, "pipewire-0")
        with socket.socket(socket.AF_UNIX) as fd:
            fd.connect(str(video_dir / "pipewire-0"))
            source = start([pattern, "1080p30"], video, stdin=fd, stdout=sp.PIPE, text=True)
        node = wait_for(source, lambda: nodes(video).get("studio-mock"))[0]
        report["stage"] = "playback"
        tone = root / "tone.wav"
        if numbered_returns:
            from numbered_returns import numbered_wave
            numbered_wave(tone)
        else:
            run(audio, "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                "sine=frequency=660:sample_rate=48000:duration=100", "-ac", "2", tone)
        if temporary_player is not None:
            silence = root / "silence.wav"
            run(audio, "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                "anullsrc=r=48000:cl=stereo:d=50", silence)
        client = audio.copy()
        client.pop("PIPEWIRE_LATENCY", None)
        client.pop("PIPEWIRE_QUANTUM", None)
        playback = ["pw-play", "--target", "0"]
        if player_frames is not None:
            playback.extend(["--latency", str(player_frames)])
        player = start([*playback, tone], client)
        original = wait_for(player, lambda: nodes(audio).get("pw-play"))
        player_id = original[0]
        run(audio, "pw-cli", "set-param", str(player_id), "PortConfig", PORTS.replace("Input", "Output"))
        link("pw-play:output", "test-output:playback")
        # The extra encoder consumes only its private test pattern. The
        # baseline must exercise exactly the same affinity checks.
        load = Load(stack, 0, extra_encoder, quantum, unpinned=True, encoder_fps=encoder_fps,
                    encoder_nice=encoder_nice, encoder_batch=encoder_batch)
        if not no_profiler:
            raw = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
            profiler = start(["pw-profiler", "-J", "-r", REMOTE], audio, stdout=raw, stderr=sp.DEVNULL)
        initial = None
        if player_first:
            extra = join(start, run, nodes, link, client, audio, silence, temporary_player)
        if player_first or profile_lock:
            time.sleep(0.5)
            begin = time.monotonic_ns()
            time.sleep(0.5)
            initial = (begin, time.monotonic_ns())
        folder = root / "segments"
        log = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
        errors = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
        report["stage"] = "links"
        if trace_wakeups:
            from node_wakeups import logging_env
            client = logging_env(client, 3)
        from full_hd_lock import locked_client, verify_locks
        capture = locked_client(root, client) if lock_period else client
        if compact_gap_tail:
            capture = dict(capture, RUSTSTUDIO_PRIVATE_TONES="1", RUSTSTUDIO_PRIVATE_GAP_TAIL="1")
        if numbered_returns:
            capture = dict(capture, RUSTSTUDIO_PRIVATE_NUMBERED_RETURNS="blocks" if labelled_switch or period_control else "1")
        scenario = "trace-edits" if aac_edits else "trace-segments"
        if no_gap_trace:
            scenario = "short-audio-slice" if capture_slice == "native" else "segments"
        elif capture_slice == "native":
            scenario = "trace-short-audio-edits" if aac_edits else "trace-short-audio"
        elif recorder_lock:
            scenario = "trace-lock-edits" if aac_edits else "trace-lock"
        priority_args = []
        if recorder_nice is not None:
            scenario = "trace-nice-edits" if aac_edits else "trace-nice"
            priority_args.append(str(recorder_nice))
        proc = start(["dbus-run-session", "--", portal, cli, str(node), str(SECONDS),
                      scenario, folder, *priority_args, str(SEGMENT), "1080p30"], capture, stdout=log, stderr=errors)
        try:
            def ready():
                available = nodes(audio)
                return available if set(NODES) <= available.keys() else None

            graph = wait_for(proc, ready)
            if expect_first is not None:
                report["first_input"] = first_input(graph)
                if report["first_input"] != expect_first:
                    raise ValueError("unexpected input creation order")
            for name in NODES:
                run(audio, "pw-cli", "set-param", str(graph[name][0]), "PortConfig", PORTS)
            link("test-output:monitor", "ruststudio-system:input")
            link("tone-mic:capture", "ruststudio-mic:input")

            def ports(flag, name):
                return [s.strip() for s in run(video, "pw-link", flag).splitlines()
                        if s.strip().startswith(name+":")]

            target, = wait_for(proc, lambda: ports("-i", "ruststudio-probe"))
            origin, = ports("-o", "studio-mock")
            run(video, "pw-link", origin, target)
            report["stage"] = "recording"
            objects = json.loads(run(audio, "pw-dump"))
            task = capture_task(objects, graph)
            report["requests"] = capture_requests(objects)
            if temporary_player is not None or period_control or steady_player:
                report["locks"] = verify_locks(objects, lock_period or recorder_lock)
            if player_frames is not None:
                report["player_request"] = playback_request(objects, original, player_frames)
            # The child handle belongs to dbus-run-session. Use the recorder
            # PID from the server's client credentials for placement checks.
            recorder = SimpleNamespace(pid=int(task.parents[2].name), poll=proc.poll)
            members = [recorder.pid, audio_daemon.pid, video_daemon.pid, source.pid, player.pid]
            if load.encoder is not None:
                members.append(load.encoder.pid)
            report["allowed"] = len(load.allowed)
            observation = nullcontext()
            if paired_workers:
                from lite_paired_schedule import observe as observe_pair
                observation = observe_pair(audio_daemon, task, None,
                                           delay_us=1000 if paired_delay_us is None else paired_delay_us)
            with task.open("rb", buffering=0) as handle, observation as paired:
                points = []
                epoch = time.monotonic()
                pause = None
                activity_rows = [] if trace_encoder else None
                for index, second in enumerate(schedule):
                    if activity_rows is not None and points:
                        from encoder_activity import observe as observe_encoder
                        # Keep both sides of every join, leave and phase checkpoint.
                        activity_rows.extend(observe_encoder(load.encoder, epoch+second))
                    try:
                        proc.wait(timeout=max(0, epoch+second-time.monotonic()))
                    except sp.TimeoutExpired:
                        if server_pause_ms is not None and second == 25:
                            from audio_server_hold import hold
                            if labelled_switch and extra_encoder:
                                from audio_server_hold import loaded_hold
                                audio_stop, pause_load = loaded_hold(audio_daemon, audio_config, server_pause_ms,
                                                                    load.encoder)
                            else:
                                audio_stop = hold(audio_daemon, audio_config, server_pause_ms)
                            continue
                        if temporary_player is not None:
                            if second == (45 if player_first else 15):
                                if rejoin_check:
                                    extra, stamps = observe_rejoin(rejoin_check, epoch, graph, player, start,
                                                                   run, nodes, client, audio, silence)
                                else:
                                    extra = join(start, run, nodes, link, client, audio, silence, temporary_player)
                                continue
                            if second == (15 if player_first else 45):
                                leave(extra, proc, nodes, audio)
                                continue
                            if second not in (1, SECONDS-2):
                                phase_points.append(sample(handle))
                                continue
                        if player_pause_ms is not None and index == 1:
                            from audio_server_hold import hold_player
                            audio_stop = hold_player(player, tone, player_pause_ms)
                            continue
                        if reference_pause and index == 1:
                            from pipewire_retry_recording import pause_recorder
                            begin = time.monotonic_ns()
                            evidence = pause_recorder(task, proc, portal, cli, 55)
                            pause = (begin, time.monotonic_ns(), evidence)
                            evidence["advance_ms"] = pause_advance_ms
                            continue
                        if not points:
                            load.begin(recorder, task.parent)
                            if capture_slice is not None:
                                from capture_slice import begin as start_slice, finish as end_slice
                                slice_token = start_slice(recorder, task.parent, capture_slice)
                            if capture_slice is not None or trace_driver_timers:
                                from capture_cost import measure, snapshot
                                cost_start = snapshot(recorder, audio_daemon)
                            quota_start = quota_sample(*members)
                        points.append(sample(handle))
                        if temporary_player is not None:
                            phase_points.append(points[-1])
                        if len(points) == 2:
                            report["cgroup"] = quota_report(quota_start, quota_sample(*members), points)
                            if capture_slice is not None or trace_driver_timers:
                                report["process_cost"] = measure(cost_start, snapshot(recorder, audio_daemon))
                            load.end(recorder, task.parent)
                            if capture_slice is not None:
                                report["capture_slice"] = end_slice(recorder, task.parent, slice_token)
                            report["external"] = load.summary
                            if encoder_nice is not None:
                                report["priority"] = load.priority
                    else:
                        raise RuntimeError("early recorder exit")
            if proc.wait(timeout=18) or player.poll() is not None:
                raise RuntimeError("recording or playback failed")
        finally:
            if proc.poll() not in (None, 0):
                log.seek(0)
                errors.seek(0)
                report["failure"] = recorder_error(proc.returncode, log.read()+"\n"+errors.read())
        if load.encoder is not None:
            if load.encoder.poll() is not None:
                raise RuntimeError("external encoder stopped before the recorder")
            stop(load.encoder)
        if steady_player or lock_period or recorder_lock or player_first:
            report["stage"] = "release"
            if set(nodes(audio)).intersection(NODES):
                raise ValueError("capture stream survived recorder exit")
        if steady_player:
            remaining = json.loads(run(audio, "pw-dump"))
            report["released_locks"] = verify_locks(remaining, False)
            playback_request(remaining, original, player_frames)
            if profile_lock:
                begin = time.monotonic_ns()
                time.sleep(0.5)
                release = (begin, time.monotonic_ns())
        elif lock_period or recorder_lock or player_first:
            if player_first and extra is not None:
                leave(extra, player, nodes, audio)
            release_frames = (player_frames or 512) if player_first else temporary_player
            extra = join(start, run, nodes, link, client, audio, silence, release_frames)
            verify_locks(json.loads(run(audio, "pw-dump")), False)
            time.sleep(0.5)
            begin = time.monotonic_ns()
            time.sleep(0.5)
            release = (begin, time.monotonic_ns())
            leave(extra, player, nodes, audio)
        report["stage"] = "counters"
        log.seek(0)
        errors.seek(0)
        output, diagnostics = log.read(), errors.read()
        text = output+"\n"+diagnostics
        report["gap_trace"] = verify_gap_trace(text, not no_gap_trace)
        report["capture"] = recording(text, traced=report["gap_trace"])
        from worker_clock import capture_attempt
        lifetime = capture_attempt(text, window=capture_schedule(*points))
        if lifetime is not None:
            report["capture_lifetime"] = lifetime
        if recorder_nice is not None:
            from linux_encoder import verify_nice
            from video_modes import MODES
            report["recorder_priority"] = verify_nice(text, recorder_nice, MODES["1080p30"],
                                                       report["capture"]["frames"])
        if server_pause_ms is not None or player_pause_ms is not None:
            from audio_server_hold import describe
            key = "audio_server_pause" if server_pause_ms is not None else "audio_player_pause"
            report[key] = dict(requested_ms=server_pause_ms or player_pause_ms,
                               **describe(audio_stop, points[0][1], points[1][0], text))
            if pause_load is not None:
                report[key]["encoder_cpu"] = pause_load
            if labelled_switch:
                from audio_server_hold import worker_windows
                report[key]["workers"] = worker_windows(audio_stop, paired["timeline"])
                from lite_mixer_onsets import mix_origin
                from pipewire_cycles import ticks
                origin = mix_origin(text, ("system", "microphone"), private=False)
                if origin is not None:
                    report[key]["mix_interval"] = [ticks(t)-origin for t in audio_stop[1:3]]
        report["input_sizes"] = input_sizes(text)
        if rejoin_check:
            from fixture_rejoin import anchor, timing
            report["rejoin"] = timing(rejoin_check, stamps, anchor(text, report["input_sizes"]))
        if labelled_switch:
            report["labelled_switch"] = True
        elif period_control:
            report["numbered_period"] = player_frames
        elif numbered_returns and not compact_labels:
            from numbered_returns import parse
            report["numbered_returns"] = parse(text, report["input_sizes"]["system"])
            if player_pause_ms is not None:
                from numbered_player import offsets
                report["audio_player_pause"]["zero_ticks"] = offsets(text, audio_stop[1])
        report["playback_hints"] = recording_hints(output, diagnostics, report["input_sizes"],
                                                   recorder_lock=recorder_lock)
        output, _ = source.communicate(timeout=4)
        match = re.fullmatch(r"slots=(\d+) frames=(\d+) busy=(\d+)\s*", output)
        if source.returncode or not match:
            raise ValueError("missing producer counters")
        slots, frames, busy = map(int, match.groups())
        if not frames or frames + busy > slots:
            raise ValueError("invalid producer counters")
        report["production"] = dict(slots=slots, frames=frames, busy=busy, skipped=slots-frames-busy)
        if cycle_control:
            report["slice_cycles_only"] = True
            report["capture_schedule"] = capture_schedule(*points)
        if no_profiler:
            finish_ordinary(report, folder, points, packet_text=text if packet_clocks_only else None,
                            compact=compact_gap_tail)
            return
        profiler.send_signal(signal.SIGINT)
        if profiler.wait(timeout=5):
            raise RuntimeError("profiler failed")
        raw.seek(0)
        if compact_xruns:
            finish_ordinary(report, folder, points, packet_text=text, compact=True, profile=(raw, graph),
                            numbered=compact_labels)
            return
        logs = (root / "audio.log", diagnostics) if trace_wakeups else None
        try:
            finish(report, folder, raw, graph, points, quantum, text, trace_cycles or reference_pause, pause,
                   logs=logs, decode_audio_gaps=decode_audio_gaps, aac_edits=aac_edits, gst_aac=gst_aac,
                   temporary_player=temporary_player, phase_points=phase_points, release=release,
                   player_frames=player_frames, rejoin_target=stamps["target"] if rejoin_check else None,
                   initial=initial, paired=paired, encoder_rows=activity_rows,
                   driver_log=root / "audio.log" if trace_driver_timers else None)
        except (ProfileBreak, DriverTickBreak):
            if paired is not None and "packets" in report:
                from full_hd_schedule import attach
                try:
                    attach(report, paired["timeline"], points, text)
                    report["paired_workers"]["sampler"] = paired["sampler"]
                except (ValueError, KeyError):
                    report["paired_error"] = "inconsistent worker timing"
            if activity_rows is not None and "packets" in report:
                from encoder_activity import activity
                try:
                    report["encoder_activity"] = activity(activity_rows, encoder_fps, text, report["packets"])
                except ValueError:
                    report["activity_error"] = "invalid encoder activity trace"
            raise
        if paired is not None:
            from full_hd_schedule import attach
            report["stage"] = "paired workers"
            attach(report, paired["timeline"], points, text)
            report["paired_workers"]["sampler"] = paired["sampler"]
            report["stage"] = "complete"
        if activity_rows is not None:
            from encoder_activity import activity
            report["stage"] = "encoder activity"
            report["encoder_activity"] = activity(activity_rows, encoder_fps, text, report["cycles"])
            report["stage"] = "complete"


def check_packet_recording(report, text):
    from clock_rejections import packet_rejections
    from full_hd_cycles import packet_only
    from full_hd_dispatch import verify_packet_clocks, verify_recorder
    from recording_xruns import gap_history

    omitted = {name: gap_history(text, name, allow_prefix=True)[1] for name in ("system", "microphone")}
    if any(omitted.values()):
        report["omitted_gaps"] = omitted
        raise ValueError("incomplete recorder gap trace")
    packets = packet_only(text, SECONDS * RATE)
    verify_recorder(text, packets)
    report["packet_clocks"] = verify_packet_clocks(text, packets)
    from fixture_iterations import recorded_spans
    report["worker_iterations"] = recorded_spans(text, packets, verify_cli=True)
    if sum(report["worker_iterations"]["frames"].values()) != report["packet_clocks"]["matched"]:
        raise ValueError("worker iteration coverage disagrees with packet clocks")
    report["double_clocks"] = verify_packet_clocks(text, packets, double=True)
    report["packets"] = packets
    report["rejections"] = packet_rejections(text, report["input_sizes"], packets)
    check_rejected_mix(report, text, packets)


def finish_ordinary(report, folder, points, *, packet_text=None, compact=False, profile=None, numbered=False):
    """Keep independent file and scheduler checks even when a trace is truncated."""
    report["profiler"] = profile is not None
    try:
        if compact:
            from compact_gaps import summarize
            report["stage"] = "compact gaps"
            summary, tracks, ranges = summarize(packet_text, report["input_sizes"], report["capture"], SECONDS*RATE)
            report["compact_gaps"] = summary
            try:
                if numbered:
                    from compact_source import attach
                    report["stage"] = "compact source"
                    report["compact_source"] = attach(packet_text, report["input_sizes"]["system"], tracks["system"])
            finally:
                # A full source table can truncate independently of either
                # follower. Keep the measured counters but fail the take.
                if profile is not None:
                    from compact_xruns import analyze
                    stage = report["stage"]
                    report["stage"] = "compact profiler"
                    xruns, shared, skipped = analyze(
                        *profile, points, packet_text, report["input_sizes"], summary, tracks, ranges, SECONDS*RATE)
                    report.update(compact_xruns=xruns, compact_shared=shared, compact_skips=skipped)
                    report["stage"] = stage
        elif packet_text is not None:
            report["stage"] = "packet clocks"
            check_packet_recording(report, packet_text)
    finally:
        # A decoder or counter failure takes precedence. Successful checks
        # must never promote a rejected packet trace to a completed take.
        stage = report.get("stage")
        report["stage"] = "decoding"
        decoded = array("f") if compact and numbered and "compact_source" in report else None
        report["files"] = verify_files(folder, decoded=decoded) if decoded is not None else verify_files(folder)
        report["stage"] = "capture counters"
        report["capture_schedule"] = capture_schedule(*points)
        report["stage"] = stage
    if decoded is not None:
        from compact_audio import compare
        report["stage"] = "compact audio"
        report["compact_audio"] = compare(packet_text, tracks, report["files"], SECONDS*RATE, decoded,
                                          zero_windows=report["compact_xruns"]["system"]["zero_windows"])
    report["stage"] = "compact coverage" if compact else "complete"


def clock_context(records, lower, upper, error):
    """Describe the first broken edge in profiler order. Never sort by time."""
    rows = deque(maxlen=4)
    failed = None
    count = current = None
    for item in records:
        kind = item.get("type")
        if kind == "info":
            count, current = item.get("count"), None
        elif kind == "clock":
            current = None
            if lower <= item["nsec"] <= upper:
                if failed is not None and rows[-1] is not failed:
                    break
                driver = item["id"]
                current = dict(sequence=count, clock_ns=item["nsec"], position=item.get("position"),
                               cycle=item.get("cycle"))
                if (failed is None and rows and rows[-1]["clock_ns"] == error.before
                        and current["clock_ns"] == error.after and count - rows[-1]["sequence"] == error.step):
                    failed = current
                rows.append(current)
            count = None
        elif kind == "driver" and current is not None:
            # Only a single completed driver observation can supply a signal.
            signal = item.get("signal")
            if ("driver_signal_ns" in current or item.get("id") != driver or item.get("status") != "finished"
                    or type(signal) is not int or signal <= 0):
                signal = None
            current["driver_signal_ns"] = signal

    def step(i):
        if not 0 < i < len(rows):
            return None
        a, b = rows[i-1], rows[i]
        result = {}
        for field in ("sequence", "clock_ns", "position", "cycle", "driver_signal_ns"):
            pair = (a.get(field), b.get(field))
            valid = all(type(n) is int and 0 <= n < 2**64 for n in pair)
            result[field] = pair[1] - pair[0] if valid else None
        return result

    if failed is not None:
        index = next(i for i, row in enumerate(rows) if row is failed)
        return dict(previous=step(index-1), failed=step(index), following=step(index+1))


def retain_packets(report, text):
    """Preserve validated recorder data independently of a rejected profiler clock."""
    from full_hd_cycles import packet_only
    from full_hd_dispatch import verify_recorder
    from recording_xruns import gap_history

    try:
        packets = packet_only(text, SECONDS * RATE)
        verify_recorder(text, packets)
        pairs = {name: [(int(a), int(b)) for a, b in gap_history(text, name)[0]]
                 for name in ("system", "microphone")}
    except (ValueError, KeyError):
        report["packet_error"] = "invalid or incomplete recorder trace"
        return None
    report["packets"] = packets
    return pairs


def check_rejected_mix(report, text, tracks):
    """Publish the union and repeat pairs together, without any profiler assumptions."""
    from fixture_admission import packet_coverage, verify_mix, verify_packet_repeats
    traces = report["rejections"]
    union = verify_mix(text, traces, tracks, coverage=packet_coverage)
    repeats = verify_packet_repeats(text, traces, tracks)
    report.update(rejected_mix=union, repeat_mix=repeats)


def retain_rejections(report, text, records=None, points=None):
    if "input_sizes" in report and "packets" in report:
        from clock_rejections import correlate, packet_rejections
        try:
            if records is None:
                report["rejections"] = packet_rejections(text, report["input_sizes"], report["packets"])
            else:
                report["rejections"] = correlate(text, report["input_sizes"], report["packets"],
                                                 records, points[0][1], points[1][0])
        except (ValueError, KeyError):
            report["rejection_error"] = "inconsistent rejection evidence"


def retain_labelled_packets(report, tracks, text):
    """Keep verified packet and mixer evidence independent of MP4 decoding."""
    from numbered_blocks import compare as compare_blocks, match_mix
    report["source_blocks"] = compare_blocks(text, report["input_sizes"]["system"],
                                             tracks["system"], report["rejections"]["system"])
    blocks = report["source_blocks"]
    blocks["mix"] = match_mix(text, blocks, tracks["system"], SECONDS * RATE)
    from fixture_iterations import recorded_spans
    report["worker_iterations"] = recorded_spans(text, tracks, verify_cli=True)
    from full_hd_dispatch import verify_recovery, verify_shared_callbacks, verify_spacing
    report["shared_callbacks"] = verify_shared_callbacks(text, tracks)
    report["shared_spacing"] = verify_spacing(text, tracks)
    report["shared_recovery"] = verify_recovery(text, tracks, SECONDS * RATE)
    from fixture_admission import verify_mix
    report["rejected_mix"] = verify_mix(text, report["rejections"], tracks)
    from fixture_steps import explain
    report["fixture_steps"] = {
        name: explain(text, name, report["input_sizes"][name], tracks[name], report["rejections"][name])
        for name in ("system", "microphone")
    }
    from fixture_delivery import attach as attach_delivery
    from fixture_native import attach as attach_native
    from probe_handoffs import verify_summary
    from probe_adjustments import verify_growth
    from probe_packets import transitions
    for name, steps in report["fixture_steps"].items():
        attach_delivery(steps, tracks[name])
        attach_native(text, name, steps, tracks[name])
        deliveries = [e["delivery"] for e in steps["edges"] if "gap" in e]
        steps["returning_packets"] = verify_summary(text, name, deliveries)
        steps["packet_growth"] = verify_growth(text, name, steps["edges"],
                                               transitions(text, name)["events"])
    period = report.get("numbered_period", 128)
    if "rejoin" in report or "numbered_period" in report:
        from fixture_admission import verify_repeat_mix
        report["repeat_mix"] = verify_repeat_mix(text, report, tracks, period=period)
    from fixture_silence import capture as stereo_returns
    report["stereo_returns"] = stereo_returns(text, report, tracks)
    if "rejoin" in report or "audio_server_pause" in report or "numbered_period" in report:
        from fixture_read_labels import capture as read_labels
        report["pre_gain_labels"] = read_labels(text, report, period=period)


def finish(report, folder, raw, graph, points, quantum, text, trace_cycles, pause, *, logs=None,
           decode_audio_gaps=False, aac_edits=False, gst_aac=False, temporary_player=None, phase_points=None,
           release=None, initial=None, paired=None, driver_log=None, player_frames=None, encoder_rows=None,
           rejoin_target=None):
    """Check the files even when the profiler cannot prove cycle continuity."""
    report["stage"] = "profile"
    try:
        signals = None
        if logs is not None:
            from node_wakeups import collect
            report["node_logs"], signals = collect(logs[0].read_text(), logs[1], graph, with_states=True)
        records = json.load(raw)
        if "numbered_period" in report:
            from fixture_link_cycles import steady
            report["period_workers"] = steady(records, graph, text, report["input_sizes"], paired["timeline"],
                                               points[0][1], points[1][0], report["numbered_period"])
        if rejoin_target is not None:
            from fixture_link_cycles import capture as link_cycles
            args = records, graph, text, rejoin_target, paired["timeline"]
            report["rejoin"]["cycles"] = link_cycles(*args, sizes=report["input_sizes"])
            report["rejoin"]["workers"] = link_cycles(*args, sizes=report["input_sizes"],
                                                      window=(points[0][1], points[1][0]))
        numbered = report.get("numbered_returns", {})
        if "channels" in numbered:
            from numbered_zero_reads import capture as zero_reads
            try:
                numbered["zero_reads"] = zero_reads(text, numbered, report["input_sizes"]["system"],
                                                    records, points[0][1], points[1][0])
            except (ValueError, KeyError):
                numbered["zero_error"] = "incomplete zero delivery evidence"
            else:
                from numbered_route import capture as route_counters
                try:
                    numbered["route"] = route_counters(text, numbered, report["input_sizes"]["system"],
                                                       records, graph, points[0][1], points[1][0], timing=True)
                except (ValueError, KeyError):
                    numbered["route_error"] = "incomplete route counters"
        if driver_log is not None:
            from driver_deadlines import inspect
            try:
                with driver_log.open() as lines:
                    report["driver_deadlines"] = inspect(lines, records, graph["Dummy-Driver"][0],
                                                         points[0][1], points[1][0], report.get("audio_server_pause"),
                                                         graph=graph)
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                # Keep the profile failure and independent file checks even if the timer log is incomplete.
                report["driver_timer_error"] = "invalid driver timer evidence"
        if temporary_player is None and initial is not None:
            from full_hd_lock import verify_playback
            driver = graph["Dummy-Driver"][0]
            report["stage"] = "player cadence"
            report["initial"] = verify_playback(records, driver, *initial, player_frames)
            report["release"] = verify_playback(records, driver, *release, player_frames)
            report["stage"] = "profile"
        worker = observe(records, graph, *points, quantum)
        report["worker"] = worker
        if temporary_player is None and initial is not None:
            if worker["periods"] != [dict(frames=player_frames, cycles=worker["cycles"])]:
                raise ValueError("locked period differs from the active player")
        if temporary_player is not None:
            from full_hd_lock import capture_periods, verify_playback
            from full_hd_player import analyze
            report["stage"] = "temporary player"
            driver = graph["Dummy-Driver"][0]
            if initial is not None:
                report["initial"] = verify_playback(records, driver, *initial, temporary_player)
            if release is not None:
                frames = (player_frames or 512) if initial is not None else temporary_player
                report["release"] = verify_playback(records, driver, *release, frames)
            outer, middle = capture_periods(temporary_player, initial is not None, bool(report["locks"]),
                                            worker["periods"], baseline=player_frames)
            report["temporary"] = analyze(records, phase_points, middle, report["input_sizes"], text,
                                          baseline=outer, player_first=initial is not None)
            if report.get("rejoin", {}).get("mode") == "absent":
                report["temporary"]["worker"][3]["phase"] = "absent"
        if trace_cycles:
            from full_hd_cycles import summarize
            from full_hd_dispatch import verify_recorder
            report["stage"] = "cycles"
            lower, upper = points[0][1], points[1][0]
            report["cycles"] = summarize(text, records, worker, lower, upper, SECONDS * RATE,
                                         graph["Dummy-Driver"][0], pause=pause, signals=signals)
            verify_recorder(text, report["cycles"])
            if report.get("slice_cycles_only"):
                from full_hd_dispatch import verify_packet_clocks
                report["packet_clocks"] = verify_packet_clocks(text, report["cycles"])
                report["double_clocks"] = verify_packet_clocks(text, report["cycles"], double=True)
            if "input_sizes" in report:
                from clock_rejections import correlate
                report["rejections"] = correlate(text, report["input_sizes"], report["cycles"],
                                                 records, points[0][1], points[1][0])
        if paired is None or not decode_audio_gaps:
            del records
    except DriverTickBreak as error:
        # Both temporary playback and cycle analysis check the full input
        # history at 48 kHz. The inner worker interval alone may have passed.
        report["discontinuity"] = dict(scope="input_ticks", offset_ns=error.before-points[0][1],
                                       clock_step_ns=error.after-error.before, tick_step=error.tick_step)
        if text and retain_packets(report, text) is not None:
            retain_rejections(report, text, records, points)
        raise
    except ProfileBreak as error:
        # The input samples delimit the inner interval, independent of
        # whether the graph clock or the profiler sequence went backwards.
        report["discontinuity"] = dict(offset_ns=error.before - points[0][1],
                                       clock_step_ns=error.after - error.before,
                                       sequence_step=error.step)
        # The same capture thread was sampled through one open schedstat
        # handle. Its cumulative deltas cannot be assigned to a driver cycle.
        try:
            report["discontinuity"]["schedule"] = capture_schedule(*points)
        except ValueError:
            pass
        context = clock_context(records, points[0][1], points[1][0], error)
        if context is not None:
            report["discontinuity"]["steps"] = context
        pairs = retain_packets(report, text) if trace_cycles and text else None
        packets = report.get("packets")
        if error.after == error.before and error.step == 1:
            # Keep the strict failure. Deltas between unique observations
            # cannot identify an individual cycle inside a repeated run.
            from worker_trace_pair import unaligned_xruns
            try:
                totals = unaligned_xruns(records, points[0][1], points[1][0], gap_pairs=pairs,
                                         packets=report.get("packets"))
            except ProfileBreak as later:
                # The initial repeated timestamp remains the primary failure.
                # Also identify a later reversal or skipped sequence number.
                report["discontinuity"]["counter_rejection"] = dict(
                    reason="another discontinuity", offset_ns=later.before-points[0][1],
                    clock_step_ns=later.after-later.before, sequence_step=later.step)
            except (ValueError, KeyError) as invalid:
                # Only export known fixed diagnostics, never raw profiler fields.
                reason = str(invalid)
                if reason not in ("invalid counter", "unmatched clock", "duplicate follower",
                                  "no complete interval", "profiler discontinuity", "follower discontinuity",
                                  "need interior repeats and unique endpoint times", "missing packet clocks",
                                  "inconsistent repeat timeline", "incomplete gap list"):
                    reason = "incomplete counter evidence"
                report["discontinuity"]["counter_rejection"] = dict(reason=reason)
            else:
                if totals["span_ns"] < (SECONDS-5)*10**9:
                    report["discontinuity"]["counter_rejection"] = dict(
                        reason="short observation", span_ns=totals["span_ns"])
                else:
                    report["discontinuity"]["unaligned"] = totals
                    if report.get("labelled_switch") and pairs is not None:
                        from fixture_windows import anchor
                        try:
                            totals["mix_clock"] = anchor(text, records, points[0][1], points[1][0], totals)
                        except (ValueError, KeyError):
                            totals["mix_clock_error"] = "unverified repeated clock boundaries"
                    if pairs is not None:
                        from full_hd_cycles import local_returns
                        try:
                            totals["local"] = local_returns(text, records, points[0][1], points[1][0],
                                                            pairs, packets, totals["gap_bounds"])
                        except (ValueError, KeyError):
                            totals["local_error"] = "inconsistent local counter evidence"
                    retain_rejections(report, text, records, points)
        broken = report["discontinuity"]
        if pairs is not None and "unaligned" not in broken:
            # Skipped or reversed observations invalidate profiler counts.
            # The recorder still knows which deliveries it rejected.
            retain_rejections(report, text)
            from worker_trace_pair import uninterrupted_gap_bounds
            try:
                local = uninterrupted_gap_bounds(records, points[0][1], points[1][0], pairs)
            except (ValueError, KeyError):
                local = None
            if local is not None:
                broken["uninterrupted"] = local
        raise
    finally:
        # On a second failure Python retains the original profile error as
        # context. A successful decode must not clear a failed profile.
        stage = report["stage"]
        report["stage"] = "decoding"
        numbered = report.get("numbered_returns", {})
        check_silence = "zero_reads" in numbered and not aac_edits
        decoded = array("f") if decode_audio_gaps or check_silence else None
        tracks = report.get("cycles") or report.get("packets")
        try:
            if (decode_audio_gaps and tracks is not None
                    and (report.get("labelled_switch") or "numbered_period" in report)
                    and "rejections" in report):
                report["stage"] = "labelled packets"
                retain_labelled_packets(report, tracks, text)
                report["packet_stage"] = stage
                report["stage"] = "decoding"
            elif tracks is not None and report.get("gap_trace") and "rejections" in report:
                report["stage"] = "rejection coverage"
                try:
                    check_rejected_mix(report, text, tracks)
                except (ValueError, KeyError):
                    if "discontinuity" not in report:
                        raise
                    report["rejection_error"] = "inconsistent rejection coverage"
                report["stage"] = "decoding"
        finally:
            # A packet error must not skip the independent MP4 checks.
            packet_stage = report["stage"]
            report["stage"] = "decoding"
            report["files"] = verify_files(folder, decoded=decoded, edited=aac_edits)
            report["stage"] = packet_stage
        if aac_edits:
            from segment_tools import verify_edit_line
            verify_edit_line(text, [s["presented"] for s in report["files"]])
        if check_silence and tracks is not None:
            from numbered_aac import measure
            numbered["aac_silence"] = measure(numbered, tracks, report["files"], SECONDS*RATE, decoded)
        if decode_audio_gaps and tracks is not None:
            from full_hd_audio import decode_losses
            confirmed = report.get("audio_server_pause", {}).get("mix_interval")
            report["aac_losses"], report["aac_cuts"] = decode_losses(
                folder, report["files"], decoded, text, tracks, SECONDS * RATE, edited=aac_edits, gst=gst_aac,
                pause_end=confirmed[1] if confirmed else None)
            if "temporary" in report:
                from full_hd_phase import compare
                from full_hd_player import transition_audio
                transition_audio(report["temporary"], decoded, tracks, SECONDS * RATE)
                compare(report["temporary"], decoded, tracks, SECONDS * RATE)
            if paired is not None and ("cycles" in report or "unaligned" in report.get("discontinuity", {})):
                from full_hd_one_packet import one_packet
                report["stage"] = "one packet controls"
                report["one_packet"] = one_packet(report, records, paired["timeline"], points[0][1], points[1][0],
                                                  text, encoder_rows=encoder_rows)
                from full_hd_preceding import preceding_packets
                report["stage"] = "preceding packets"
                report["preceding"] = preceding_packets(records, points[0][1], points[1][0], text, tracks)
        report["stage"] = stage
    if "driver_timer_error" in report:
        report["stage"] = "driver timers"
        raise ValueError(report["driver_timer_error"])
    report["stage"] = "complete"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("cli", "portal", "pattern"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--expect-first", choices=("system", "microphone"),
                        help="check the creation order of the two private test input nodes")
    period = parser.add_mutually_exclusive_group()
    period.add_argument("--quantum", type=int, choices=(128, 256, 512))
    period.add_argument("--negotiated-quantum", dest="quantum", action="store_const", const=None,
                        help="leave the private audio graph's period to PipeWire")
    parser.set_defaults(quantum=256)
    parser.add_argument("--player-frames", type=int, choices=(128, 256, 512),
                        help="request playback latency in frames on the negotiated graph")
    lock = parser.add_mutually_exclusive_group()
    lock.add_argument("--lock-period", action="store_true", help="test capture-only node.lock-quantum")
    lock.add_argument("--recorder-lock", action="store_true", help="use the CLI --lock-quantum option")
    parser.add_argument("--temporary-player", type=int, choices=(128, 256, 512),
                        help="join a second silent playback client from 15 to 45 seconds")
    parser.add_argument("--recorder-nice", type=int, choices=(0, 5),
                        help="verify the recorder OpenH264 priority on every picture")
    parser.add_argument("--rejoin-check", choices=("connect", "absent"),
                        help="time second 45 with or without restoring the initial silent player")
    parser.add_argument("--player-first", action="store_true",
                        help="start that client before recording and remove it from 15 to 45 seconds")
    load = parser.add_mutually_exclusive_group()
    load.add_argument("--extra-encoder", dest="encoder_fps", action="store_const", const=30,
                      help="run a second synthetic 1080p30 x264 workload without pinning CPUs")
    load.add_argument("--extra-encoder-fps", dest="encoder_fps", type=int, choices=(25, 30),
                      help="enable the extra x264 workload at this frame rate, keeping capture at 30 fps")
    parser.add_argument("--extra-encoder-batch", action="store_true",
                        help="start only the extra test encoder with SCHED_BATCH and nice 0")
    parser.add_argument("--extra-encoder-nice", type=int, choices=(0, 10, 19),
                        help="set and verify only the extra encoder's nice value")
    parser.add_argument("--compact-xruns", action="store_true",
                        help="compare gaps with follower counters, optionally with a startup slice on numbered 128-frame playback")
    parser.add_argument("--compact-gap-tail", action="store_true",
                        help="check private gap positions and wait classes without detailed packet clocks")
    parser.add_argument("--packet-clocks-only", action="store_true",
                        help="check shared packet times without pw-profiler, optionally with inherited or native slice")
    parser.add_argument("--no-profiler", action="store_true",
                        help="skip pw-profiler for ordinary negotiated recordings and read worker counters twice")
    parser.add_argument("--no-gap-trace", action="store_true",
                        help="record without --trace-gaps and verify the ordinary summary")
    parser.add_argument("--numbered-returns", action="store_true",
                        help="label playback during 128-frame compact xruns, cycle control, paired capture or player switch")
    parser.add_argument("--trace-cycles", action="store_true",
                        help="match individual mixer gaps to packet dispatch and driver cycles")
    parser.add_argument("--trace-driver-timers", action="store_true",
                        help="audit private Dummy-Driver deadlines for continuous 128-frame cycle traces")
    parser.add_argument("--trace-wakeups", action="store_true",
                        help="compare private PipeWire node logs with profiler counter changes")
    parser.add_argument("--decode-audio-gaps", action="store_true",
                        help="compare independent and continuous AAC decodes at missing mixer frames")
    parser.add_argument("--aac-edits", action="store_true",
                        help="retain and verify three AAC history packets at each Full HD cut")
    parser.add_argument("--gst-aac", action="store_true",
                        help="also compare per-file GStreamer avdec_aac playback with both FFmpeg decodes")
    parser.add_argument("--trace-encoder", action="store_true",
                        help="sample the auxiliary FFmpeg CPU clock around final SPA waits")
    parser.add_argument("--capture-slice", choices=("inherited", "short", "native", "100us"),
                        help="inherit, use 500 us from startup (native), or apply chrt at the first checkpoint "
                             "(short for 500 us, 100us for cycle-only trials)")
    parser.add_argument("--paired-delay-us", type=int, choices=(100, 1000),
                        help="pause after each paired read in microseconds (default 1000)")
    parser.add_argument("--paired-workers", action="store_true",
                        help="sample both private PipeWire server and capture workers during --trace-cycles")
    parser.add_argument("--audio-player-pause-ms", type=int,
                        help="pause only the private 128-frame pw-play child at 25 seconds (1..100 ms, driver timers or numbered returns)")
    parser.add_argument("--audio-server-pause-ms", type=int,
                        help="pause the private test audio daemon at 25 seconds (1..100 ms, requires --trace-cycles)")
    parser.add_argument("--reference-pause", action="store_true",
                        help="pause only the verified recorder child for 55 ms and trace the affected cycles")
    parser.add_argument("--pause-advance-ms", type=int, default=0,
                        help="start the reference pause up to 55 ms earlier to study recovery at a segment cut")
    parser.add_argument("--require-complete-audio", action="store_true")
    args = parser.parse_args()
    try:
        checkpoints(args.reference_pause, args.pause_advance_ms)
    except ValueError as error:
        parser.error(str(error))
    if args.player_frames is not None and args.quantum is not None:
        parser.error("--player-frames requires --negotiated-quantum")
    if args.paired_delay_us is not None and not args.paired_workers:
        parser.error("--paired-delay-us requires --paired-workers")
    enabled = args.encoder_fps is not None
    if args.trace_wakeups and not args.trace_cycles:
        parser.error("--trace-wakeups requires --trace-cycles")
    if args.decode_audio_gaps and not args.trace_cycles:
        parser.error("--decode-audio-gaps requires --trace-cycles")
    if args.aac_edits and not args.decode_audio_gaps:
        parser.error("--aac-edits requires --decode-audio-gaps")
    if args.gst_aac and not args.decode_audio_gaps:
        parser.error("--gst-aac requires --decode-audio-gaps")
    if args.extra_encoder_batch and args.extra_encoder_nice != 0:
        parser.error("--extra-encoder-batch requires --extra-encoder-nice 0")
    if args.extra_encoder_nice is not None and not enabled:
        parser.error("--extra-encoder-nice requires an extra encoder")
    if args.trace_encoder and (not enabled or not args.trace_cycles or args.reference_pause):
        parser.error("--trace-encoder requires an extra encoder, --trace-cycles and no reference pause")
    result = dict(quantum=args.quantum, temporary_player=args.temporary_player,
                  extra_encoder=enabled, extra_encoder_fps=args.encoder_fps,
                  player_frames=args.player_frames)
    try:
        trial(*(p.resolve(strict=True) for p in (args.cli, args.portal, args.pattern)),
              args.quantum, result, extra_encoder=enabled, encoder_fps=args.encoder_fps, trace_cycles=args.trace_cycles,
              reference_pause=args.reference_pause, player_frames=args.player_frames, trace_encoder=args.trace_encoder,
              encoder_nice=args.extra_encoder_nice, encoder_batch=args.extra_encoder_batch,
              trace_wakeups=args.trace_wakeups, trace_driver_timers=args.trace_driver_timers,
              decode_audio_gaps=args.decode_audio_gaps, pause_advance_ms=args.pause_advance_ms,
              aac_edits=args.aac_edits, gst_aac=args.gst_aac, temporary_player=args.temporary_player,
              lock_period=args.lock_period, recorder_lock=args.recorder_lock, player_first=args.player_first,
              recorder_nice=args.recorder_nice, no_gap_trace=args.no_gap_trace, expect_first=args.expect_first,
              server_pause_ms=args.audio_server_pause_ms, player_pause_ms=args.audio_player_pause_ms,
              paired_workers=args.paired_workers,
              paired_delay_us=args.paired_delay_us, capture_slice=args.capture_slice, no_profiler=args.no_profiler,
              packet_clocks_only=args.packet_clocks_only, numbered_returns=args.numbered_returns,
              rejoin_check=args.rejoin_check, compact_gap_tail=args.compact_gap_tail,
              compact_xruns=args.compact_xruns)
    finally:
        print(json.dumps(result, separators=(",", ":")), flush=True)
    if args.require_complete_audio and result["capture"]["missing"]:
        raise SystemExit("incomplete audio")
