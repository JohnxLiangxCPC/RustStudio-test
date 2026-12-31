"""Observe continuous Linux Lite previews without stopping the recorder or audio server."""
from bisect import bisect_left, bisect_right
import json
import re
import signal
import subprocess
import tempfile
import time

from daemon_schedule import worker
from worker_trace_pair import NODES, REMOTE, sample, stop


ROLES = dict(system=NODES[0], mic=NODES[1], monitor="test-output", source="tone-mic", playback="pw-play")


def value(n):
    if type(n) is not int or n < 0:
        raise ValueError("invalid profiler counter")
    return n


def timeline(records, graph, start, end, period, *, extra=None):
    """Match only the selected graph and window. Keep repeated stamps in profile order."""
    roles = ROLES if extra is None else ROLES | {"background": extra}
    ticks = []
    count = active = driver = None
    for item in records:
        kind = item.get("type")
        if kind == "info":
            count = value(item["count"])
            active = None
        elif kind == "clock":
            stamp = value(item["nsec"])
            active = None
            if start <= stamp <= end:
                if driver is None:
                    driver = value(item["id"])
                if (value(item["id"]) != driver or item["rate"] != "1/48000"
                        or value(item["duration"]) != period or count is None):
                    raise ValueError("unexpected preview clock")
                if ticks and (count != ticks[-1][1] + 1 or stamp < ticks[-1][0]):
                    raise ValueError("incomplete or reversed preview clock")
                active = {}
                ticks.append((stamp, count, active))
            count = None
        elif kind == "follower" and active is not None and item["name"] in roles.values():
            name = item["name"]
            if name in active or value(item["id"]) != graph[name][0]:
                raise ValueError("unexpected preview follower")
            active[name] = value(item["xrun_count"])
    if len(ticks) < 2:
        raise ValueError("missing preview cycles")
    streams = {}
    for role, name in roles.items():
        series = [(t, t, (v[name],)) for t, _, v in ticks if name in v]
        if len(series) != len(ticks):
            if name in NODES or name == extra:
                raise ValueError("incomplete input counter")
            streams[role] = None
        else:
            streams[role] = series
    return streams, len(ticks), sum(a[0] == b[0] for a, b in zip(ticks, ticks[1:]))


class Series:
    """Bounds on monotonic counter changes, including uncertainty at both endpoints."""

    def __init__(self, samples):
        self.start, self.end, self.values = zip(*samples, strict=True)
        if (any(not 0 <= a <= b for a, b, _ in samples)
                or any(b > c for b, c in zip(self.end, self.start[1:]))
                or any(value(x) > value(y) for a, b in zip(self.values, self.values[1:])
                       for x, y in zip(a, b, strict=True))):
            raise ValueError("non-monotonic counter series")

    def bounds(self, left, right, field=0):
        # Count all equal timestamps at either boundary in the outer bound only.
        before = bisect_left(self.end, left[0]) - 1
        after = bisect_right(self.start, right[1])
        if before < 0 or after == len(self.start):
            raise ValueError("measurement outside observed counters")
        first = bisect_right(self.start, left[1])
        last = bisect_left(self.end, right[0]) - 1
        lo = self.values[last][field] - self.values[first][field] if first < last else 0
        return [lo, self.values[after][field] - self.values[before][field]]


def readings(text):
    matches = re.findall(r"^Preview watch (\d+) (\d+) (\d+) (\d+) (\d+) (\d+) (\d+)$", text, re.M)
    if [r[0] for r in matches] != ["1"] * 121 + ["2"] * 121:
        raise ValueError("missing preview observation")
    parsed = [tuple(map(int, row[1:])) for row in matches]
    if (any(r[0] > r[1] for r in parsed)
            or any(a[1] >= b[0] for a, b in zip(parsed, parsed[1:]))):
        raise ValueError("invalid observation time")
    return parsed[:121], parsed[121:]


def analyze(rows, period, graph, records, points, *, extra=None):
    first, last = rows[0], rows[-1]
    if (any(row[2:4] != (period, period) for row in rows)
            or any(a[i] > b[i] for a, b in zip(rows, rows[1:]) for i in (4, 5))):
        raise ValueError("packet length changed or missing count decreased")
    streams, cycles, repeated = timeline(records, graph, first[0] - 60_000_000, last[1] + 60_000_000,
                                         period, extra=extra)
    background = Series(streams.pop("background")) if extra is not None else None
    sources = {k: Series(v) if v is not None else None for k, v in streams.items()}
    workers = {k: Series(v) for k, v in points.items()}

    def window(a, b):
        return dict(missing=[b[4] - a[4], b[5] - a[5]],
                    xruns={k: v.bounds(a, b) if v else None for k, v in sources.items()},
                    runnable_wait_ns={k: v.bounds(a, b, 1) for k, v in workers.items()})

    report = window(first, last)
    report.update(period=period, elapsed_ns=last[0] - first[0], initial_missing=list(first[4:]),
                  last_missing=list(last[4:]), readings=len(rows), cycles_with_margin=cycles,
                  repeated_stamps=repeated, samples=len(points["capture"]),
                  runtime_ns={k: v.bounds(first, last, 0) for k, v in workers.items()})
    if background is not None:
        report["background_xruns"] = background.bounds(first, last)
    # Keep all windows for comparison with intervals that had no new missing frames.
    report["intervals"] = [dict(end_ns=b[0] - first[0], **window(a, b)) for a, b in zip(rows, rows[1:])]
    return report


class Watch:
    def __init__(self, markers, audio, daemon):
        self.markers, self.audio, self.daemon = markers, audio, daemon
        self.trials = []
        self.extra_period = None
        (markers / "watch").touch(exist_ok=False)

    def checkpoint(self, task):
        """Optional workload checks just outside each continuous observation."""

    def measure(self, attempt, graph, task, proc):
        service, born = worker(self.daemon.pid)
        deadline = time.monotonic() + 7
        points = dict(capture=[], server=[])
        with tempfile.TemporaryFile() as raw:
            profiler = subprocess.Popen(["pw-profiler", "-J", "-r", REMOTE], env=self.audio,
                                        stdout=raw, stderr=subprocess.DEVNULL)
            try:
                time.sleep(.25)
                done = self.markers / f"sampled-{attempt}"
                with task.open("rb", buffering=0) as capture, (service / "schedstat").open("rb", buffering=0) as server:
                    ready = time.monotonic() + .1
                    while not done.is_file():
                        if time.monotonic() > deadline or proc.poll() is not None or profiler.poll() is not None:
                            raise RuntimeError("preview sampler timed out or exited")
                        points["capture"].append(sample(capture))
                        points["server"].append(sample(server))
                        if ready is not None and time.monotonic() >= ready:
                            self.checkpoint(task)
                            (self.markers / f"resumed-{attempt}").touch(exist_ok=False)
                            ready = None
                        time.sleep(.002)
                self.checkpoint(task)
                if worker(self.daemon.pid) != (service, born):
                    raise ValueError("preview server worker changed")
                time.sleep(.18)
                profiler.send_signal(signal.SIGINT)
                if profiler.wait(timeout=2):
                    raise RuntimeError("profiler did not finish")
                (self.markers / f"release-{attempt}").touch(exist_ok=False)
                raw.seek(0)
                self.trials.append((graph, json.load(raw), points))
            finally:
                stop(profiler)

    def report(self, text, removed):
        from lite_preview_restart import EXTRA
        periods = (128, 512 if removed else 128)
        if self.extra_period is not None:
            if removed:
                raise ValueError("continuous player was removed")
            periods = (self.extra_period, self.extra_period)
        return [analyze(rows, period, *trial, extra=EXTRA if self.extra_period is not None else None)
                for rows, period, trial in zip(readings(text), periods, self.trials, strict=True)]
