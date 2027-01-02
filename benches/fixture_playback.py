"""Find every playback xrun in the locked fixture, including non-silent deliveries."""
from collections import Counter, defaultdict
from itertools import accumulate
import re

from clock_rejections import rejected
from fixture_cadence import PACKET
from fixture_steps import readings
from numbered_blocks import unpack
from numbered_returns import gap_packets
from numbered_route import ROLES
from numbered_timing import qualify
from pipewire_cycles import ticks
from pipewire_retry_recording import zero_packets
from recording_xruns import gap_history, observe_wake, profile_cycles


def reconstruct(text, sizes):
    """Use independent native references to place signed driver steps, without extrapolating wall time."""
    data = readings(text, "system", sizes)
    if any(d.width != PACKET for d in data):
        raise ValueError("playback comparison requires fixed packets")
    delta = list(accumulate(d.cycle for d in data))
    zeros = zero_packets(text, "system")
    refused, tail = rejected(text, "system", sizes)
    if tail["omitted"]:
        raise ValueError("incomplete playback admission trace")
    anchors = set()
    origins = set()

    def check(p, cycle, start=None):
        if not 0 <= p < len(data) or not 0 <= cycle < 2**64:
            raise ValueError("invalid playback reference")
        anchors.add(cycle-delta[p])
        if start is not None:
            d = data[p]
            origins.add(cycle-d.queued-d.buffered-d.latency-start)

    # Regular non-silent controls also anchor takes without a single gap or zero.
    rows = re.findall(r"^system control pair: (.*)$", text, re.M)
    header, = re.findall(r"^system control pairs: (\d+) retained, (\d+) omitted$", text, re.M)
    count, omitted = map(int, header)
    if count != len(rows) or count != min(count+omitted, 64) or count+omitted > (len(data)-1)//8:
        raise ValueError("invalid playback control count")
    last = 0
    for line in rows:
        m = re.fullmatch(r"packet (\d+) starts (-?\d+) for 128 frames, cycles (\d+) to (\d+)", line)
        if not m:
            raise ValueError("invalid playback control")
        p, start, a, b = map(int, m.groups())
        if not last < p < len(data) or p % 8 or p in zeros or p-1 in zeros or data[p].stamp != PACKET:
            raise ValueError("unexpected playback control")
        check(p-1, a, start-PACKET)
        check(p, b, start)
        last = p
    for p, z in zeros.items():
        check(p, z["cycle"], z["start"])
        if z["frames"] != PACKET or z["clock"] not in (None, "rejected" if p in refused else "accepted"):
            raise ValueError("invalid silent playback packet")
    for p, (row, cycle) in refused.items():
        check(p, cycle, row["start"])
    for p, (a, b) in zip(gap_packets(text, len(data)), gap_history(text, "system")[0], strict=True):
        check(p-1, int(a))
        check(p, int(b))
    if len(anchors) != 1 or len(origins) > 1:
        raise ValueError("missing or conflicting driver references")
    base, = anchors
    if base+min(delta) < 0 or base+max(delta) >= 2**64:
        raise ValueError("invalid playback timeline")
    labels = unpack(text, sizes)[1]
    by_tick = defaultdict(list)
    for p, (step, label) in enumerate(zip(delta, labels, strict=True)):
        value, = label
        mask = zeros[p]["mask"] if p in zeros else 0
        if (value == "zero") != (mask == 3):
            raise ValueError("playback labels disagree with stereo zero packets")
        by_tick[base+step].append(dict(packet=p, label=value, mask=mask, rejected=p in refused))
    return by_tick


def changes(inner, by_tick):
    """Preserve observation order and counter multiplicity, even at a duplicated tick."""
    stamps = [ticks(row[0]) for row in inner]
    frequency = Counter(stamps)
    events = []
    for i in range(1, len(inner)):
        before, after = inner[i-1][3], inner[i][3]
        delta = {key: after[name][1]-before[name][1] for key, name in ROLES.items()}
        if not delta["playback"]:
            continue
        tick = stamps[i]
        packets = by_tick.get(tick, [])
        if frequency[tick] > 1 or len(packets) > 1:
            kind = "ambiguous"
        elif not packets:
            kind = "no_delivery"
        elif packets[0]["rejected"]:
            kind = "rejected"
        elif packets[0]["mask"]:
            kind = "stereo" if packets[0]["mask"] == 3 else "single"
        else:
            kind = "labelled" if type(packets[0]["label"]) is int else "unknown"
        events.append(dict(index=i, delta=delta, kind=kind, step=tick-stamps[i-1],
                           observations=frequency[tick], packets=packets,
                           previous=by_tick.get(tick-PACKET, []), following=by_tick.get(tick+PACKET, [])))
    return events


def attach(worker, inner, records, text, sizes):
    """Follow the playback and system signal history before selecting xrun observations."""
    events = changes(inner, reconstruct(text, sizes))
    if sum(e["delta"]["playback"] for e in events) != worker["xruns"]["playback"]:
        raise ValueError("unaccounted playback counter")
    selected = {e["index"]+d for e in events for d in (-1, 0, 1)}
    latest = dict(playback=0, system=0)
    first, last = inner[0][0], inner[-1][0]
    samples = {}
    history = profile_cycles(records, nodes=[ROLES[k] for k in latest])
    observed = ((clock, c) for clock, c in history if first <= c["stamp"] <= last)
    prior = None
    for i, (row, (clock, cycle)) in enumerate(zip(inner, observed, strict=True)):
        if (clock != row[2] or cycle["stamp"] != row[0] or cycle["driver"] != clock
                or cycle["duration"] != PACKET or cycle["rate"] != "1/48000"):
            raise ValueError("inconsistent playback profile")
        for key in latest:
            node = ROLES[key]
            if cycle["inputs"][node] != row[3][node][1]:
                raise ValueError("inconsistent playback counter")
            sample, _, latest[key] = observe_wake(cycle, prior, node, latest[key])
            if i in selected:
                samples.setdefault(i, {})[key] = qualify(sample)
        prior = cycle
    counts = Counter()
    for event in events:
        counts[event["kind"]] += event["delta"]["playback"]
        i = event["index"]
        event["wakes"] = [samples.get(j) for j in (i-1, i, i+1)]
        event["relative_tick"] = ticks(inner[i][0])-ticks(first)
    worker["playback"] = dict(counts=dict(counts), events=events)
