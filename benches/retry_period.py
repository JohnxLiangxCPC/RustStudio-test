"""Check playback negotiation on an isolated server across the CLI retry picker."""
import argparse
import json
from pathlib import Path
import signal
import subprocess as sp
import tempfile
import time
import wave

from full_hd_lock import verify_locks, verify_playback
from full_hd_player import join, leave
from worker_trace_pair import NODES, REMOTE, stop


def evaluate(records, driver, intervals, locked, cancel):
    expected = ["first", "picker" if cancel else "retry", "released"]
    if list(intervals) != expected:
        raise ValueError("missing retry clock observation")
    frames = [512 if locked else 128, 128 if cancel or locked else 512, 512]
    previous = 0
    result = {}
    for phase, period in zip(expected, frames, strict=True):
        start, end = intervals[phase]
        if start <= previous or end <= start:
            raise ValueError("overlapping retry observations")
        result[phase] = verify_playback(records, driver, start, end, period)
        previous = end
    return result


class RetryPeriod:
    def __init__(self, stack, root, audio, run, nodes, link, locked):
        self.env, self.run, self.nodes, self.link = audio, run, nodes, link
        self.stack, self.root, self.locked = stack, root, locked
        self.driver = nodes(audio)["Dummy-Driver"]
        self.raw = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
        self.profiler = sp.Popen(["pw-profiler", "-J", "-r", REMOTE], cwd=root, env=audio,
                                 stdout=self.raw, stderr=sp.DEVNULL)
        stack.callback(stop, self.profiler)
        self.silence = root / "short.wav"
        with wave.open(str(self.silence), "wb") as out:
            out.setparams((2, 2, 48000, 0, "NONE", ""))
            out.writeframes(bytes(48000 * 4 * 15))
        self.intervals = {}
        self.owners = {}

    def play(self, frames):
        def start(args, env, **options):
            proc = sp.Popen(args, env=env, cwd=self.root, stdout=sp.DEVNULL, **options)
            self.stack.callback(stop, proc)
            return proc
        return join(start, self.run, self.nodes, self.link, self.env, self.env, self.silence, frames)

    def sample(self, phase):
        time.sleep(.2)
        begin = time.monotonic_ns()
        time.sleep(.5)
        self.intervals[phase] = (begin, time.monotonic_ns())
        active = phase in ("first", "retry")
        objects = json.loads(self.run(self.env, "pw-dump"))
        self.owners[phase] = verify_locks(objects, self.locked and active)
        graph = self.nodes(self.env)
        if graph["Dummy-Driver"] != self.driver or set(NODES).intersection(graph) != (set(NODES) if active else set()):
            raise ValueError("unexpected audio graph during retry")
        if active:
            serials = [graph[n][1] for n in NODES]
            if phase == "first":
                self.original = serials
            elif set(serials).intersection(self.original):
                raise ValueError("old capture node survived retry")

    def first(self):
        self.short = self.play(128)
        self.sample("first")

    def second(self, proc, cancel):
        if cancel:
            self.sample("picker")
            leave(self.short, proc, self.nodes, self.env)
        else:
            # Let the replacement activate with the short player still present.
            time.sleep(.2)
            leave(self.short, proc, self.nodes, self.env)
            self.sample("retry")

    def finish(self, player, cancel):
        other = self.play(512)
        self.sample("released")
        leave(other, player, self.nodes, self.env)
        self.profiler.send_signal(signal.SIGINT)
        if self.profiler.wait(timeout=5):
            raise RuntimeError("retry period profiler failed")
        self.raw.seek(0)
        records = json.load(self.raw)
        clocks = evaluate(records, self.driver[0], self.intervals, self.locked, cancel)
        return dict(owners=self.owners, clocks=clocks)


if __name__ == "__main__":
    from pipewire_retry_recording import trial
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    args = parser.parse_args()
    failed = False
    for cancel in (True, False):
        for locked in (False, True):
            row = dict(fps=30, cancel_retry=cancel, retry_lock=locked, relink=False, traced=False)
            try:
                trial(args.cli.resolve(strict=True), args.portal.resolve(strict=True), 30, row)
            except Exception as error:
                failed = True
                row["error"] = type(error).__name__
                row["reason"] = str(error)[:160]
            print(json.dumps({k: row[k] for k in ("fps", "retry_lock", "cancel_retry", "stage", "error",
                              "reason", "submitted", "remaining", "saved", "retry_frames", "budget",
                              "periods", "unchanged") if k in row}), flush=True)
    raise SystemExit(int(failed))
