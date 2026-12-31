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


class AmbiguousDriverRepeat(ValueError):
    """Retain only relative positions and measured input changes on the rejected edge."""

    def __init__(self, ticks, index, first):
        from probe_drivers import NODES

        super().__init__("ambiguous driver repeat at or beyond capture or across a sequence gap")
        left, right = ticks[index-1:index+1]
        boundary = min(first)
        phase = "startup" if index < boundary else "join" if index == boundary else "capture"
        followers = {}
        for key, name in zip(("system", "microphone"), NODES, strict=True):
            a, b = left["inputs"].get(name), right["inputs"].get(name)
            followers[key] = dict(previous=a is not None, current=b is not None,
                                  xruns=b-a if a is not None and b is not None else None)
        self.detail = dict(phase=phase, cycle=index, first_input_cycles=first,
                           sequence_delta=right["sequence"]-left["sequence"], followers=followers)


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
        return daemon

    @staticmethod
    def profile_start(records, graph, start, end):
        """Account for every startup cycle before the first visible capture input."""
        from probe_drivers import NODES, verify

        options = dict(separate="shared", switch=True)
        profiles = verify(records, start, end, graph, options, sequence=True, repeated=True)
        # Both capture followers must have been verified on the same driver.
        ticks = profiles["system"]
        if any(p["quanta"] != [256] for p in options["drivers"].values()):
            raise ValueError("unexpected external load driver period")
        first = [next(i for i, tick in enumerate(ticks) if node in tick["inputs"]) for node in NODES]
        boundary = min(first)
        repeats = []
        for i in range(1, len(ticks)):
            left, right = ticks[i-1], ticks[i]
            if left["stamp"] == right["stamp"]:
                if i >= boundary or right["sequence"] != left["sequence"] + 1:
                    raise AmbiguousDriverRepeat(ticks, i, first)
                repeats.append(i)
        # The existing strict recording analysis starts with the *earlier*
        # input. Do not discard a single-input interval at a staggered start.
        stamp = ticks[boundary]["stamp"]
        return stamp, dict(cycles=boundary, repeated=repeats, start_offset_ns=stamp-start,
                           first_input_cycles=first)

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


def restart_report(take):
    """Compare unedited MP4 cuts against the same AAC packets decoded continuously."""
    from recording_content import SHORT

    history = take["history"]
    if set(history) != set(range(4)) or history[0]["weak_positions"] != take["weak_positions"]:
        raise ValueError("incomplete or mismatched restart evidence")
    length = take["windows"] * SHORT
    cuts = history[0]["cuts"]
    grid = [(c["file"], c["start"], c["frames"]) for c in cuts]
    if not grid or len(grid) != take["segments"] - 1:
        raise ValueError("missing MP4 cut")
    end = length
    for i in reversed(range(len(grid))):
        file, start, frames = grid[i]
        if file != i + 2 or start <= 0 or frames <= 0 or start + frames != end:
            raise ValueError("invalid restart timeline")
        end = start
    peaks = []
    windows = {}
    for depth in range(4):
        data = history[depth]
        if [(c["file"], c["start"], c["frames"]) for c in data["cuts"]] != grid:
            raise ValueError("history shifted presentation")
        peaks.append([[c["first_peak"], c["rest_peak"]] for c in data["cuts"]])
        for w in data["weak_positions"]:
            start = w["start"]
            fields = {k: w[k] for k in ("start", "restart_frames", "shared_frames", "continuous")}
            if (not 0 <= start <= length - SHORT or start % SHORT
                    or not 0 <= w["shared_frames"] <= SHORT or not 0 <= w["restart_frames"] <= SHORT):
                raise ValueError("invalid tone window")
            entry = windows.setdefault(start, dict(fields, replay=[None] * 4))
            if (any(entry[k] != v for k, v in fields.items())
                    or entry["replay"][depth] is not None):
                raise ValueError("inconsistent tone window")
            entry["replay"][depth] = w["independent"]
    for w in windows.values():
        if w["continuous"] and None in w["replay"]:
            raise ValueError("missing continuous tone window")
        w["replay"] = [labels or [] for labels in w["replay"]]
    return dict(cut_starts=[g[1] for g in grid], peak_errors=peaks,
                weak_windows=[windows[i] for i in sorted(windows)])


def run(cli, portal, plan):
    row = dict(plan, stage="start")
    with ExitStack() as stack:
        external = Competition(stack, row["external_nice"])
        trial(cli, portal, row["fps"], row, profile=True, standalone=True,
              native_priority=(row["nice"], row["period"]), external=external)
    if plan.get("sync_timeout"):
        return dict(plan, stage=row["stage"], load=row["load"], **row["prefix"])
    if any("thread" not in phase for phase in row["syncs"].values()):
        raise ValueError("missing MP4 sync thread trace")
    verified = compact(row)
    metrics = {k: verified[k] for k in (
        "stage", "verified_pictures", "repeats", "over", "peak_ms", "slowest", "over_budget",
        "residence", "p95_ms", "system", "microphone", "both", "any_missing", "xruns",
        "weak", "capture_wait_ns", "measured_ns", "encoder_wait_ns")}
    if plan.get("sync_pressure"):
        metrics["queue_recovery"] = row["queue_recovery"]
    return dict(plan, **metrics, load=row["load"], startup=row["profile_startup"],
                rotation=row["rotation"], syncs=row["syncs"],
                finalization=verified["finalization"], pictures=row["standalone"]["pictures"],
                segments=row["standalone"]["segments"], aac=restart_report(row["standalone"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    args = parser.parse_args()
    for plan in plans():
        print(json.dumps(run(args.cli.resolve(), args.portal.resolve(), plan), allow_nan=False), flush=True)
