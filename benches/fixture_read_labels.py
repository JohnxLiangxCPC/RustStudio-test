"""Compare rejected source labels with exact system reads across the recorded minute."""
from bisect import bisect_right
from collections import Counter
import re

from fixture_admission import labelled_blocks
from fixture_cadence import PACKET, RATE
from numbered_returns import FRAMES


def parse(text, frames, gaps):
    rows = [line for line in text.splitlines() if line.startswith("system pre-gain ")]
    header = re.fullmatch(r"system pre-gain labels: (\d+) runs, 0 frames omitted", rows[0] if rows else "")
    if not header or not 0 < int(header[1]) == len(rows)-1 <= 1024:
        raise ValueError("incomplete pre-gain label trace")
    runs = []
    start = 0
    for line in rows[1:]:
        row = re.fullmatch(r"system pre-gain run: ([1-9]\d*) (\d+|unknown|missing|zero)", line)
        if not row:
            raise ValueError("invalid pre-gain run")
        end = start + int(row[1])
        label = int(row[2]) if row[2].isdigit() else row[2]
        if end > frames or type(label) is int and label+end-start > FRAMES:
            raise ValueError("pre-gain run out of range")
        if runs:
            a, b, prior = runs[-1]
            if (prior+b-a if type(prior) is int else prior) == label:
                raise ValueError("non-maximal pre-gain run")
        runs.append((start, end, label))
        start = end
    if start != frames:
        raise ValueError("incomplete pre-gain reads")
    missing = [(a, b) for a, b, label in runs if label == "missing"]
    if missing != [(g["start"], g["end"]) for g in gaps]:
        raise ValueError("pre-gain runs disagree with loss positions")
    for g in gaps:
        for pos, side in ((g["start"]-1, "before"), (g["end"], "after")):
            value = at(runs, pos)
            if (value if type(value) is int else None) != g[side]:
                raise ValueError("pre-gain loss boundary moved")
    return runs


def at(runs, pos):
    if not 0 <= pos < runs[-1][1]:
        return "outside"
    start, _, first = runs[bisect_right(runs, pos, key=lambda run: run[0])-1]
    return first+pos-start if type(first) is int else first


def matching(runs, source):
    """Separate distinct matching labels from their repeated occurrences."""
    if type(source) is not int:
        return None
    found = set()
    count = 0
    for a, b, value in runs:
        if type(value) is int:
            common = range(max(source, value), min(source+PACKET, value+b-a))
            count += len(common)
            found.update(common)
    return dict(distinct=len(found), occurrences=count)


def compare(runs, blocks, trace, *, width=PACKET):
    """Index by delivery. Within each 256-frame delivery check two independent labels."""
    if width not in (PACKET, 2*PACKET) or type(width) is not int or trace["omitted"]:
        raise ValueError("unsupported width or truncated rejection inventory")
    stride = width//PACKET
    refused = {row["packet"] for row in trace["rows"]}
    if len(blocks) % stride or len(refused) != len(trace["rows"]) or len(refused) > 64:
        raise ValueError("invalid rejection inventory")
    accepted = [(0, PACKET, label) for i, label in enumerate(blocks) if i//stride not in refused]

    def part(index, start):
        first = blocks[index]
        prior = blocks[index-stride] if index >= stride else None
        after = blocks[index+stride] if index+stride < len(blocks) else None
        values = [at(runs, start+i) for i in range(PACKET)]
        counts = Counter("labelled" if type(value) is int else value for value in values)

        def aligned(label):
            if type(label) is not int:
                return None
            return sum(value == label+i for i, value in enumerate(values))

        return dict(start=start, raw=[prior, first, after], positions=dict(counts),
                    aligned=aligned(first), aligned_prior=aligned(prior),
                    around=[at(runs, start+d) for d in (-1, 0, PACKET-1, PACKET)],
                    in_mix=matching(runs, first), in_accepted=matching(accepted, first))

    results = []
    for row in trace["rows"]:
        p, start = row["packet"], row["start"]
        if type(p) is not int or not 0 <= p < len(blocks)//stride or row["frames"] != width:
            raise ValueError("invalid refused block")
        parts = [part(p*stride+j, start+j*PACKET) for j in range(stride)]
        if sum(b["positions"].get("missing", 0) for b in parts) != row["mix_overlap"]:
            raise ValueError("pre-gain rejection coverage changed")
        if stride == 1:
            results.append(dict(packet=p, **parts[0]))
        else:
            results.append(dict(packet=p, start=start, halves=parts))
    return results


def adjacent_jumps(runs, blocks, refused, period):
    """Account for labels skipped between adjacent readable frames, independent of missing positions."""
    # A zero, unknown or missing run breaks the comparison. Never infer a jump
    # across such a run, even when both outer endpoints carry valid labels.
    changes = {}
    events = []

    def span(key, left, right):
        changes.setdefault(left, Counter())[key] += 1
        changes.setdefault(right, Counter())[key] -= 1

    for (a, b, first), (pos, _, next_label) in zip(runs, runs[1:]):
        if type(first) is not int or type(next_label) is not int:
            continue
        expected = first+b-a
        events.append(dict(position=pos, step=next_label-expected))
        if next_label > expected:
            span("skipped", expected, next_label)

    totals = Counter()
    if changes:
        for a, b, first in runs:
            if type(first) is int:
                span("mixed", first, first+b-a)
        for i, label in enumerate(blocks):
            if type(label) is int:
                span("refused" if i//(period//PACKET) in refused else "accepted", label, label+PACKET)
        # Sweep source positions, not timestamps. Reordered labels or a
        # second jump over the same range must not inflate the missing count.
        active = Counter()
        left = 0
        for right, change in sorted(changes.items()):
            if active["skipped"]:
                key = next((k for k in ("mixed", "accepted", "refused") if active[k]), "unseen")
                totals[key] += right-left
            active.update(change)
            left = right
    return dict(events=events, distinct=sum(totals.values()), coverage=dict(totals))


def repeat_skips(reads, repeats, period):
    """Confirm a one-packet source skip immediately after a fully covered repeated position."""
    refused = {entry["packet"]: entry for entry in reads["refused"]}
    jumps = {event["position"]: event["step"] for event in reads["adjacent"]["events"]}
    if len(refused) != len(reads["refused"]) or len(jumps) != len(reads["adjacent"]["events"]):
        raise ValueError("duplicate refusal or source jump")
    states = Counter()
    confirmed = []
    labels = set()
    previous = -1
    for pair in repeats:
        p = pair["packet"]
        if p <= previous or p not in refused:
            raise ValueError("unmatched repeated delivery")
        previous = p
        row = refused[p]
        parts = row["halves"] if period == 2*PACKET else [row]
        start = row["start"]
        if len(parts)*PACKET != period or any(h["start"] != start+i*PACKET for i, h in enumerate(parts)):
            raise ValueError("shifted delivery label")
        if (pair["prior"] != dict(positions=period, missing=period)
                or pair["repeat"] != dict(positions=period, missing=0)):
            states["partial"] += 1
            continue
        if any(type(v) is not int for h in parts for v in h["raw"]):
            states["unlabelled"] += 1
            continue
        first = parts[0]["raw"][1]
        if any(h["raw"] != [first+i*PACKET+d for d in (-period, 0, period)]
               for i, h in enumerate(parts)):
            states["other_sequence"] += 1
            continue
        if any(h["in_accepted"]["distinct"] or h["in_mix"]["distinct"] for h in parts):
            states["seen_elsewhere"] += 1
            continue
        if (not all(h["aligned_prior"] == PACKET for h in parts)
                or parts[-1]["around"][-1] != first+period):
            states["other_read"] += 1
            continue
        if jumps.get(start+period) != period:
            raise ValueError("missing adjacent jump after refusal")
        states["verified"] += 1
        confirmed.append(p)
        labels.update(range(first, first+period))
    if len(labels) > reads["adjacent"]["coverage"].get("refused", 0):
        raise ValueError("repeated skips exceed distinct refused source labels")
    return dict(states=dict(states), packets=confirmed, distinct=len(labels))


def trial_order(runs, reads, pairs, snapshots, period):
    """Test source continuity offline if the first delivery moved into the gap.

    Require an independent skip, two intact windows and both outer labels.
    Never fill the recorded minute or infer a real microphone's source order.
    """
    if snapshots["omitted"]:
        raise ValueError("truncated repeat snapshots")
    confirmed = set(reads["repeat_skips"]["packets"])
    sources = {row["packet"]: row for row in reads["refused"]}
    states = Counter()
    continuous = []
    for pair, row in zip(pairs, snapshots["rows"], strict=True):
        p = row["packet"]
        if p != pair["packet"] or row["frames"] != period or p not in sources:
            raise ValueError("snapshot does not match repeated delivery")
        if p not in confirmed:
            states["unverified"] += 1
            continue
        if not row["intact"]:
            states["unavailable"] += 1
            continue
        if row["returned"]["different"] != period:
            states["not_all_different"] += 1
            continue
        source = sources[p]
        origin = source["start"]
        first = source.get("halves", [source])[0]["raw"][0]
        left = at(runs, origin-period-1)
        right = at(runs, origin+period)
        if any(at(runs, origin-period+j) != "missing" for j in range(period)):
            raise ValueError("verified source skip is not preceded by a full hole")
        if type(left) is not int or type(right) is not int:
            states["unknown_edge"] += 1
        elif (left, right) != (first-1, first+2*period):
            states["discontinuous"] += 1
        else:
            continuous.append(p)
            states["continuous"] += 1
    return dict(states=dict(states), packets=continuous)


def capture(text, take, *, period=PACKET):
    runs = parse(text, RATE*60, take["source_blocks"]["mix"])
    counts = Counter()
    for a, b, value in runs:
        counts["labelled" if type(value) is int else value] += b-a
    if counts["missing"] != take["capture"]["system"]:
        raise ValueError("pre-gain totals differ from capture")
    blocks = labelled_blocks(take, period=period)
    checks = compare(runs, blocks, take["rejections"]["system"], width=period)
    jumps = adjacent_jumps(runs, blocks, {r["packet"] for r in checks}, period)
    result = dict(runs=len(runs), totals=dict(counts), refused=checks, adjacent=jumps)
    if "repeat_mix" in take:
        pairs = take["repeat_mix"]["system"]
        result["repeat_skips"] = repeat_skips(result, pairs, period)
        snapshots = take["rejections"]["system"].get("repeated_returns", {}).get("snapshots")
        if snapshots is not None:
            result["order_trial"] = trial_order(runs, result, pairs, snapshots, period)
    if "audio_server_pause" in take:
        result["pause"] = pause_reads(runs, take["audio_server_pause"], checks)
    return result


def pause_reads(runs, hold, refused):
    """Compare exact positions with the confirmed stop and the first second after it."""
    from fixture_recovery import STABLE

    start, end = hold["mix_interval"]
    if (type(start) is not int or type(end) is not int or not 0 <= start < end <= runs[-1][1]
            or end-start != hold["confirmed_ticks"]):
        raise ValueError("invalid confirmed pause")
    limit = min(runs[-1][1], end+RATE)

    def coverage(left, right):
        counts = Counter()
        for a, b, value in runs:
            width = min(b, right)-max(a, left)
            if width > 0:
                counts["labelled" if type(value) is int else value] += width
        if sum(counts.values()) != right-left:
            raise ValueError("incomplete pause reads")
        return dict(counts)

    # parse guarantees maximal, consecutive source labels within a numbered run.
    candidates = [(max(end, a), min(limit, b)) for a, b, v in runs
                  if type(v) is int and a < limit and b > end]
    stable = next((a for a, b in candidates if b-a >= STABLE), None)
    return dict(during=coverage(start, end), after=coverage(end, limit),
                first=candidates[0][0]-end if candidates else None,
                stable=stable-end if stable is not None else None,
                source=at(runs, stable) if stable is not None else None,
                refused=[dict(packet=r["packet"], offset=r["start"]-end,
                              overlap=max(0, min(end, r["start"]+PACKET)-max(start, r["start"])))
                         for r in refused])
