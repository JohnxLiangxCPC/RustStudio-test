"""Compare the private playback path and both capture streams on the same driver."""
from clock_rejections import rejected
from full_hd_empty_returns import counter_range
from numbered_returns import PACKET
from pipewire_retry_recording import zero_packets
from recording_xruns import gap_history
from worker_trace_pair import NODES, ProfileBreak, _counter_rows, _gap_counter_bounds

ROLES = dict(playback="pw-play", monitor="test-output", system=NODES[0],
             source="tone-mic", microphone=NODES[1])
PHASES = ("before", "delivery", "after")


def edges(text, data, sizes):
    """Use raw cycle pairs locally. An event can have several independent traces."""
    pairs = {}

    def add(packet, a, b):
        if pairs.setdefault(packet, (a, b)) != (a, b):
            raise ValueError("conflicting delivery clocks")

    for packet, raw in zero_packets(text, "system").items():
        if packet:
            add(packet, int(raw["previous"].split()[0]), raw["cycle"])
    for packet, pair in zip(data["gap_packets"], gap_history(text, "system")[0], strict=True):
        add(packet, *map(int, pair))
    refused, totals = rejected(text, "system", sizes)
    if totals["omitted"]:
        raise ValueError("incomplete rejected deliveries")
    for packet, (row, stamp) in refused.items():
        if packet:
            add(packet, stamp-row["cycle_step"], stamp)
    return sorted(pairs.items())


def capture(text, data, sizes, records, graph, lower, upper, *, timing=False):
    events = edges(text, data, sizes)
    # Never match a nearby driver tick when a requested tick is absent.
    pairs = [pair for _, (a, b) in events
             for pair in ((a-PACKET, a), (a, b), (b, b+PACKET))]
    try:
        rows = _counter_rows(records, lower, upper, allow_equal=True, nodes=ROLES.values())
    except ProfileBreak:
        return dict(status="discontinuous")
    if rows[0][2] != graph["Dummy-Driver"][0] or len({graph[n][0] for n in ROLES.values()}) != len(ROLES):
        raise ValueError("unexpected private audio graph")
    totals, readings = {}, {}
    for role, node in ROLES.items():
        first = rows[0][3][node]
        if first[0] != graph[node][0]:
            raise ValueError("unexpected private follower")
        totals[role] = rows[-1][3][node][1]-first[1]
        readings[role] = _gap_counter_bounds(rows, lower, upper, pairs, node)
    result = []
    for i, (packet, (a, b)) in enumerate(events):
        counts = {role: values[3*i:3*i+3] for role, values in readings.items()}
        result.append(dict(packet=packet, step=b-a, counts=counts))
    if timing:
        from numbered_timing import attach
        attach(records, rows, lower, upper, events, result, ROLES)
    return dict(status="observed", totals=totals, events=result)


def gap_context(take, gaps):
    """Join zero masks by delivery index and microphone candidates by raw mix span."""
    if not gaps:
        return {}
    data = take["numbered_returns"]
    tracks = take["cycles" if take["stage"] == "complete" else "packets"]
    masks = {q["packet"]: q["mask"] for q in data["zero_reads"]["packets"]}
    result = {}
    for gap in gaps:
        p, start, frames = gap["packet"], gap["start"], gap["frames"]
        peers = [i for i, other in enumerate(tracks["microphone"]["gaps"])
                 if other["start"] == start and other["frames"] == frames]
        # A missing follower and a delivered packet without a fully zero channel
        # are different observations. Never advance past a rejected packet.
        following = masks.get(p+1, 0) if p+1 < data["packets"] else None
        result[p] = dict(frames=frames, shared=gap["shared"], system_only=gap["system_only"],
                         microphone_candidates=peers, return_mask=masks.get(p, 0),
                         following_mask=following, following_rejected=gap["following_rejected"])
    return result


def summarize(take, gaps):
    data = take["numbered_returns"]
    zeros = {row["packet"]: row for row in data["zero_reads"]["packets"]}
    returns = {row["packet"]: row for row in gaps}
    refused = {row["packet"]: row for row in take["rejections"]["system"]["rows"]}
    packets = sorted((zeros.keys() | returns.keys() | refused.keys()) - {0})
    route = data["route"]
    if route == dict(status="discontinuous"):
        if take["stage"] == "complete":
            raise ValueError("counter break on continuous capture")
        return dict(status="discontinuous", unavailable=len(packets))
    totals = route["totals"]
    if (route["status"] != "observed" or set(totals) != set(ROLES)
            or any(type(n) is not int or n < 0 for n in totals.values())):
        raise ValueError("invalid playback path counters")
    worker = take.get("worker")
    if worker and [totals["system"], totals["microphone"]] != worker["xruns"]:
        raise ValueError("route and worker interval totals disagree")

    unaligned = take.get("discontinuity", {}).get("unaligned")
    if unaligned and any(totals[k] != unaligned["xruns"][k] for k in ("system", "microphone")):
        raise ValueError("route and repeated-clock totals disagree")
    if gaps:
        tracks = take["cycles" if take["stage"] == "complete" else "packets"]
        steps = {g["packet"]: raw["driver_step"]
                 for g, raw in zip(gaps, tracks["system"]["gaps"], strict=True)}

    context = gap_context(take, gaps)
    rows = []
    for p, event in zip(packets, route["events"], strict=True):
        step = event["step"]
        if (type(event["packet"]) is not int or event["packet"] != p or type(step) is not int
                or set(event["counts"]) != set(ROLES)):
            raise ValueError("invalid route event")
        phases = {}
        for name, values in zip(PHASES, zip(*(event["counts"][k] for k in ROLES), strict=True), strict=True):
            if any(v is None for v in values):
                if not all(v is None for v in values):
                    raise ValueError("incomplete route bracket")
                phases[name] = None
                continue
            if (name == "delivery" and step <= 0
                    or any(v["observations"] != values[0]["observations"] for v in values)):
                raise ValueError("invalid route observations")
            bounds = {k: counter_range(v) for k, v in zip(ROLES, values, strict=True)}
            if any(r[1] > totals[k] for k, r in bounds.items()):
                raise ValueError("route event exceeds interval total")
            phases[name] = bounds
        observed = phases["delivery"]
        system = observed["system"] if observed else None
        if p in zeros and (step != zeros[p]["cycle_step"]
                           or event["counts"]["system"][1] != zeros[p]["xruns"]):
            raise ValueError("route and zero edge disagree")
        if p in refused and step != refused[p]["cycle_step"]:
            raise ValueError("route and refusal edge disagree")
        if p in returns and (step != steps[p] or system is not None and returns[p]["xruns"] is not None
                             and system != returns[p]["xruns"]):
            raise ValueError("route and gap edge disagree")
        rows.append(dict(packet=p, zero=p in zeros, gap=p in returns, rejected=p in refused,
                         step=step, **phases))
        if p in context:
            rows[-1]["context"] = context[p]
    if any("timing" in event for event in route["events"]):
        from numbered_timing import check
        for raw, row in zip(route["events"], rows, strict=True):
            row["timing"] = check(raw, totals, ROLES)
    return dict(status="observed", totals=totals, events=rows)
