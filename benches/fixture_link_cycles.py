"""Compare raw silent deliveries with the private graph around the scheduled rejoin."""
import re

from clock_rejections import rejected
from fixture_cadence import TRACKS, PACKET
from full_hd_schedule import interval, ROUNDING_NS
from numbered_route import ROLES
from pipewire_cycles import ticks, cycle_reference_ns, dispatch_scheduler
from pipewire_retry_recording import zero_packets
from worker_trace_pair import ProfileBreak, _counter_rows, _gap_counter_bounds

BEFORE = 100_000_000
AFTER = 200_000_000


def deliveries(text, target, *, window=None, sizes=None):
    """The window selects driver stamps, independently of mix position and admission."""
    start, stop = window or (target-BEFORE, target+AFTER)
    rows = []
    for name in TRACKS:
        packets = zero_packets(text, name)
        if packets and sizes is not None:
            refused, tail = rejected(text, name, sizes[name])
            if tail["omitted"]:
                raise ValueError("incomplete rejoin admission trace")
            for p, raw in packets.items():
                decision = "rejected" if p in refused else "accepted"
                if p >= sizes[name]["packets"] or raw["clock"] not in (None, decision):
                    raise ValueError("conflicting rejoin clock decision")
                if p in refused:
                    row, cycle = refused[p]
                    if (cycle != raw["cycle"] or row["start"] != raw["start"]
                            or row["frames"] != raw["frames"]):
                        raise ValueError("conflicting rejoin packet identity")
                raw["clock"] = decision
        for p, raw in packets.items():
            end = raw["cycle"]
            if not ticks(start) <= end < ticks(stop):
                continue
            if (not p or raw["previous"] == "none" or raw["frames"] != PACKET
                    or raw["clock"] not in ("accepted", "rejected")):
                raise ValueError("invalid rejoin delivery")
            begin = int(raw["previous"].split()[0])
            line, = re.findall(rf"^{name} delivery dispatch: packet {p} (.*)$", text, re.M)
            dispatch = dispatch_scheduler(line, name)
            item = dict(name=name, packet=p, mask=raw["mask"], clock=raw["clock"],
                        start=raw["start"], relative_tick=end-ticks(target), step=end-begin,
                        wait_ns=dispatch["runnable_wait_ns"] if dispatch else None)
            rows.append(((begin, end), item))
    return rows


def paired_waits(timeline, lower, upper, a, b, period=PACKET):
    bounds = interval(timeline, lower, upper, cycle_reference_ns(a), cycle_reference_ns(b),
                      period, ROUNDING_NS)
    if not bounds:
        return dict(paired=None)
    return dict(paired=bounds["pair"], wait_bounds_ns={
        key: [bounds[k][key][1] if bounds[k] else None for k in ("inner", "outer")]
        for key in ("server", "capture")})


def gap_windows(text, sizes, samples, timeline, lower, upper, period=PACKET):
    """Keep every native return in order, even when its endpoints cannot be resolved."""
    from recording_xruns import gap_history

    result = {}
    for name in TRACKS:
        pairs = [(int(a), int(b)) for a, b in gap_history(text, name)[0]]
        indices = re.findall(rf"^{name} gap native: (\d+) packet (\d+) driver ", text, re.M)
        counts = {role: _gap_counter_bounds(samples, lower, upper, pairs, node)
                  for role, node in ROLES.items()} if pairs else {}
        rows = result[name] = []
        last = 0
        for i, ((a, b), (index, packet)) in enumerate(zip(pairs, indices, strict=True)):
            packet = int(packet)
            if int(index) != i or not last < packet < sizes[name]["packets"] or max(a, b) >= 2**64:
                raise ValueError("invalid native gap endpoint")
            last = packet
            # A repeated driver tick can have multiple counter values.
            # Do not select one or extrapolate to the next packet.
            rows.append(dict(packet=packet, step=b-a, xruns={k: v[i] for k, v in counts.items()},
                             **paired_waits(timeline, lower, upper, a, b, period)))
    return result


def steady(records, graph, text, sizes, timeline, lower, upper, period):
    """Validate the negotiated clock and both deliveries independently of the player request."""
    if (type(period) is not int or period not in (128, 256)
            or any(sizes[n][key] != period for n in TRACKS for key in ("min_frames", "max_frames"))
            or any(r["duration"] != period for r in records
                   if r.get("type") == "clock" and lower <= r["nsec"] <= upper)):
        raise ValueError("unstable numbered playback period")
    try:
        samples = _counter_rows(records, lower, upper, allow_equal=True, nodes=ROLES.values())
    except ProfileBreak:
        return dict(status="discontinuous")
    if samples[0][2] != graph["Dummy-Driver"][0] or any(
            samples[0][3][node][0] != graph[node][0] for node in ROLES.values()):
        raise ValueError("period measurements use another graph")
    return dict(status="observed", period=period, samples=len(samples), span_ns=samples[-1][0]-samples[0][0],
                repeated=sum(ticks(x[0]) == ticks(y[0]) for x, y in zip(samples, samples[1:])),
                xruns={key: samples[-1][3][name][1]-samples[0][3][name][1] for key, name in ROLES.items()},
                gap_windows=gap_windows(text, sizes, samples, timeline, lower, upper, period))


def capture(records, graph, text, target, timeline, *, window=None, sizes=None):
    """Only use observations with stable identities and exact delivery endpoints."""
    start, stop = window or (target-BEFORE, target+AFTER)
    if not 0 < start < target < stop:
        raise ValueError("invalid rejoin observation interval")
    events = deliveries(text, target, window=(start, stop), sizes=sizes)
    pairs = [pair for pair, _ in events]
    # Guard the short window but never extrapolate past the worker samples.
    guard = 25_000_000 if window is None else 0
    lower, upper = start-guard, stop+guard
    result = dict(window_ns=[start-target, stop-target], events=[row for _, row in events])
    for (a, b), row in events:
        row.update(paired_waits(timeline, lower, upper, a, b))
    try:
        samples = _counter_rows(records, lower, upper, allow_equal=True, nodes=ROLES.values())
    except ProfileBreak:
        return dict(result, status="discontinuous")
    if samples[0][2] != graph["Dummy-Driver"][0] or any(
            samples[0][3][node][0] != graph[node][0] for node in ROLES.values()):
        raise ValueError("rejoin measurements use another graph")
    inner = [s for s in samples if ticks(start) <= ticks(s[0]) < ticks(stop)]
    if len(inner) < 2 or guard and (inner[0] is samples[0] or inner[-1] is samples[-1]):
        raise ValueError("missing rejoin counter coverage")
    result.update(status="observed", samples=len(inner),
                  repeated=sum(ticks(x[0]) == ticks(y[0]) for x, y in zip(inner, inner[1:])),
                  span=[ticks(s[0])-ticks(target) for s in (inner[0], inner[-1])],
                  xruns={key: inner[-1][3][name][1]-inner[0][3][name][1] for key, name in ROLES.items()})
    counts = {key: _gap_counter_bounds(samples, lower, upper, pairs, node)
              for key, node in ROLES.items()}
    for i, (_, row) in enumerate(events):
        row["xruns"] = {key: values[i] for key, values in counts.items()}
    if window is not None and sizes is not None:
        from fixture_playback import attach
        from fixture_playback_wait import compare
        result["gap_windows"] = gap_windows(text, sizes, samples, timeline, lower, upper)
        attach(result, inner, records, text, sizes["system"])
        compare(result, inner, timeline)
    return result
