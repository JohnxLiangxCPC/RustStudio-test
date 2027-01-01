"""Match private Lite save reports to separate profiler and task lifetimes."""
from contextlib import contextmanager
import json
import re
import signal
import tempfile
import time

from worker_trace_pair import NODES, REMOTE, counters, sample

INPUTS = ("system", "microphone")


def check_period(records, graph, lower, upper, expected):
    """Reject reused node names and check the actual driver at every sampled cycle."""
    periods = []
    for item in records:
        if item.get("type") == "clock" and lower <= item["nsec"] <= upper:
            if item["id"] != graph["Dummy-Driver"][0] or item["rate"] != "1/48000":
                raise ValueError("different playback driver or rate")
            if not periods or item["duration"] != periods[-1]:
                periods.append(item["duration"])
        if item.get("type") == "follower" and item["name"] in NODES:
            if item["id"] != graph[item["name"]][0]:
                raise ValueError("capture follower changed during Lite save")
    if periods != expected:
        raise ValueError("driver periods disagree with saved packet lengths")


def check_totals(text, take, sizes):
    from audio_gaps import shared_gap, shared_loss_totals

    frames = take["decoded"]["pictures"]*1600
    missing, holes = {}, []
    for name, saved in zip(INPUTS, take["lengths"], strict=True):
        raw = sizes[name]
        if (raw["packets"], raw["raw"]) != (saved["packets"], saved["raw_frames"]):
            raise ValueError("trace belongs to a different Lite save")
        counts, = re.findall(rf"^{name} missing frames: expired (\d+), holes (\d+), underrun (\d+)$", text, re.M)
        missing[name] = sum(map(int, counts))
        holes.append(int(counts[1]))
    shared, = re.findall(r"^Both inputs missing: (\d+) stereo frames$", text, re.M)
    both = int(shared)
    totals = shared_loss_totals(text, both, shared_gap(text, both, frames), missing=missing)
    if both and not totals:
        raise ValueError("incomplete shared mixer evidence")
    holes.append(totals["holes"]["holes"] if totals else 0)
    if holes != take["holes"]:
        raise ValueError("trace and saved buffer holes disagree")
    return frames


def review_take(text, take, graph, records, points, paired, changes, expected):
    from clock_rejections import correlate
    from full_hd_capture import input_sizes
    from full_hd_cycles import summarize
    from full_hd_schedule import attach
    from lite_input_returns import verify
    from lite_player_route import observe

    lower, upper = points[0][1], points[-1][0]
    check_period(records, graph, lower, upper, expected)
    ticks = counters(records, lower, upper)
    if ticks["span_ns"] < 2_500_000_000:
        raise ValueError("short Lite profiler window")
    sizes = input_sizes(text)
    frames = check_totals(text, take, sizes)
    worker = dict(cycles=ticks["cycles"], xruns=[ticks[k] for k in INPUTS])
    tracks = summarize(text, records, worker, lower, upper, frames, graph["Dummy-Driver"][0])
    result = dict(worker=worker, cycles=tracks, input_sizes=sizes,
                  rejections=correlate(text, sizes, tracks, records, lower, upper))
    result["recovered_wait"] = verify(text, frames)
    result["route"] = observe(text, records, graph, lower, upper, changes, tracks)
    attach(result, paired["timeline"], points, text)
    result["paired_workers"]["sampler"] = paired["sampler"]
    return result


class Trace:
    def __init__(self, start, env, daemon):
        self.start, self.env, self.daemon = start, env, daemon
        self.windows = []

    @contextmanager
    def __call__(self, graph, task):
        from lite_paired_schedule import observe

        # End well before reselection. A reused numeric node ID must not
        # cause the second save to inherit any of the first save's counters.
        with tempfile.TemporaryFile(mode="w+") as raw, task.open("rb", buffering=0) as handle:
            profiler = self.start(["pw-profiler", "-J", "-r", REMOTE], self.env, raw)
            time.sleep(.08)
            first = sample(handle)
            with observe(self.daemon, task, None) as paired:
                changes = []
                time.sleep(.04)
                yield lambda: changes.append(time.monotonic_ns())
                time.sleep(2.46)
            last = sample(handle)
            profiler.send_signal(signal.SIGINT)
            if profiler.wait(timeout=3):
                raise RuntimeError("Lite playback profiler exit")
            raw.seek(0)
            self.windows.append((graph, json.load(raw), (first, last), paired, changes))

    def review(self, text, row):
        parts = text.split("Lite length report end\n")
        if len(parts) != 3 or len(self.windows) != 2 or len(row["takes"]) != 2:
            raise ValueError("need two separate Lite capture windows")
        for take, part, window in zip(row["takes"], parts[:2], self.windows, strict=True):
            initial = row["lite_compare"]
            expected = [initial] if take["steady_requested"] else [initial, row["middle_period"], initial]
            take["trace"] = review_take(part, take, *window, expected)
