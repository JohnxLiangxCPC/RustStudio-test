"""Run paired Linux preview restarts with a competing private software encoder."""
import argparse
import json
import os
from pathlib import Path

from daemon_schedule import worker
from preview_watch import Watch
from worker_trace_pair import check_encoder_nice, frame_count


def cases():
    block = [(False, 0), (True, 0), (True, 10), (False, 10)]
    return block + block[::-1]


def period_cases():
    """Keep the same extra player alive for both selections. Mirror on CPU slot one."""
    block = [(128, 0), (256, 0), (512, 0), (512, 10), (256, 10), (128, 10)]
    return block + block[::-1]


def period_settings(index, removed, period):
    if type(index) is not int or not 1 <= index <= len(period_cases()):
        raise ValueError("invalid period comparison case")
    expected, nice = period_cases()[index - 1]
    if removed is not False or type(period) is not int or period != expected:
        raise ValueError("wrong player for period comparison")
    return dict(mode="shared", attempt=index, worker_nice=0, encoder_nice=nice, placement_block_size=6)


def settings(index, removed):
    if type(index) is not int or not 1 <= index <= len(cases()):
        raise ValueError("invalid preview load case")
    expected, nice = cases()[index - 1]
    if removed is not expected:
        raise ValueError("wrong playback condition for load case")
    return dict(mode="shared", attempt=index, worker_nice=0, encoder_nice=nice, placement_block_size=4)


def frame_deltas(values):
    if (len(values) != 4 or any(type(n) is not int or n <= 0 for n in values)
            or not values[0] < values[1] <= values[2] < values[3]):
        raise ValueError("external encoder did not advance during both selections")
    return [values[1] - values[0], values[3] - values[2]]


class EncoderLoad:
    """Share only the private server worker and external encoder on one CPU."""

    def __init__(self, daemon, config, row, stack, root):
        from probe_pressure import prepare

        self.daemon = daemon
        self.load = prepare(config, stack, root)
        self.cpu = self.load[0][1]
        self.allowed = os.sched_getaffinity(0)
        self.server = worker(daemon.pid)
        self.tid = int(self.server[0].name)
        self.priority = config["encoder_nice"]
        self.frames = []
        row.update(server_slot=config["worker_slot"], encoder_slot=config["encoder_slot"],
                   encoder_nice=self.priority)
        if daemon.poll() is not None or os.sched_getaffinity(self.tid) != self.allowed:
            raise ValueError("unexpected initial private server placement")
        os.sched_setaffinity(self.tid, {self.cpu})
        stack.callback(self.restore)

    def restore(self):
        if self.daemon.poll() is None and worker(self.daemon.pid) == self.server:
            os.sched_setaffinity(self.tid, self.allowed)

    def checkpoint(self, task):
        from pipewire_retry_recording import pressure_placement

        if (self.daemon.poll() is not None or worker(self.daemon.pid) != self.server
                or os.sched_getaffinity(self.tid) != {self.cpu}
                or pressure_placement(task, self.load, pin=False) != self.allowed):
            raise ValueError("unexpected private worker placement")
        _, progress, encoder = self.load
        threads = list((Path("/proc") / str(encoder.pid) / "task").iterdir())
        check_encoder_nice(encoder, threads, self.priority)
        self.frames.append(frame_count(progress))


class LoadedWatch(Watch):
    def __init__(self, markers, audio, daemon, row, stack, root):
        super().__init__(markers, audio, daemon)
        if "extra_period" in row:
            config = period_settings(row["load_case"], row["preview_restart"], row["extra_period"])
            self.extra_period = row["extra_period"]
        else:
            config = settings(row["load_case"], row["preview_restart"])
        self.encoder = EncoderLoad(daemon, config, row, stack, root)

    def checkpoint(self, task):
        self.encoder.checkpoint(task)

    def report(self, text, removed):
        result = super().report(text, removed)
        for item, frames in zip(result, frame_deltas(self.encoder.frames), strict=True):
            item["encoder_progress"] = frames
        return result


def run(lite, portal, index, *, fixed_player=False):
    from pipewire_retry_recording import trial

    order = period_cases() if fixed_player else cases()
    if type(index) is not int or not 1 <= index <= len(order):
        raise ValueError("invalid preview load case")
    row = dict(preview_restart=False if fixed_player else order[index - 1][0], observe_preview=True, load_case=index)
    if fixed_player:
        row["extra_period"] = order[index - 1][0]
    trial(lite.resolve(strict=True), portal.resolve(strict=True), 30, row, profile=True)
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lite", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--fixed-player", action="store_true",
                        help="retain background playback at 128, 256 and 512 frames")
    args = parser.parse_args()
    order = period_cases() if args.fixed_player else cases()
    for index in range(1, len(order) + 1):
        print(json.dumps(run(args.lite, args.portal, index, fixed_player=args.fixed_player)), flush=True)
