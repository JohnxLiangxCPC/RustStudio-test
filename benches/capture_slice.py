"""Compare normal scheduler slices on one disposable test recorder's audio worker."""
import os
from pathlib import Path
import re
import subprocess as sp


SHORT_NS = 500_000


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


def begin(recorder, worker, mode):
    """Only the private child is changed. Its thread exits when recording ends."""
    if mode not in ("inherited", "short"):
        raise ValueError("invalid capture slice comparison")
    identity, baseline = inspect(recorder, worker)
    if baseline <= SHORT_NS:
        raise ValueError("short slice would not reduce the default")
    target = baseline
    if mode == "short":
        target = SHORT_NS
        sp.run(["chrt", "--other", "--sched-runtime", str(target), "--pid", "0", worker.name],
               check=True, timeout=2)
    if inspect(recorder, worker) != (identity, target):
        raise ValueError("capture slice was not applied")
    return identity, dict(mode=mode, baseline_ns=baseline, active_ns=target)


def finish(recorder, worker, token):
    identity, result = token
    if inspect(recorder, worker) != (identity, result["active_ns"]):
        raise ValueError("capture slice or task changed during observation")
    return result
