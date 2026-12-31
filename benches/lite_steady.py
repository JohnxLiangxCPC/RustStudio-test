"""Continuous Lite recordings on the private graph with optional isolated controls."""
from contextlib import nullcontext
import re
import subprocess
import time

from lite_connected import sample_connected
from lite_pause_access import read_clock, routing_hint
from lite_pause_report import copied
from probe_drivers import verify
from worker_trace_pair import NODES, sample

INPUTS = ("system", "microphone")
UPSTREAM = ("pw-play", "test-output", "tone-mic")


def capture_failure(proc, log, error):
    """Give the recorder time to report why its sampled worker disappeared."""
    if isinstance(error, (FileNotFoundError, ProcessLookupError)):
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return None
    if proc.poll() is None:
        return None
    log.seek(0)
    text = log.read()
    # Never return arbitrary panic messages, filenames or the recording directory.
    failures = re.findall(
        r"^Lite steady failure (?:before-poll|audio-poll|video-processing|source-poll|"
        r"before-submission|encoder-queue|unclassified) frames=[0-9]{1,10} files=[0-9]{1,10}$",
        text, re.MULTILINE)
    if len(failures) == 1:
        return failures[0]
    panic = re.search(r"panicked at apps/desktop/src/main\.rs:([0-9]+):([0-9]+):", text)
    if panic:
        return f"steady capture failed in main.rs at {panic[1]}:{panic[2]}"
    return None


def server_window(daemon, hold):
    """An isolated audio child only. The video server and Lite keep running."""
    import signal
    from pathlib import Path
    from lite_steady_encoder import stopped

    if daemon.poll() is not None or type(hold) is not bool:
        raise ValueError("invalid private audio server trial")
    tasks = Path("/proc") / str(daemon.pid) / "task"
    start = time.monotonic_ns()
    if hold:
        daemon.send_signal(signal.SIGSTOP)
    try:
        if hold:
            while not stopped(tasks):
                if daemon.poll() is not None or time.monotonic_ns()-start >= 25_000_000:
                    raise RuntimeError("private server did not stop")
                time.sleep(.0005)
        ready = time.monotonic_ns()
        time.sleep(.012)
        end = time.monotonic_ns()
        if hold and not stopped(tasks):
            raise RuntimeError("private server resumed early")
    finally:
        if hold:
            daemon.send_signal(signal.SIGCONT)
    if not 12_000_000 <= end-ready <= end-start < 50_000_000:
        raise ValueError("unexpected server observation duration")
    return ready, end


def measure(folder, wait, graph, dump, *, pressure=None, until_saved=None, audio_server=None):
    from lite_pause_retry import first_partial
    from pipewire_retry_recording import capture_links, capture_task

    take = first_partial(folder, wait)
    wide = pressure is not None and pressure[0].get("wide")
    if wide:
        opened = time.monotonic_ns()
    phases = pressure is not None and pressure[0].get("phases")
    if pressure is not None and not phases:
        wait(lambda: (take/"00001.mp4").is_file())
    objects = dump()
    links = capture_links(objects, graph)
    task = capture_task(objects, graph)

    def checkpoint():
        with task.open("rb", buffering=0) as handle:
            return sample(handle)

    if phases:
        initial = checkpoint()
        wait(lambda: (take/"00001.mp4").is_file())
        before = checkpoint()
    window = nullcontext()
    if pressure is not None:
        row, load = pressure
        from pipewire_retry_recording import capture_priority, pressure_placement
        from worker_trace_pair import frame_count, stop
        _, progress, encoder = load
        if "pause_encoder" in row:
            from lite_steady_encoder import observe_encoder
            if until_saved is None:
                window = observe_encoder(load, row)
            else:
                until_saved.enter_context(observe_encoder(load, row))
    monitor = nullcontext()
    if pressure is not None and "paired" in row:
        import os
        from lite_paired_schedule import observe, placement
        cpu, row["slots"] = placement(row["paired"], load[0][1], os.sched_getaffinity(0))
        monitor = observe(audio_server, task, cpu)
    with window, monitor as readings:
        if pressure is not None:
            capture_priority(task, row["worker_nice"], apply=True)
            pin = "inherited_load" not in row
            allowed = pressure_placement(task, load, apply=True, pin=pin)
            if row.get("sustained"):
                row["allowed_cpus"] = sorted(allowed)
            if not pin:
                # prepare() chooses a CPU for FFmpeg only. The audio worker
                # keeps the recorder's full mask for the entire take.
                row.update(capture_cpu=None, capture_cpus=sorted(allowed), mode="inherited")
            if "server_hold" in row:
                if not wide or pin or not row.get("sustained") or audio_server is None:
                    raise ValueError("server trial requires an isolated dual driver graph")
                ready, end = server_window(audio_server, row["server_hold"])
                row["_server_window"] = ready, end
                row["server_ns"] = end-ready
                time.sleep(.1)
            first = frame_count(progress) if encoder is not None else None
        with task.open("rb", buffering=0) as handle:
            window_ms = 22_000
            if pressure is not None:
                window_ms = 18_000 if row.get("sustained") else 2000
            points = [sample(handle), *sample_connected(handle, window_ms), sample(handle)]
        if pressure is not None:
            frames = frame_count(progress)-first if encoder is not None else None
            capture_priority(task, row["worker_nice"])
            if pressure_placement(task, load, pin=pin) != allowed:
                raise ValueError("CPU set changed during the sample")
            if frames is not None and row.get("pause_encoder") is not True:
                if frames <= 0:
                    raise ValueError("no external encoding progress during connected sampling")
                row["encoder_frames"] = frames
        if phases:
            closing = checkpoint()
    if readings is not None:
        row["_timeline"] = readings["timeline"]
    if pressure is not None:
        # Use identical observation boundaries for pinned and inherited CPU masks.
        track_load = row.get("sustained")
        if track_load:
            stopping = time.monotonic_ns()
        if until_saved is None and encoder is not None:
            stop(encoder)
        if track_load:
            stopped = time.monotonic_ns() if encoder is not None else stopping
        if phases:
            after = checkpoint()
            time.sleep(16)
            tail = checkpoint()
            row["_phase_points"] = [initial, before, points[0], points[-1], closing, after, tail]
    objects = dump()
    if task != capture_task(objects, graph) or links != capture_links(objects, graph):
        raise ValueError("capture thread or links changed in the steady window")
    if wide:
        # The external load has already stopped. Keep the timing and length
        # of the scheduler sample independent of the larger profiler window.
        wait(lambda: (take/"00022.mp4").is_file(), seconds=28)
        end = time.monotonic_ns()
        row["_wide_bounds"] = opened, end
        if track_load:
            row["_load_bounds"] = opened, points[0][1], points[-1][0], stopping, stopped, end
    return take, points


def accounting(clocks, points):
    """Only two samples within the same read-free window can bound a local rise."""
    from pipewire_retry_recording import worker_intervals

    spans = worker_intervals(points)
    if not spans:
        raise ValueError("incomplete steady measurements")
    waits = [s[2] for s in spans]
    windows = [set() for _ in spans]
    within = [0, 0]
    across = [0, 0]
    skipped = [0, 0]
    # Every source has its own sequence and clock. Only the worker's
    # read-free intervals are common to both streams.
    independent = isinstance(clocks, dict)
    counts = []
    for k, node in enumerate(NODES):
        ticks = clocks[INPUTS[k]] if independent else clocks
        if len(ticks) < 2:
            raise ValueError("incomplete steady measurements")
        repeated = breaks = 0
        owners = []
        i = 0
        for tick in ticks:
            stamp = tick["stamp"]
            while i < len(spans) and stamp >= points[i+1][0]:
                i += 1
            owners.append(i if i < len(spans) and points[i][1] <= stamp else None)
        for j, (a, b) in enumerate(zip(ticks, ticks[1:])):
            step = b["sequence"]-a["sequence"]
            if step <= 0 or b["stamp"] < a["stamp"]:
                raise ValueError("steady driver moved backwards")
            repeated += int(a["stamp"] == b["stamp"])
            breaks += int(step != 1)
            left, right = owners[j:j+2]
            delta = b["inputs"][node]-a["inputs"][node]
            if delta < 0:
                raise ValueError("capture xrun counter reset")
            if step != 1:
                skipped[k] += delta
            elif left is None or left != right:
                across[k] += delta
            elif delta:
                within[k] += delta
                windows[left].add(k)
        counts.append((len(ticks), repeated, breaks))

    def per_clock(i):
        return [c[i] for c in counts] if independent else counts[0][i]

    return dict(observations=per_clock(0), repeated=per_clock(1), breaks=per_clock(2),
                xruns=dict(within=within, across=across, skipped=skipped),
                worker=dict(samples=len(points), elapsed_ns=points[-1][0]-points[0][1],
                            cpu_ns=sum(s[1] for s in spans), wait_ns=sum(waits),
                            slices=sum(s[3] for s in spans), peak_wait_ns=max(waits),
                            rise_windows=sum(map(bool, windows)),
                            both_windows=sum(len(w)==2 for w in windows),
                            peak_rise_wait_ns=max((d for w, d in zip(windows, waits) if w), default=None)))


def reports(text, *, traced):
    """Check the normal copy action against the recording worker's final counters."""
    rows = copied(text, [], traced=traced)
    for name, row in rows.items():
        packets, = re.findall(rf"^{name} input: (\d+) packets, forward gaps (\d+), widest (\d+) frames, "
                              r"overlaps (\d+), repeated timestamps (\d+), backwards (\d+)$", text, re.M)
        count, total, widest, overlap, repeated, backwards = map(int, packets)
        if not count > total or [total, widest] != [row["gaps"], row["widest"]]:
            raise ValueError("copied input counters disagree with raw packets")
        classes, = re.findall(rf"^{name} missing frames: expired (\d+), holes (\d+), underrun (\d+)$", text, re.M)
        row["loss"] = list(map(int, classes))
        if sum(row["loss"]) != row["missing"]:
            raise ValueError("mixed frame totals do not match the saved report")
        clock = read_clock(text, "saved", name)
        coverage, = re.findall(rf"^{name} clock coverage: (\d+) accepted frames, (\d+) measured, "
                               r"(\d+) interrupted, (\d+) pending$", text, re.M)
        if list(map(int, coverage)) != [clock[k] for k in ("accepted", "measured", "interrupted", "pending")]:
            raise ValueError("copied clock totals differ")
        row.update(packets=count, overlaps=overlap, repeats=repeated, backwards=backwards,
                   clock=clock, hint=routing_hint(text, name, row, "copied"))
    return rows


def late_intervals(text, name, packets, gaps, stage):
    """Recompute both denominators from raw counters without a packet trace."""
    from lite_pause_report import LABELS
    label = {"dequeue": "packet retrieval", "delivery": "mixer delivery"}[stage]
    row, = re.findall(rf"^{name} {stage}: (\d+) late intervals, (\d+) with timestamp gaps, ", text, re.M)
    late, during = map(int, row)
    other = packets-1-gaps
    if not 0 <= during <= gaps or not 0 <= late-during <= other:
        raise ValueError("impossible late interval counts")
    prefix = f"Lite copied Late {label}  ·  {LABELS[name]}  ·  "
    expected = []
    if gaps and other:
        expected.append(f"{prefix}{during} of {gaps} intervals with a timestamp gap, "
                        f"{late-during} of {other} without (over 2 ms late)")
    if [s for s in text.splitlines() if s.startswith(prefix)] != expected:
        raise ValueError("copied late intervals disagree with native packet counts")
    return dict(gap=[during, gaps], other=[late-during, other])


def verify_runnable_comparison(text, inputs, returns):
    """Check the traced report against measured pairs on each affected source."""
    label = "runnable wait reached the prior packet duration at"
    expected = []
    for name, title in zip(INPUTS, ("System audio", "Microphone"), strict=True):
        groups = returns[name].get("ready_pairs", {})
        if not inputs[name]["missing"] or "runnable" not in groups.get("gap", {}):
            continue
        gap = groups["gap"]["runnable"]
        normal = groups["contiguous"]["runnable"]
        gaps = gap["below"] + gap["reached"]
        contiguous = normal["below"] + normal["reached"]
        if gaps and contiguous:
            expected.append(f"{title} {label} {gap['reached']} of {gaps} measured raw gaps and "
                            f"{normal['reached']} of {contiguous} measured contiguous pairs. "
                            f"Unmeasured gaps {gap['unavailable']}, contiguous pairs {normal['unavailable']}.")
    if [line for line in text.splitlines() if label in line] != expected:
        raise ValueError("runnable wait comparison disagrees with raw packet pairs")


def gap_runs(text, name, total, details, *, action="copied"):
    """Independently group raw packet indices, even outside the profiler window."""
    from itertools import groupby
    from lite_pause_report import LABELS

    prefix = f"Lite {action} Input timestamp gaps  ·  {LABELS[name]}  ·  "
    line, = [line for line in text.splitlines() if line.startswith(prefix)]
    found = re.findall(r"  ·  Gap runs (\d+), longest (\d+) in a row(?:$|  ·  )", line)
    if total < 2:
        if "Gap runs" in line:
            raise ValueError("unnecessary gap run summary")
        return None
    if len(found) != 1:
        raise ValueError("missing gap run summary")
    runs, longest = map(int, found[0])
    if not (0 < runs <= total and 0 < longest <= total-runs+1 and total <= runs*longest):
        raise ValueError("invalid gap run totals")
    if details is not None:
        omitted = details["omitted"]
        ids = [r["packet_index"] for r in details["rows"]]
        sizes = [len(list(group)) for _, group in groupby(enumerate(ids), lambda pair: pair[1]-pair[0])]
        if (len(ids)+omitted != total or not sizes or not len(sizes) <= runs <= len(sizes)+omitted
                or not max(sizes) <= longest <= max(max(sizes), sizes[-1]+omitted)):
            raise ValueError("copied gap runs disagree with packet trace")
    return [runs, longest]


def unmarked_widths(text, name, entry):
    from lite_pause_report import LABELS

    total = entry["gaps"]
    count, = re.findall(rf"^{name} gap markers: (\d+) of {total} forward gaps without a discontinuity flag$", text, re.M)
    count = int(count)
    label = LABELS[name]
    prefix = f"Lite copied Input timestamp gaps  ·  {label}  ·  "
    line, = [s for s in text.splitlines() if s.startswith(prefix)]
    if count > total or (total and f"{count} without a discontinuity flag" not in line.split("  ·  ")):
        raise ValueError("inconsistent unmarked gap count")
    cli = re.findall(rf"^{name} unmarked gap frames: (.*)$", text, re.M)
    copied = re.findall(rf"^Lite copied Gaps without a discontinuity flag  ·  {label}  ·  (.*)$", text, re.M)
    if cli != copied or len(cli) != int(count > 0):
        raise ValueError("copied unmarked widths differ from raw capture")
    if not count:
        return [0, 0, 0]
    match = re.fullmatch(r"(\d+) raw frames before mixing, widest (\d+) frames", cli[0])
    if not match:
        raise ValueError("invalid unmarked gap widths")
    frames, widest = map(int, match.groups())
    if not (96 < widest <= entry["widest"] and widest + (count-1)*97 <= frames <= count*widest):
        raise ValueError("impossible unmarked gap widths")
    return [count, frames, widest]


def shared_buffer_gaps(text, inputs, frames):
    """Cross-check the saved row against all nine pairs of mixer loss classes."""
    from audio_gaps import shared_gap, shared_loss_totals

    both, = re.findall(r"^Lite both missing (\d+) frames$", text, re.M)
    both = int(both)
    lengths = re.findall(r"^(?:system|microphone): \d+/(\d+) aligned frames,", text, re.M)
    if len(lengths) != 2 or any(int(n) != frames for n in lengths):
        raise ValueError("steady recording has an unverified mix tail")
    longest = shared_gap(text, both, frames)
    counts = shared_loss_totals(text, both, longest, missing={k: v["missing"] for k, v in inputs.items()})
    if both and counts is None:
        raise ValueError("missing shared loss totals")
    holes = counts["holes"]["holes"] if counts else 0
    system, mic = (inputs[name]["loss"][1]-holes for name in INPUTS)
    distinct = system+mic+holes
    if min(system, mic) < 0 or distinct > sum(v["missing"] for v in inputs.values())-both:
        raise ValueError("invalid buffer gap intersection")
    split = [s for s in text.splitlines() if s.startswith("Lite copied Buffer gaps by input")]
    expected = []
    if system or mic:
        unit = "frame" if distinct == 1 else "frames"
        expected.append(f"Lite copied Buffer gaps by input  ·  System only {system}, microphone only {mic}, "
                        f"both {holes}  ·  {distinct} stereo {unit} ({distinct/48:.2f} ms) before mixing."
                        f" Within saved video  ·  {distinct} of {distinct} "
                        f"(system only {system}, microphone only {mic}, both {holes}).")
    if split != expected:
        raise ValueError("copied buffer gap counts do not match mixed loss classes")
    rows = [s for s in text.splitlines() if s.startswith("Lite copied Simultaneous buffer gaps")]
    expected = []
    if holes:
        unit = "frame" if holes == 1 else "frames"
        line = (f"Lite copied Simultaneous buffer gaps  ·  {holes} stereo {unit} before mixing, "
                f"included in both totals. Within saved video  ·  {holes} of {holes}.")
        if all(v["gaps"] and v["unmarked"][0] == v["gaps"] for v in inputs.values()):
            line += " Try a separate take with other video encoders paused until saving finishes. Compare this count."
        expected.append(line)
    if rows != expected:
        raise ValueError("inconsistent shared buffer gap guidance")
    return dict(both=both, holes=holes, distinct=distinct, compare=bool(rows and "video encoders" in rows[0]))


def check_periods(row, drivers):
    """Verify the live quantum and dominant scheduled step on the intended source."""
    for name in INPUTS:
        expected = row.get("second_period", row["lite_steady"]) if name == row.get("second_driver") else row["lite_steady"]
        driver = drivers[name]
        if driver["quanta"] != [expected]:
            raise ValueError(f"unexpected {name} capture quantum")
        if "second_period" in row and (driver["step_frames"] != expected
                                       or 2*driver["other_steps"] >= driver["cycles"]-1):
            raise ValueError(f"unexpected {name} scheduled step")


def review_steady(row, take, text, records, graph, points):
    from pipewire_retry_recording import inspect

    row["stage"] = "steady-reports"
    timing = re.findall(r"^Lite worker timing ns ((?:[0-9]+ ){5}[0-9]+)$", text, re.M)
    if timing:
        values, = timing
        numbers = list(map(int, values.split()))
        row["worker_timing_ns"] = dict(lifetime=numbers[:3], recording=numbers[3:])
    if "allowed_cpus" in row or "capture_cpus" in row:
        opened, = re.findall(r"^Lite audio worker CPUs at open (\d+)$", text, re.M)
        initial = row.get("allowed_cpus", row.get("capture_cpus"))
        if int(opened) != len(initial):
            raise ValueError("initial audio affinity disagrees with the inherited CPU set")
        row["worker_cpus_at_open"] = int(opened)
        cpus, = re.findall(r"^Lite audio worker CPUs at stop (\d+)$", text, re.M)
        expected = len(row["capture_cpus"]) if row.get("mode") == "inherited" else 1
        if int(cpus) != expected:
            raise ValueError("final audio affinity disagrees with the external worker observation")
        row["worker_cpus_at_stop"] = expected
    count, = re.findall(r"^Lite saved (\d+) frames$", text, re.M)
    fps = row.get("steady_fps", 30)
    if fps not in (30, 60) or not 24*fps <= int(count) < 27*fps:
        raise ValueError("unexpected steady duration")
    row["inputs"] = reports(text, traced=row["trace"])
    for name, entry in row["inputs"].items():
        entry["unmarked"] = unmarked_widths(text, name, entry)
        entry["retrieval"] = late_intervals(text, name, entry["packets"], entry["gaps"], "dequeue")
        entry["delivery"] = late_intervals(text, name, entry["packets"], entry["gaps"], "delivery")
    row["shared"] = shared_buffer_gaps(text, row["inputs"], int(count)*(48000//fps))
    row["stage"] = "steady-driver"
    profile = dict(separate=row.get("second_driver", "shared"))
    cycles = verify(records, points[0][1], points[-1][0], graph, profile,
                    sequence=True, upstream=UPSTREAM, repeated=True)
    check_periods(row, profile["drivers"])
    if "second_period" in row:
        row["periods"] = {k: [v["step_frames"], v["other_steps"]] for k, v in profile["drivers"].items()}
    if "second_driver" in row:
        if profile["drivers"]["system"]["driver"] == profile["drivers"]["microphone"]["driver"]:
            raise ValueError("expected independent capture drivers")
        clocks = cycles
    else:
        if cycles["system"] != cycles["microphone"]:
            raise ValueError("unexpected capture clock")
        clocks = cycles["system"]
    row["schedule"] = summary = accounting(clocks, points)
    for k, name in enumerate(INPUTS):
        if sum(v[k] for v in summary["xruns"].values()) != profile["drivers"][name]["xruns"]:
            raise ValueError("unaccounted capture counter changes")
    row["upstream"] = {}
    for name in UPSTREAM:
        ticks = cycles["microphone" if name == "tone-mic" else "system"]
        counts = [tick["inputs"][name] for tick in ticks if name in tick["inputs"]]
        if len(counts) != len(ticks) or any(x > y for x, y in zip(counts, counts[1:])):
            raise ValueError("incomplete steady upstream counters")
        row["upstream"][name] = counts[-1]-counts[0]
    if row["trace"]:
        from lite_steady_edges import track_returns
        row["stage"] = "steady-returns"
        phases = row.pop("_phase_points", None)
        if phases:
            from lite_steady_phases import observe, partition
            clocks = observe(records, graph, phases, row["lite_steady"])
        if row.get("wide"):
            from lite_steady_window import extend, partition as partition_wide
            clocks = extend(records, graph, row.pop("_wide_bounds"), row, cycles)
        bounds = row.pop("_load_bounds", None)
        if bounds:
            from lite_steady_load import windows
            row["phase_ns"] = {key: b-a for key, (a, b) in windows(bounds).items()}
        window = row.pop("_server_window", None)
        row["returns"] = track_returns(row["inputs"], text, clocks, records, load_bounds=bounds,
                                       server_window=window)
        if (timeline := row.pop("_timeline", None)) is not None:
            interval = points[0][1], points[-1][0]
            row["paired_schedule"] = timeline.summary(window)
            row["paired_schedule"]["load"] = timeline.load_sample(interval)
            for name, source in row["returns"].items():
                period = row["second_period"] if name == row["second_driver"] else row["lite_steady"]
                source["paired_gaps"] = timeline.gaps(source, window, period, interval)
        verify_runnable_comparison(text, row["inputs"], row["returns"])
        if row.get("wide"):
            for name, node in zip(INPUTS, NODES, strict=True):
                source = row["returns"][name]
                upstream = ("tone-mic",) if name == "microphone" else ("pw-play", "test-output")
                source["wide"] = partition_wide(clocks[name], cycles[name], node, source, upstream)
                if bounds:
                    from lite_steady_order import compare
                    order = compare(clocks[name], node, source, upstream)
                    if (sum(order["first"].values()) != row["inputs"][name]["gaps"]
                            or any(sum(order["nodes"][k].values()) != sum(v)
                                   for k, v in source["wide"]["upstream"].items())):
                        raise ValueError("inconsistent upstream edge classification")
                    steps = source["steps"]
                    if (sum(steps["gaps"].values()) != order["first"].get("unmatched", 0)
                            or any(steps["xruns"].get(k, 0) != v.get("discontinuous", 0)
                                   for k, v in order["nodes"].items())):
                        raise ValueError("inconsistent clock discontinuities and xrun totals")
                    source["order"] = order
        if phases:
            row["phases"] = partition(clocks, phases, row["returns"], held=row.get("defer_exit", False))
    for name, data in row["inputs"].items():
        data["runs"] = gap_runs(text, name, data["gaps"], row.get("returns", {}).get(name))
    row["stage"] = "steady-decode"
    height = row.get("draft_height", 720)
    if fps == 60 and text.splitlines().count(f"Lite verified {height}p60 preview, F9 and saved take.") != 1:
        raise ValueError("missing 60 fps saved mode")
    if row.get("draft"):
        from lite_overlay import check, costs
        row["overlay"] = check(take, text, fps=fps, height=height)
        row["program_cost"] = costs(text, int(count))
    if row.get("draft_replay"):
        from lite_steady_cuts import boundary_replay
        if not row.get("draft") or fps not in (30, 60) or int(count) % 3:
            raise ValueError("expected Studio segments with whole 10 ms windows")
        edited = row.get("aac_edits", False)
        compare = None
        if row.get("compare_players"):
            from lite_fade_players import playback

            def compare(segments, lengths, separate, continuous):
                row["players"] = playback(take, int(count)*(48000//fps), segments,
                                          lengths, separate, continuous)

        decoded = inspect(take, fps, int(count), shared=set(), expected_size=(height*16//9, height),
                          edited=edited, on_decode=compare)
        if edited:
            from retry_edits import presentation
            row["presentation"] = presentation(text, decoded["edits"])
        row["decoded"] = boundary_replay(decoded)
    elif row.get("restart_60"):
        from lite_steady_cuts import boundary_replay
        if fps != 60 or int(count) % 3:
            raise ValueError("expected whole 10 ms windows at 60 fps")
        decoded = inspect(take, fps, int(count), shared=set(), edited=row["aac_edits"])
        if row["aac_edits"]:
            from retry_edits import presentation
            row["presentation"] = presentation(text, decoded["edits"])
        row["decoded"] = boundary_replay(decoded)
    elif row.get("loud_mix"):
        from recording_content import LEAD_IN, tone_level

        timing, = re.findall(r"^Lite reduced mix at frame (\d+), stable after 5 s, first clip (\d+), total (\d+)$",
                             text, re.M)
        click, first, total = map(int, timing)
        if not 60 <= click < 120 or not 0 <= first < click*1600 or not 0 < total <= 5*48000:
            raise ValueError("unexpected mix adjustment timing")

        def levels(_segments, _lengths, _separate, pcm):
            samples = {}
            for label, second in (("before", 1), ("after", 6), ("end", 22)):
                start = 2*(LEAD_IN + second*48000)
                samples[label] = [[round(tone_level(pcm[start+side:start+9600:2], hz), 5)
                                   for hz in (660, 440)] for side in (0, 1)]
            for side in (0, 1):
                for route in (0, 1):
                    prior = samples["before"][side][route]
                    for label in ("after", "end"):
                        if not 0.02 < samples[label][side][route] < prior:
                            raise ValueError("expected two audible, attenuated tones on each channel")
            row["mix_adjustment"] = dict(click=click, first=first, clipped=total, levels=samples)

        if row.get("aac_edits"):
            from retry_edits import presentation
            row["decoded"] = inspect(take, 30, int(count), on_decode=levels, edited=True)
            row["presentation"] = presentation(text, row["decoded"]["edits"])
        elif row.get("restart"):
            from lite_steady_cuts import adjusted_replay
            if int(count) % 3:
                raise ValueError("expected a whole number of 10 ms windows for AAC replay")
            row["decoded"] = adjusted_replay(inspect(take, 30, int(count), on_decode=levels,
                                                     shared=set()), click)
        else:
            row["decoded"] = inspect(take, 30, int(count), on_decode=levels)
    elif row.get("tones"):
        from lite_steady_tones import tone_path
        row["decoded"] = inspect(take, 30, int(count), on_audio=lambda audio, frames:
                                 tone_path(text, row["returns"], audio, frames))
        if row.get("check_mix_blocks"):
            from lite_missing_report import comparison
            row["block_comparison"] = comparison(text, row["inputs"], row["decoded"]["tone_path"])
            if "paired_schedule" in row:
                from lite_missing_runs import positions
                from lite_onset_waits import compare as matched_waits
                from lite_paired_loss import capture_totals, partition as paired_loss
                from lite_mixer_onsets import mix_origin, summarize as mixer_onsets

                origin = mix_origin(text, INPUTS)
                for name, node in zip(INPUTS, NODES, strict=True):
                    source = row["returns"][name]
                    runs = positions(text, name, int(count)*(48000//fps))
                    submitted = row["decoded"]["tone_path"][name]["loss_positions"]["frames"]
                    period = row["second_period"] if name == row["second_driver"] else row["lite_steady"]
                    source["paired_path"] = paired_loss(
                        source, runs, submitted, clocks[name], timeline, window, interval, period,
                        upstream=tuple(source["wide"]["upstream"]))
                    source["paired_loss"] = capture_totals(source["paired_path"])
                    source["onsets"] = mixer_onsets(
                        runs, origin, clocks[name], (node, *source["wide"]["upstream"]),
                        schedule=(timeline, interval, period, int(count)*(48000//fps)))
                    source["matched_waits"] = matched_waits(
                        runs, origin, timeline, interval, period, int(count)*(48000//fps))
    elif row.get("restart"):
        from lite_steady_cuts import summarize
        if int(count) % 3:
            raise ValueError("expected a whole number of 10 ms windows for AAC replay")
        row["decoded"] = summarize(inspect(take, 30, int(count), shared=set()))
    else:
        expected = (height*16//9, height) if row.get("draft") else None
        row["decoded"] = inspect(take, fps, int(count), expected_size=expected)


def pressure_case(attempt):
    from pipewire_retry_recording import recording_pressure
    if type(attempt) is not int or attempt not in (3, 4, 5, 6):
        raise ValueError("expected one of the shared CPU trials")
    return recording_pressure(attempt)


def run(lite, portal, period, *, trace=False, restart=False, pressure=None, tones=False,
        separate_encoder=False, pause_encoder=None, phases=False, defer_exit=False,
        second_driver=None, second_period=None, encoder_nice=None, wide=False, inherited_load=None,
        sustained=False, server_hold=None, paired=None, check_mix_blocks=False):
    from pipewire_retry_recording import trial
    row = dict(lite_steady=period, trace=trace, restart=restart)
    if check_mix_blocks:
        if not tones:
            raise ValueError("block comparison needs the private tone trace")
        row["check_mix_blocks"] = True
    if type(sustained) is not bool or sustained and (
            not wide or (encoder_nice is None and inherited_load != "idle")
            or not tones):
        raise ValueError("sustained load requires a wide dual-driver encoder comparison with tones")
    if sustained:
        row["sustained"] = True
    if paired is not None:
        if paired not in ("inherited", "shared", "separate") or server_hold is None:
            raise ValueError("paired scheduling requires a server control")
        row["paired"] = paired
    if server_hold is not None:
        if type(server_hold) is not bool or not sustained or inherited_load != "active":
            raise ValueError("server control requires sustained inherited load")
        row["server_hold"] = server_hold
    if inherited_load is not None:
        # Vary FFmpeg priority only with a known server CPU, leaving
        # capture unpinned. Preserve nice 0 in the affinity control.
        matched = (sustained and inherited_load == "active"
                   and (encoder_nice == 0 or (paired in ("shared", "separate") and encoder_nice == 10)))
        if (inherited_load not in ("active", "idle") or not wide or pressure not in (3, 6)
                or separate_encoder or pause_encoder is not None
                or (encoder_nice is not None and not matched)):
            raise ValueError("expected a normal priority capture with inherited placement")
        row["inherited_load"] = inherited_load
    if type(wide) is not bool or wide and (second_period is None or not trace or phases):
        raise ValueError("wide observation requires traced dual periods without exit phases")
    if wide:
        row["wide"] = True
    if tones:
        if not trace or restart:
            raise ValueError("tone comparison requires a traced steady recording without restart replay")
        row["tones"] = True
    if second_driver is not None:
        if second_driver not in INPUTS or phases or pressure is None:
            raise ValueError("second driver requires a steady pressure trial without exit phases")
        row["second_driver"] = second_driver
    if second_period is not None:
        periods = (128, 256, 512) if paired is not None else (128, 512)
        if second_driver is None or type(second_period) is not int or second_period not in periods:
            raise ValueError("invalid secondary driver period for this comparison")
        row["second_period"] = second_period
    if phases:
        if pause_encoder is None:
            raise ValueError("capture phases require an encoder comparison")
        row["phases"] = True
    if defer_exit:
        if not phases or pause_encoder is not True:
            raise ValueError("deferred exit requires paused capture phases")
        row["defer_exit"] = True
    if pause_encoder is not None:
        if type(pause_encoder) is not bool or pressure is None or separate_encoder:
            raise ValueError("pause comparison requires a shared external encoder")
        row["pause_encoder"] = pause_encoder
    if encoder_nice is not None:
        if (type(encoder_nice) is not int or encoder_nice not in (0, 10)
                or pressure not in (3, 6) or separate_encoder or pause_encoder is not None):
            raise ValueError("encoder priority requires active shared pressure and normal capture priority")
        row.update(encoder_nice=encoder_nice, pause_encoder=False)
    if type(separate_encoder) is not bool or (separate_encoder and pressure is None):
        raise ValueError("separate encoder placement requires a pressure trial")
    if pressure is not None:
        row.update(pressure_case(pressure))
        if inherited_load == "idle":
            row["mode"] = "idle"
        if separate_encoder:
            row["mode"] = "separate"
        if not trace and (pressure not in (3, 6) or second_period != 128 or separate_encoder
                          or pause_encoder is not None or encoder_nice is not None):
            raise ValueError("untraced pressure requires a normal priority mixed-period pair")
        if restart or period != 512:
            raise ValueError("expected 512-frame steady pressure case")
    try:
        trial(lite.resolve(strict=True), portal.resolve(strict=True), 30, row, profile=True)
    except Exception as error:
        error.add_note(row.get("stage", "setup"))
        raise
    return row
