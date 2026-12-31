"""Compare Linux recorder deadlines with an independent, unpinned software encoder."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path

from cut_pressure import Load
from daemon_schedule import worker
from native_priority import compact
from pipewire_retry_recording import trial
from worker_trace_pair import check_encoder_nice, frame_count, group_delta, group_sample, stop


def plans():
    for fps in (30, 60):
        order = (None, 0, 10) if fps == 30 else (10, 0, None)
        for i, nice in enumerate(order + order[::-1], 1):
            yield dict(fps=fps, number=i, external_nice=nice, worker_nice=0, period=256, nice=0)


class Competition:
    def __init__(self, stack, nice):
        if nice is not None and (type(nice) is not int or nice not in (0, 10)):
            raise ValueError("invalid external nice")
        self.load = Load(stack, None, nice is not None, 256, unpinned=True, encoder_nice=nice)
        self.samples = []

    def checkpoint(self, task, server):
        """Read only. The test portal launches the actual recorder as a descendant."""
        load = self.load
        if server.poll() is not None:
            raise ValueError("audio server exited")
        daemon, born = worker(server.pid)
        tids = [0, int(task.parents[2].name), int(task.parent.name), int(daemon.name)]
        if load.encoder is not None:
            check_encoder_nice(load.encoder, load.handles, load.encoder_nice)
            tids.extend(int(t.name) for t in load.handles)
        if any(os.sched_getaffinity(t) != load.allowed for t in tids):
            raise ValueError("inherited placement changed")
        identity = (task, daemon, born)
        if self.samples and self.samples[0][0] != identity:
            raise ValueError("worker changed during native recording")
        counters = group_sample(load.tasks, load.handles) if load.encoder is not None else None
        frames = frame_count(load.progress) if load.encoder is not None else 0
        self.samples.append((identity, counters, frames))

    def finish(self):
        if len(self.samples) != 2:
            raise ValueError("expected two in-recording observations")
        load = self.load
        result = dict(allowed_cpus=len(load.allowed), frames=0)
        if load.encoder is not None:
            check_encoder_nice(load.encoder, load.handles, load.encoder_nice)
            (_, first, a), (_, last, b) = self.samples
            delta = group_delta(first, last)
            if b <= a or delta["cpu_ns"] <= 0:
                raise ValueError("no progress during native capture")
            result.update(delta, frames=b-a)
            stop(load.encoder)
        return result


def run(cli, portal, plan):
    row = dict(plan, stage="start")
    with ExitStack() as stack:
        external = Competition(stack, row["external_nice"])
        trial(cli, portal, row["fps"], row, profile=True, standalone=True,
              native_priority=(row["nice"], row["period"]), external=external)
    verified = compact(row)
    metrics = {k: verified[k] for k in (
        "stage", "verified_pictures", "repeats", "over", "peak_ms", "slowest", "over_budget",
        "residence", "p95_ms", "system", "microphone", "both", "any_missing", "xruns",
        "weak", "capture_wait_ns", "measured_ns", "encoder_wait_ns")}
    return dict(plan, **metrics, load=row["load"], pictures=row["standalone"]["pictures"],
                segments=row["standalone"]["segments"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    args = parser.parse_args()
    for plan in plans():
        print(json.dumps(run(args.cli.resolve(), args.portal.resolve(), plan), allow_nan=False), flush=True)
