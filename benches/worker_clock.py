"""Optional shared PipeWire worker lifetime for completed and interrupted dual-input probes."""
import re

FIELDS = ("elapsed_ns", "runtime_ns", "runnable_wait_ns", "timeslices")
PREFIX = "PipeWire probe worker"
STOP = "Interrupted dispatch stop"
INTERRUPTED = "Interrupted " + PREFIX
WAIT_PREFIXES = ("Interrupted system waits", "Interrupted microphone waits")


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


def capture_attempt(text, *, interrupted=False, window=None):
    """Read one CLI recording attempt, never the probe or a replacement take."""
    label = "PipeWire capture worker lifetime"
    prefix = ("Interrupted " if interrupted else "") + label
    lines = [s for s in text.splitlines() if s.startswith((label, "Interrupted " + label))]
    if not lines:
        return None
    pattern = (prefix + r": elapsed ([0-9]{1,20}) ns, CPU ([0-9]{1,20}) ns, "
               r"runnable wait ([0-9]{1,20}) ns, timeslices ([0-9]{1,20})"
               r"( \(kernel wait accounting may be off\))?")
    if len(lines) != 1 or not (m := re.fullmatch(pattern, lines[0])):
        raise ValueError("unexpected capture worker report")
    values = checked(dict(zip(FIELDS, map(int, m.groups()[:4]), strict=True)))
    if (values["runnable_wait_ns"] == 0) != bool(m[5]):
        raise ValueError("invalid wait accounting note")
    if window is not None:
        keys = ("outer_ns", "cpu_ns", "wait_ns", "slices")
        if any(values[k] < window[w] for k, w in zip(FIELDS, keys, strict=True)):
            raise ValueError("capture lifetime shorter than observed window")
    return values


def take_slice(lines):
    """A successful PipeWire open reports the verified opt-in, even before a later interruption."""
    prefix = "PipeWire audio worker CPU time slice"
    found = [i for i, line in enumerate(lines) if line.startswith(prefix)]
    if not found:
        return {}
    if found != [0] or lines[0] != prefix + ": 500 us":
        raise ValueError("invalid PipeWire worker slice")
    lines.pop(0)
    return {"audio_worker_slice_us": 500}


def attach(report, text, *, host=False, replay=False):
    lines = text.splitlines()
    scheduling = take_slice(lines)
    if scheduling and (host or replay):
        raise ValueError("unexpected PipeWire worker slice")
    report.update(scheduling)
    if any(line.startswith(STOP) for line in lines):
        raise ValueError("unexpected dispatch stop in a complete probe")
    if any(line.startswith(WAIT_PREFIXES) for line in lines):
        raise ValueError("unexpected interrupted waits in a complete probe")
    values = _read(lines)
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


def checked_stop(data, worker=None):
    """Enforce dispatch <= delivery <= observed error. Stop may precede delivery."""
    names = ("system", "microphone")
    if not isinstance(data, dict) or set(data) != {"error_to_stop_ns", *names}:
        raise ValueError("invalid dispatch stop")
    error = data["error_to_stop_ns"]
    limit = checked(worker)["elapsed_ns"] if worker is not None else 2**64-1
    for name in names:
        row = data[name]
        if not isinstance(row, dict) or set(row) != {"dispatch_to_stop_ns", "delivery_to_stop_ns"}:
            raise ValueError("invalid dispatch stop clocks")
        dispatch, delivery = row["dispatch_to_stop_ns"], row["delivery_to_stop_ns"]
        if (any(type(n) is not int for n in (dispatch, delivery, error))
                or not 0 <= dispatch <= limit or not error <= delivery <= dispatch
                or dispatch-error >= 2**64):
            raise ValueError("inconsistent dispatch stop order")
    return data


def take_stop(lines, worker):
    indexes = [i for i, line in enumerate(lines) if line.startswith(STOP)]
    if not indexes:
        return None
    signed = r"(-?[0-9]{1,20})"
    offsets = rf"dispatch to stop ([0-9]{{1,20}}) ns, delivery to stop {signed} ns"
    pattern = rf"{STOP}: error to stop {signed} ns, system {offsets}, microphone {offsets}"
    if indexes != [len(lines)-1] or not (match := re.fullmatch(pattern, lines[-1])):
        raise ValueError("unexpected dispatch stop row")
    error, a, b, c, d = map(int, match.groups())
    data = dict(error_to_stop_ns=error,
                system=dict(dispatch_to_stop_ns=a, delivery_to_stop_ns=b),
                microphone=dict(dispatch_to_stop_ns=c, delivery_to_stop_ns=d))
    checked_stop(data, worker)
    lines.pop()
    return data


def stop_summary(data, worker):
    result = checked_stop(data, worker).copy()
    for name in ("system", "microphone"):
        row = result[name]
        delivery = row["delivery_to_stop_ns"]
        result[name] = dict(row, dispatch_to_delivery_ns=row["dispatch_to_stop_ns"]-delivery,
                            delivery_to_error_ns=delivery-result["error_to_stop_ns"])
    return result


def take_waits(lines):
    """Read both raw-pair summaries immediately before the optional worker footer."""
    names = ("system", "microphone")
    indexes = [i for i, line in enumerate(lines) if line.startswith(WAIT_PREFIXES)]
    if not indexes:
        return None
    if indexes != [len(lines)-2, len(lines)-1]:
        raise ValueError("incomplete interrupted waits")
    number = r"([0-9]{1,20})"
    group = "/".join([number]*3)
    pattern = (rf": {number} raw packets, {number} timestamp gaps, contiguous {group}, "
               rf"gap {group}, other {group}")
    waits = {}
    for name, prefix, line in zip(names, WAIT_PREFIXES, lines[-2:], strict=True):
        if not (match := re.fullmatch(prefix + pattern, line)):
            raise ValueError("invalid interrupted waits")
        packets, gaps, *counts = map(int, match.groups())
        if packets >= 2**64 or sum(counts) != packets-1 or sum(counts[3:6]) != gaps:
            raise ValueError("inconsistent interrupted waits")
        groups = dict(packets=packets)
        for i, label in enumerate(("contiguous", "gap", "other")):
            below, reached, unavailable = counts[3*i:3*i+3]
            groups[label] = dict(below=below, reached=reached, unavailable=unavailable)
        waits[name] = dict(timestamp_gaps=gaps, runnable_waits=groups)
    del lines[-2:]
    return waits


def rates(values):
    """Use worker elapsed time. A wait charged on resumption can exceed this span."""
    counts = checked(values)
    elapsed = counts["elapsed_ns"]
    return dict(counts, cpu_ms_per_second=counts["runtime_ns"]*1000/elapsed,
                wait_ms_per_second=counts["runnable_wait_ns"]*1000/elapsed,
                wait_observed=counts["runnable_wait_ns"] > 0)
