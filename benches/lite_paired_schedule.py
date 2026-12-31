"""Paired thread counter readings for the private PipeWire clock experiment."""
from bisect import bisect_left, bisect_right
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from threading import Event
from time import thread_time_ns

from worker_trace_pair import sample


def placement(mode, encoder, allowed):
    """Return the private server CPU and relative slots, never expose the CPU IDs."""
    pair = sorted(allowed)[:2]
    if len(pair) != 2 or encoder not in pair or mode not in ("inherited", "shared", "separate"):
        raise ValueError("invalid server and encoder placement")
    slot = pair.index(encoder)
    server = {"inherited": None, "shared": slot, "separate": 1-slot}[mode]
    return (None if server is None else pair[server]), dict(encoder=slot, server=server)


def _observe(server, capture, stop, ready, delay_us):
    started = thread_time_ns()
    rows = []
    with server.open("rb", buffering=0) as a, capture.open("rb", buffering=0) as b:
        while True:
            start, _, left = sample(a)
            _, end, right = sample(b)
            rows.append((start, end, left, right))
            if len(rows) == 12:
                ready.set()
            if stop.wait(delay_us/1_000_000):
                break
    return rows, thread_time_ns()-started


@contextmanager
def observe(daemon, capture, cpu, *, delay_us=1000):
    """Watch only the single non-main thread of this trial's private child."""
    from daemon_schedule import worker

    if type(delay_us) is not int or delay_us not in (100, 1000):
        raise ValueError("invalid paired sample delay")
    if daemon.poll() is not None:
        raise ValueError("private audio server has exited")
    task, born = worker(daemon.pid)
    tid = int(task.name)
    original = os.sched_getaffinity(tid)
    if original != os.sched_getaffinity(0) or (cpu is not None and cpu not in original):
        raise ValueError("unexpected audio server affinity")
    stop, ready = Event(), Event()
    output = {}
    if cpu is not None:
        os.sched_setaffinity(tid, {cpu})
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_observe, task/"schedstat", capture, stop, ready, delay_us)
            try:
                if not ready.wait(1):
                    if future.done():
                        future.result()
                    raise ValueError("missing paired samples before observation")
                yield output
            finally:
                stop.set()
            rows, cost = future.result()
            output["timeline"] = Timeline(rows)
            output["sampler"] = dict(delay_us=delay_us, cpu_ns=cost)
        if worker(daemon.pid) != (task, born) or os.sched_getaffinity(tid) != (
                original if cpu is None else {cpu}):
            raise ValueError("audio server worker or placement changed")
    finally:
        if cpu is not None and daemon.poll() is None and worker(daemon.pid) == (task, born):
            os.sched_setaffinity(tid, original)


def wait_pair(bounds, period):
    """Compare each worker's runnable wait change to this input's period."""
    lower, upper = bounds["inner"], bounds["outer"]

    def label(key):
        if lower and lower[key][1]*48000 >= period*10**9:
            return "long"
        if upper and upper[key][1]*48000 < period*10**9:
            return "short"
        return "unknown"

    return label("server")+"_"+label("capture")


class Timeline:
    """Samples share a bracket, never a presumed simultaneous timestamp."""

    def __init__(self, rows):
        self.rows = rows
        if len(rows) < 2:
            raise ValueError("missing paired worker readings")
        prior = None
        for start, end, server, capture in rows:
            values = server+capture
            if (not 0 <= start <= end or len(server) != 3 or len(capture) != 3 or min(values) < 0
                    or prior and (start < prior[0] or any(a < b for a, b in zip(values, prior[1])))):
                raise ValueError("invalid or regressing paired readings")
            prior = end, values

    def delta(self, left, right):
        if not 0 <= left < right < len(self.rows):
            return None
        a, b = self.rows[left], self.rows[right]
        # Runtime, runnable wait, timeslices. Wait can be charged on resumption.
        # Never cap it to elapsed time or add it across overlapping packet gaps.
        return dict(span_ns=[b[0]-a[1], b[1]-a[0]], intervals=right-left,
                    server=[y-x for x, y in zip(a[2], b[2])],
                    capture=[y-x for x, y in zip(a[3], b[3])])

    def bounds(self, start, latest, earliest, end):
        """Bracket all endpoint choices, excluding reads straddling each boundary."""
        if not start <= latest < earliest <= end:
            raise ValueError("inconsistent scheduled clock boundaries")
        before = lambda t: bisect_right(self.rows, t, key=lambda r: r[1])-1
        after = lambda t: bisect_left(self.rows, t, key=lambda r: r[0])
        return dict(inner=self.delta(after(latest), before(earliest)),
                    outer=self.delta(before(start), after(end)))

    def summary(self, window):
        rows = self.rows
        a, b = window
        return dict(samples=len(rows), peak_read_ns=max(r[1]-r[0] for r in rows),
                    peak_step_ns=max(y[0]-x[0] for x, y in zip(rows, rows[1:])),
                    total=self.delta(0, len(rows)-1), control=self.bounds(a, a, b, b))

    def load_sample(self, interval):
        """Only whole paired readings inside the existing 18 s window."""
        a, b = interval
        first = bisect_left(self.rows, a, key=lambda r: r[0])
        last = bisect_right(self.rows, b, key=lambda r: r[1])-1
        result = self.delta(first, last)
        if result is None:
            raise ValueError("missing paired load sample")

        # Bin adjacent counter changes at fixed thresholds, even when the
        # actual quantum changes. A single charge may cover multiple waits.
        limits = [frames*10**9 for frames in (128, 256, 512)]
        result["wait_bins"] = {}
        for column, name in ((2, "server"), (3, "capture")):
            counts = [0]*5
            totals = [0]*5
            peak = 0
            for i in range(first, last):
                wait = self.rows[i+1][column][1]-self.rows[i][column][1]
                group = 1+bisect_right(limits, wait*48000) if wait else 0
                counts[group] += 1
                totals[group] += wait
                peak = max(peak, wait)
            result["wait_bins"][name] = dict(counts=counts, ns=totals, peak_ns=peak)
        return result

    def gaps(self, source, window, period, interval=None):
        """Classify counter increases per raw clock gap, without selecting a return."""
        rows = source["rows"] + source.get("tone_tail", {}).get("rows", [])
        counts = Counter()
        during = Counter()
        examples = []
        for i, row in enumerate(rows):
            clock = row.get("driver_clock")
            if clock is None:
                continue
            a, b = window
            start, end = clock["relative_ns"]
            latest, earliest = clock["core_ns"]
            bounds = self.bounds(a+start, a+latest, b+earliest, b+end)
            phase = "before" if b+end <= a else "after" if a+start >= b else "overlap"
            pair = wait_pair(bounds, period)
            counts[phase+"_"+pair] += 1
            if interval is not None and interval[0] <= a+start and b+end <= interval[1]:
                # Every candidate pair is contained, including repeated ticks.
                during[pair] += 1
            if len(examples) < 6:
                examples.append(dict(index=i, frames=row["frames"], phase=phase, pair=pair,
                                     clock=clock, **bounds))
        result = dict(counts=dict(counts), examples=examples, omitted=sum(counts.values())-len(examples))
        if interval is not None:
            result["during"] = dict(during)
        return result
