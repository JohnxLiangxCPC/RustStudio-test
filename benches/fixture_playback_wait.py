"""Compare isolated playback rises to immediately adjacent periods of the same length."""
from collections import Counter

from fixture_cadence import PACKET
from fixture_load import contrast
from lite_paired_schedule import wait_pair
from numbered_route import ROLES
from pipewire_cycles import ticks


def wake_change(samples, role):
    # A previous-cycle signal can be compared with previous-cycle controls.
    # Never conflate those delays with charges in a specific schedstat interval.
    observed = [s[role] for s in samples]
    states = {s["signal_state"] for s in observed}
    waits = [s["wake_ns"] for s in observed]
    if len(states) != 1 or not states <= {"previous", "current"} or None in waits:
        return "unknown"
    before, center, after = ([n, n] for n in waits)
    return contrast(center, before, after)


def compare(worker, inner, timeline):
    stamps = [ticks(s[0]) for s in inner]
    frequency = Counter(stamps)
    node = ROLES["playback"]
    result = Counter()
    for event in worker["playback"]["events"]:
        i = event["index"]
        if not 0 < i < len(inner) or event["relative_tick"] != stamps[i]-stamps[0]:
            raise ValueError("invalid playback observation")
        count = inner[i][3][node][1]-inner[i-1][3][node][1]
        if count != event["delta"]["playback"] or count <= 0:
            raise ValueError("inconsistent playback increment")
        rows = range(i-2, i+2)
        if i < 2 or i+1 >= len(inner):
            reason = "boundary"
        elif any(frequency[stamps[j]] != 1 or stamps[j]-stamps[i] != (j-i)*PACKET for j in rows):
            reason = "irregular"
        elif any(inner[j][3][node][1] != inner[j-1][3][node][1] for j in (i-1, i+1)):
            reason = "adjacent"
        else:
            reason = "isolated"
            periods = []
            for j in (i-1, i, i+1):
                a, b = inner[j-1][0], inner[j][0]
                bounds = timeline.bounds(a, a, b, b)
                periods.append(dict(pair=wait_pair(bounds, PACKET), **{
                    k: [bounds[s][k][1] if bounds[s] else None for s in ("inner", "outer")]
                    for k in ("server", "capture")}))
            event["periods"] = periods
            before, center, after = periods
            event["wait_change"] = {k: contrast(center[k], before[k], after[k])
                                    for k in ("server", "capture")}
            event["wake_change"] = {k: wake_change(event["wakes"], k) for k in ("playback", "system")}
        event["control"] = reason
        result[reason] += count
    if sum(result.values()) != worker["xruns"]["playback"]:
        raise ValueError("unclassified playback increases")
    worker["playback"]["controls"] = dict(result)
