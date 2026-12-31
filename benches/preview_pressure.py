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


class LoadedWatch(Watch):
    def __init__(self, markers, audio, daemon, row, stack, root):
        from probe_pressure import prepare

        super().__init__(markers, audio, daemon)
        config = settings(row["load_case"], row["preview_restart"])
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

    def report(self, text, removed):
        result = super().report(text, removed)
        for item, frames in zip(result, frame_deltas(self.frames), strict=True):
            item["encoder_progress"] = frames
        return result


def run(lite, portal, index):
    from pipewire_retry_recording import trial

    if type(index) is not int or not 1 <= index <= len(cases()):
        raise ValueError("invalid preview load case")
    row = dict(preview_restart=cases()[index - 1][0], observe_preview=True, load_case=index)
    trial(lite.resolve(strict=True), portal.resolve(strict=True), 30, row, profile=True)
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lite", type=Path)
    parser.add_argument("portal", type=Path)
    args = parser.parse_args()
    for index in range(1, len(cases()) + 1):
        print(json.dumps(run(args.lite, args.portal, index)), flush=True)
