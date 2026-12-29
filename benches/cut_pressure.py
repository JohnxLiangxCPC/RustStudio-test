"""Run matched MP4 interruptions with optional synthetic H.264 pressure."""
import argparse
from contextlib import ExitStack
import os
import sys
from pathlib import Path
import subprocess as sp
import tempfile
from uuid import uuid4

from pipewire_pin_retry import trial
from worker_trace_pair import ProfileBreak, frame_count, group_delta, group_sample, stop, wait_for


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


class Load:
    def __init__(self, stack, index, shared, quantum, *, unpinned=False):
        self.quantum = quantum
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
                self.encoder = None
                return
            prefix = []
        else:
            capture, external = cpus[index], cpus[index if shared else 1 - index]
            self.capture, self.external = {capture}, {external}
            self.placement = f"cpus={capture}/{external}"
            prefix = ["taskset", "-c", str(external)]
        self.progress = stack.enter_context(tempfile.TemporaryFile())
        self.encoder = sp.Popen([
            *prefix, "ffmpeg", "-nostdin", "-loglevel", "error",
            "-nostats", "-stats_period", "0.1", "-progress", "pipe:1", "-re",
            "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30",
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


def record_case(binary, quantum, case, *, unpinned=False):
    rate, policy, edited, queued, shared, index = case
    mode = "queued-mp4" if queued else "interrupted-mp4"
    with ExitStack() as stack:
        load = Load(stack, index, shared, quantum, unpinned=unpinned)
        row, metrics, jumps = trial(
            binary, policy, mode, rate=rate, edited=edited, profile_cuts=True, load=load)
        check_count(rate, policy, queued, row, metrics)
        metrics += " first=" + first_jumps(jumps, metrics, policy)
        if quantum is not None:
            metrics += f" quantum={quantum}"
        tag = "UNPINNED" if unpinned else "MATCH"
        return f"{tag} {rate} {policy} {edited} {int(queued)} {int(shared)} {load.summary} {metrics}"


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


def blocks(quantum, unpinned):
    plan = list(cases())
    for i in range(0, len(plan), 4):
        # Alternate which period runs first for each rate/event/edit block.
        order = (128, 256) if i % 8 == 0 else (256, 128)
        periods = order if unpinned else (quantum,)
        for period in periods:
            yield period, plan[i:i+4]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    placement = parser.add_mutually_exclusive_group()
    placement.add_argument("--unpinned", action="store_true",
                           help="compare no load and extra x264 at 128 and 256 frames without pinning")
    placement.add_argument("--quantum", type=int, choices=(128, 256, 512),
                           help="set and verify the private graph period in 48 kHz frames")
    parser.add_argument("--profile-retries", type=int, choices=(0, 1, 2), default=0,
                        help="repeat a whole quartet after a discontinuous profiler clock")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    batch = uuid4().hex if args.unpinned else None
    for i, (quantum, block) in enumerate(blocks(args.quantum, args.unpinned)):
        def run(case):
            return record_case(binary, quantum, case, unpinned=args.unpinned)

        group = matched_block(block, run, args.profile_retries, sys.stderr)
        for j, result in enumerate(group):
            if batch:
                result += f" batch={batch} index={4*i+j}"
            print(result, flush=True)
