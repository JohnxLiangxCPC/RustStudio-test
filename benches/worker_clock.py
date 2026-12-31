"""Optional shared PipeWire worker lifetime for a completed dual-input probe."""
import re

FIELDS = ("elapsed_ns", "runtime_ns", "runnable_wait_ns", "timeslices")
PREFIX = "PipeWire probe worker"


def checked(values):
    if (not isinstance(values, dict) or set(values) != set(FIELDS)
            or any(type(n) is not int or not 0 <= n < 2**64 for n in values.values())
            or values["elapsed_ns"] == 0):
        raise ValueError("invalid PipeWire worker counters")
    return values


def attach(report, text, *, host=False, replay=False):
    rows = [line for line in text.splitlines() if line.startswith(PREFIX)]
    if not rows:
        return
    pattern = (PREFIX + r": elapsed ([0-9]{1,20}) ns, CPU ([0-9]{1,20}) ns, "
               r"runnable wait ([0-9]{1,20}) ns, timeslices ([0-9]{1,20})")
    if host or replay or len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("unexpected or malformed PipeWire worker line")
    report["worker"] = checked(dict(zip(FIELDS, map(int, match.groups()), strict=True)))


def rates(values):
    """Use worker elapsed time. A wait charged on resumption can exceed this span."""
    counts = checked(values)
    elapsed = counts["elapsed_ns"]
    return dict(counts, cpu_ms_per_second=counts["runtime_ns"]*1000/elapsed,
                wait_ms_per_second=counts["runnable_wait_ns"]*1000/elapsed,
                wait_observed=counts["runnable_wait_ns"] > 0)
