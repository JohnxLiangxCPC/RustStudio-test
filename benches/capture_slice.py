"""Compare normal scheduler slices on one disposable test recorder's audio worker."""
import os
from pathlib import Path
import re
import subprocess as sp


SHORT_NS = 500_000
EXTERNAL_NS = {"short": SHORT_NS, "100us": 100_000}


def read_slice(text):
    values = re.findall(r"^se\.slice[ \t]*:[ \t]*([0-9]+)[ \t]*$", text, re.M)
    if len(values) != 1 or int(values[0]) <= 0:
        raise ValueError("missing or ambiguous normal scheduling slice")
    return int(values[0])


def inspect(recorder, worker):
    tid = int(worker.name)
    if (recorder.poll() is not None or worker.parent != Path(f"/proc/{recorder.pid}/task")
            or tid <= 0 or tid == recorder.pid or (worker/"comm").read_bytes().strip() != b"pipewire-audio"
            or os.sched_getscheduler(tid) != os.SCHED_OTHER or os.getpriority(os.PRIO_PROCESS, tid) != 0
            or os.sched_getaffinity(tid) != os.sched_getaffinity(0)):
        raise ValueError("unexpected capture task or scheduling policy")
    return worker.stat().st_ino, read_slice((worker/"sched").read_text())


def leader_slice(recorder):
    return read_slice(Path(f"/proc/{recorder.pid}/sched").read_text())


def begin(recorder, worker, mode):
    """Only the private child is changed. Its thread exits when recording ends."""
    if mode == "native":
        identity, actual = inspect(recorder, worker)
        leader = leader_slice(recorder)
        if actual != SHORT_NS or leader <= SHORT_NS:
            raise ValueError("expected only the capture worker to request the short slice")
        return identity, dict(mode=mode, leader_ns=leader, active_ns=actual)
    if mode != "inherited" and mode not in EXTERNAL_NS:
        raise ValueError("invalid capture slice comparison")
    identity, baseline = inspect(recorder, worker)
    if baseline <= SHORT_NS:
        raise ValueError("short slice would not reduce the default")
    target = EXTERNAL_NS.get(mode, baseline)
    if mode in EXTERNAL_NS:
        sp.run(["chrt", "--other", "--sched-runtime", str(target), "--pid", "0", worker.name],
               check=True, timeout=2)
    if inspect(recorder, worker) != (identity, target):
        raise ValueError("capture slice was not applied")
    return identity, dict(mode=mode, baseline_ns=baseline, active_ns=target)


def finish(recorder, worker, token):
    identity, result = token
    if inspect(recorder, worker) != (identity, result["active_ns"]):
        raise ValueError("capture slice or task changed during observation")
    if result["mode"] == "native" and leader_slice(recorder) != result["leader_ns"]:
        raise ValueError("recorder leader slice changed")
    return result
