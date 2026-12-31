"""Process-wide CPU accounting across the two recording checkpoints."""
import os
from pathlib import Path
import time


def parse_stat(pid, data):
    # comm can include whitespace, newlines and either parenthesis.
    prefix, sep, rest = data.rpartition(b") ")
    fields = rest.split()
    if (not sep or not prefix.startswith(f"{pid} (".encode()) or len(fields) < 20
            or fields[0] in (b"Z", b"X", b"x")):
        raise ValueError("invalid or inactive process")
    user, system, started = (int(fields[i]) for i in (11, 12, 19))
    if min(user, system, started) < 0:
        raise ValueError("negative process counters")
    return pid, started, user, system


def snapshot(recorder, daemon):
    before = time.monotonic_ns()
    counters = []
    for child in (recorder, daemon):
        if child.poll() is not None:
            raise RuntimeError("measured process exited")
        counters.append(parse_stat(child.pid, Path(f"/proc/{child.pid}/stat").read_bytes()))
    return before, time.monotonic_ns(), counters


def measure(first, last):
    inner = last[0] - first[1]
    outer = last[1] - first[0]
    hz = os.sysconf("SC_CLK_TCK")
    if (hz <= 0 or inner <= 0 or first[1] < first[0] or last[1] < last[0]
            or first[2][0][0] == first[2][1][0]):
        raise ValueError("invalid process sampling interval or subjects")
    summary = dict(inner_ns=inner, outer_ns=outer, ticks_per_second=hz)
    for key, a, b in zip(("recorder", "audio_server"), first[2], last[2], strict=True):
        if a[:2] != b[:2] or b[2] < a[2] or b[3] < a[3]:
            raise ValueError("changed process or decreasing CPU counters")
        summary[key] = dict(user_ticks=b[2]-a[2], system_ticks=b[3]-a[3])
    return summary
