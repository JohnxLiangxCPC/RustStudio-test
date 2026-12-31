"""Optional shared PipeWire worker lifetime for completed and interrupted dual-input probes."""
import re

FIELDS = ("elapsed_ns", "runtime_ns", "runnable_wait_ns", "timeslices")
PREFIX = "PipeWire probe worker"
INTERRUPTED = "Interrupted " + PREFIX


def checked(values):
    if (not isinstance(values, dict) or set(values) != set(FIELDS)
            or any(type(n) is not int or not 0 <= n < 2**64 for n in values.values())
            or values["elapsed_ns"] == 0):
        raise ValueError("invalid PipeWire worker counters")
    return values


def _read(lines, *, interrupted=False):
    expected = INTERRUPTED if interrupted else PREFIX
    indexes = [i for i, line in enumerate(lines) if line.startswith((PREFIX, INTERRUPTED))]
    if not indexes:
        return None
    pattern = (expected + r": elapsed ([0-9]{1,20}) ns, CPU ([0-9]{1,20}) ns, "
               r"runnable wait ([0-9]{1,20}) ns, timeslices ([0-9]{1,20})")
    if (len(indexes) != 1 or (interrupted and indexes[0] != len(lines)-1)
            or not (match := re.fullmatch(pattern, lines[indexes[0]]))):
        raise ValueError("unexpected or malformed PipeWire worker line")
    return checked(dict(zip(FIELDS, map(int, match.groups()), strict=True)))


def attach(report, text, *, host=False, replay=False):
    values = _read(text.splitlines())
    if values is not None:
        if host or replay:
            raise ValueError("unexpected PipeWire worker line")
        report["worker"] = values


def take_interrupted(lines):
    """Remove only the optional footer before parsing the existing measured prefix."""
    values = _read(lines, interrupted=True)
    if values is not None:
        lines.pop()
    return values


def rates(values):
    """Use worker elapsed time. A wait charged on resumption can exceed this span."""
    counts = checked(values)
    elapsed = counts["elapsed_ns"]
    return dict(counts, cpu_ms_per_second=counts["runtime_ns"]*1000/elapsed,
                wait_ms_per_second=counts["runnable_wait_ns"]*1000/elapsed,
                wait_observed=counts["runnable_wait_ns"] > 0)
