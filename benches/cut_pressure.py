"""Run matched MP4 interruptions with an independent, CPU-pinned synthetic H.264 load."""
import argparse
from contextlib import ExitStack
import os
import sys
from pathlib import Path
import subprocess as sp
import tempfile

from pipewire_pin_retry import trial
from worker_trace_pair import ProfileBreak, check_encoder_nice, frame_count, group_delta, group_sample, stop, wait_for


def cases():
    """Swap queue and CPU order across blocks, keeping each quartet on one capture CPU."""
    for i, (rate, policy) in enumerate(((30, "hide"), (60, "destroy"),
                                        (60, "hide"), (30, "destroy"))):
        for edited in (0, 1):
            block = [(False, False), (True, False), (True, True), (False, True)]
            if (i + edited) % 2:
                block.reverse()
            if i >= 2:
                block = [(not queued, shared) for queued, shared in block]
            for queued, shared in block:
                yield rate, policy, edited, queued, shared, (i + edited) % 2


def encoder_source(fps):
    if type(fps) is not int or fps not in (25, 30):
        raise ValueError("expected 25 or 30 fps for the extra encoder")
    return f"testsrc2=size=1920x1080:rate={fps}"


def priority_prefix(target, *, batch=False):
    """Start FFmpeg at the requested nice value before it creates its threads."""
    if type(batch) is not bool or batch and target != 0:
        raise ValueError("batch trial needs unchanged nice")
    if target is None:
        return []
    if (type(target) is not int or target not in (0, 10, 19)
            or os.getpriority(os.PRIO_PROCESS, 0) != 0 or os.sched_getscheduler(0) != os.SCHED_OTHER):
        raise ValueError("invalid encoder priority comparison")
    return ["chrt", "--batch", "0"] if batch else ["nice", "-n", str(target)]


class Load:
    def __init__(self, stack, index, shared, quantum, *, unpinned=False, encoder_fps=30, encoder_nice=None,
                 encoder_batch=False):
        self.quantum = quantum
        self.encoder_nice = encoder_nice
        self.encoder_batch = encoder_batch
        self.allowed = os.sched_getaffinity(0)
        cpus = sorted(self.allowed)
        if len(cpus) < 2:
            raise ValueError("two allowed CPUs required")
        self.unpinned = unpinned
        if unpinned:
            # In the free scheduling matrix the second flag instead switches
            # external load off/on. Never restrict the inherited CPU mask.
            self.capture = self.external = self.allowed
            self.placement = f"allowed={len(cpus)}"
            if not shared:
                if encoder_nice is not None or encoder_batch:
                    raise ValueError("priority comparison requires an encoder")
                self.encoder = None
                return
            prefix = []
        else:
            capture, external = cpus[index], cpus[index if shared else 1 - index]
            self.capture, self.external = {capture}, {external}
            self.placement = f"cpus={capture}/{external}"
            prefix = ["taskset", "-c", str(external)]
        launch = priority_prefix(encoder_nice, batch=encoder_batch)
        self.progress = stack.enter_context(tempfile.TemporaryFile())
        self.encoder = sp.Popen([
            *prefix, *launch, "ffmpeg", "-nostdin", "-loglevel", "error",
            "-nostats", "-stats_period", "0.1", "-progress", "pipe:1", "-re",
            "-f", "lavfi", "-i", encoder_source(encoder_fps),
            "-an", "-c:v", "libx264", "-preset", "veryfast", "-threads", "2",
            "-bf", "0", "-g", "60", "-tune", "zerolatency", "-f", "null", "-",
        ], stdout=self.progress)
        stack.callback(stop, self.encoder)
        wait_for(self.encoder, lambda: frame_count(self.progress) >= 6)
        self.tasks = Path("/proc") / str(self.encoder.pid) / "task"
        self.handles = {t: stack.enter_context((t / "schedstat").open("rb"))
                        for t in self.tasks.iterdir()}

    def check(self, cli, worker):
        if (cli.poll() is not None or worker != self.worker
                or worker.parent != Path(f"/proc/{cli.pid}/task")
                or int(worker.name) == cli.pid
                or os.sched_getaffinity(int(worker.name)) != self.capture
                or os.sched_getaffinity(cli.pid) != self.allowed
                or os.sched_getaffinity(0) != self.allowed):
            raise ValueError("capture worker placement changed")
        if self.encoder is not None and (
                self.encoder.poll() is not None
                or any(os.sched_getaffinity(int(t.name)) != self.external for t in self.handles)):
            raise ValueError("capture worker or external encoder placement changed")
        if self.encoder_nice is not None:
            for tid in (0, cli.pid, int(worker.name)):
                if os.getpriority(os.PRIO_PROCESS, tid) != 0 or os.sched_getscheduler(tid) != os.SCHED_OTHER:
                    raise ValueError("controller or recorder priority changed")
            check_encoder_nice(self.encoder, self.handles, self.encoder_nice, batch=self.encoder_batch)

    def begin(self, cli, worker):
        if (worker.parent != Path(f"/proc/{cli.pid}/task") or int(worker.name) == cli.pid
                or (worker / "comm").read_bytes().strip() != b"pipewire-audio"
                or os.sched_getaffinity(int(worker.name)) != os.sched_getaffinity(0)):
            raise ValueError("unexpected initial capture worker")
        self.worker = worker
        if not self.unpinned:
            os.sched_setaffinity(int(worker.name), self.capture)
        self.check(cli, worker)
        if self.encoder is None:
            return
        self.initial = group_sample(self.tasks, self.handles)
        self.frames = frame_count(self.progress)

    def end(self, cli, worker):
        self.check(cli, worker)
        if self.encoder is None:
            self.summary = f"{self.placement} encoded=0 load_us=0"
            return
        frames = frame_count(self.progress) - self.frames
        totals = group_delta(self.initial, group_sample(self.tasks, self.handles))
        if frames <= 0 or totals["cpu_ns"] <= 0:
            raise ValueError("external encoder did not advance")
        if self.encoder_nice is not None:
            self.priority = dict(encoder_nice=self.encoder_nice, capture_nice=0, frames=frames, **totals)
            self.priority["encoder_policy"] = "batch" if self.encoder_batch else "other"
        self.summary = (f"{self.placement} encoded={frames} "
                        f"load_us={totals['cpu_ns']//1000}")


def check_count(rate, policy, queued, row, metrics):
    cuts = 1 if policy == "hide" else 2
    slots = rate * cuts + 6
    expected = dict(submitted=slots, queued=12 if queued else 0,
                    before=cuts-int(queued), files=cuts, mix=slots*(48000//rate))
    for key, value in expected.items():
        fields = [s for s in (row+" "+metrics).split() if s.startswith(key+"=")]
        if fields != [f"{key}={value}"]:
            raise ValueError(f"unexpected {key} in matched recording")


def first_jumps(rows, metrics, policy):
    """Split each first raw jump at mix start, confirmed video end and mix end."""
    counts, = [s[6:] for s in metrics.split() if s.startswith("jumps=")]
    system, mic = map(int, counts.split("/"))
    length, = [int(s[4:]) for s in metrics.split() if s.startswith("mix=")]
    # One VisualOn lead-in precedes the captured portion of the published video.
    saved = (48000 if policy == "hide" else 96000) - 1600
    if min(system, mic) < 0 or length <= saved:
        raise ValueError("unexpected jump counts or mix duration")
    spans = {}
    for row in rows:
        tag, side, start, end = row.split()
        start, end = int(start), int(end)
        if tag != "JUMP" or side not in ("0", "1") or side in spans or end-start <= 96:
            raise ValueError("invalid first jump")
        edges = [start, *(min(end, max(start, t)) for t in (0, saved, length)), end]
        spans[side] = [b-a for a, b in zip(edges, edges[1:])]
    if spans.keys() != {str(i) for i, n in enumerate((system, mic)) if n}:
        raise ValueError("missing or extra jump")
    return "/".join(str(n) for side in ("0", "1") for n in spans.get(side, (0,)*4))


def record_case(binary, quantum, case):
    rate, policy, edited, queued, shared, index = case
    mode = "queued-mp4" if queued else "interrupted-mp4"
    with ExitStack() as stack:
        load = Load(stack, index, shared, quantum)
        row, metrics, jumps = trial(
            binary, policy, mode, rate=rate, edited=edited, profile_cuts=True, load=load)
        check_count(rate, policy, queued, row, metrics)
        metrics += " first=" + first_jumps(jumps, metrics, policy)
        if quantum is not None:
            metrics += f" quantum={quantum}"
        return f"MATCH {rate} {policy} {edited} {int(queued)} {int(shared)} {load.summary} {metrics}"


def matched_block(block, run, retries, log):
    """Publish only complete quartets. Preserve rejected observations separately."""
    for attempt in range(retries + 1):
        lines = []
        try:
            for case in block:
                lines.append(run(case))
        except ProfileBreak as error:
            rate, event, edit, full, shared, _ = case
            print(f"REJECT {rate} {event} {edit} {int(full)} {int(shared)} attempt={attempt+1} "
                  f"discarded={len(lines)} delta_ns={error.after-error.before} step={error.step}",
                  file=log, flush=True)
            for line in lines:
                print(f"DISCARD {line}", file=log, flush=True)
            if attempt == retries:
                raise
        else:
            return lines


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--quantum", type=int, choices=(128, 256, 512),
                        help="set and verify the private graph period in 48 kHz frames")
    parser.add_argument("--profile-retries", type=int, choices=(0, 1, 2), default=0,
                        help="repeat a whole quartet after a discontinuous profiler clock")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    plan = list(cases())
    for i in range(0, len(plan), 4):
        group = matched_block(plan[i:i+4], lambda case: record_case(binary, args.quantum, case),
                              args.profile_retries, sys.stderr)
        for result in group:
            print(result, flush=True)
