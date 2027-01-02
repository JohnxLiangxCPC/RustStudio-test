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
        bounds = interval(timeline, lower, upper, cycle_reference_ns(a), cycle_reference_ns(b),
                          PACKET, ROUNDING_NS)
        row["paired"] = bounds["pair"] if bounds else None
        if bounds:
            row["wait_bounds_ns"] = {
                key: [bounds[k][key][1] if bounds[k] else None for k in ("inner", "outer")]
                for key in ("server", "capture")}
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
        attach(result, inner, records, text, sizes["system"])
        compare(result, inner, timeline)
    return result
