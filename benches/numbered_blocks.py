"""Compare private playback labels with raw delivery size changes and mixer loss."""
import re

from numbered_returns import FRAMES, PACKET, gap_packets
from probe_packets import transitions


def unpack(text, sizes):
    """Expand at most one fixed-duration fixture and require exact delivery boundaries."""
    lines = [s for s in text.splitlines() if s.startswith("system labelled block")]
    head = re.fullmatch(r"system labelled blocks: (\d+) packets, 0 unsupported, (\d+) runs, 0 blocks omitted",
                        lines[0] if lines else "")
    if (not head or not 0 < int(head[1]) == sizes["packets"] <= FRAMES//PACKET
            or not 0 < int(head[2]) == len(lines)-1 <= 256):
        raise ValueError("missing or incomplete playback blocks")
    runs = []
    raw = []
    for line in lines[1:]:
        match = re.fullmatch(r"system labelled block: (128|256) (\d+) (\d+|zero|unknown)", line)
        if not match:
            raise ValueError("malformed playback run")
        width, count = map(int, match.groups()[:2])
        first = int(match[3]) if match[3].isdigit() else match[3]
        if (not 0 < count <= FRAMES//PACKET-len(raw)
                or isinstance(first, int) and first+count*PACKET > FRAMES):
            raise ValueError("invalid playback run length or label")
        runs.append([width, count, first])
        raw.extend((width, first+i*PACKET if isinstance(first, int) else first) for i in range(count))
    if len(raw)*PACKET != sizes["raw"]:
        raise ValueError("raw frame count differs from playback blocks")
    changes = transitions(text, "system")
    if changes["omitted"] or len(changes["events"]) != sizes["size_changes"]:
        raise ValueError("incomplete playback size trace")
    labels = []
    edges = []
    cursor = 0
    previous = None
    while cursor < len(raw):
        width = raw[cursor][0]
        if previous and width != previous:
            edges.append((len(labels), previous, width))
        packet = raw[cursor:cursor+width//PACKET]
        if len(packet)*PACKET != width or any(w != width for w, _ in packet):
            raise ValueError("playback width changes inside a packet")
        labels.append([v for _, v in packet])
        cursor += len(packet)
        previous = width
    widths = {w for w, _, _ in runs}
    if (len(labels) != sizes["packets"] or min(widths) != sizes["min_frames"]
            or max(widths) != sizes["max_frames"]
            or edges != [(e["packet"], e["before"], e["after"]) for e in changes["events"]]):
        raise ValueError("playback blocks disagree with raw packet sizes")
    return runs, labels, changes["events"]


def step(a, b):
    """Signed source advance beyond adjacency. Never interpolate across unknowns."""
    return b-a-PACKET if isinstance(a, int) and isinstance(b, int) else None


def compare(text, sizes, track, rejections):
    runs, labels, events = unpack(text, sizes)
    changes = {e["packet"]: e for e in events}
    ids = gap_packets(text, len(labels))
    refusals = {r["packet"] for r in rejections["rows"]}
    last = max(refusals, default=-1)
    boundaries = {}

    def accepted(i):
        if rejections["omitted"] and i > last:
            return None
        return i not in refusals

    for i in sorted(set(ids) | changes.keys()):
        prior, current = labels[i-1], labels[i]
        boundaries[i] = dict(packet=i, prior=prior, current=current, accepted=accepted(i),
                             source_skip=step(prior[-1], current[0]),
                             inside_skip=step(*current) if len(current) == 2 else None)
        if i in changes:
            change = changes[i]
            if (change["offset"] > 96) != (i in ids):
                raise ValueError("length change disagrees with timestamp gaps")
            if (change["clock"] is None or accepted(i) is not None
                    and (change["clock"] == "rejected") == accepted(i)):
                raise ValueError("length change disagrees with rejection trace")
            boundaries[i]["change"] = change
    for index, (i, gap, evidence) in enumerate(zip(ids, track["gaps"], rejections.get("gap_packets", []),
                                                    strict=True)):
        edge = boundaries[i]
        decision = evidence["returning"]["accepted"]
        if (evidence["packet"] != i or len(edge["prior"])*PACKET != gap["prior_frames"]
                or edge["accepted"] not in (None, decision)
                or i in changes and (changes[i]["offset"] != gap["frames"]
                                     or (changes[i]["clock"] == "rejected") == decision)):
            raise ValueError("labelled gap disagrees with packet evidence")
        edge.update(gap=index, accepted=decision, offset=gap["frames"], wait_ns=gap["wait_ns"],
                    xrun_delta=gap["xrun_delta"], late_frames=evidence["returning"]["late_frames"],
                    mix_ends=[r["end"] for r in track["mix_returns"] if r.get("gap") == index])
    totals = dict(labelled=0, zero=0, unknown=0, skips=0, reversals=0)
    previous = None
    for packet in labels:
        for block in packet:
            totals["labelled" if isinstance(block, int) else block] += 1
            delta = step(previous, block)
            if delta:
                totals["skips" if delta > 0 else "reversals"] += 1
            previous = block
    if not totals["labelled"]:
        raise ValueError("no verified source labels")
    return dict(runs=runs, totals=totals, edges=list(boundaries.values()))


def match_mix(text, blocks, track, frames):
    """Only compare exact pre-gain samples adjacent to a measured mixer loss."""
    lines = [s for s in text.splitlines() if s.startswith(("system labelled mix", "system labelled loss"))]
    head = re.fullmatch(r"system labelled mix: (\d+) frames, (\d+) gaps, incomplete false",
                        lines[0] if lines else "")
    returns = track["mix_returns"]
    if (not head or not 0 < int(head[1]) == frames or not 0 <= int(head[2]) == len(returns) == len(lines)-1 <= 64):
        raise ValueError("missing or incomplete labelled mix")
    by_gap = {x["gap"]: x for x in blocks["edges"] if "gap" in x}
    result = []
    previous = -1
    for line, loss in zip(lines[1:], returns, strict=True):
        match = re.fullmatch(r"system labelled loss: (\d+) (\d+) (\d+|-) (\d+|-)", line)
        if not match:
            raise ValueError("malformed labelled loss")
        start, end = map(int, match.groups()[:2])
        before, after = (None if n == "-" else int(n) for n in match.groups()[2:])
        if (not previous < start < end <= frames or (start, end) != (loss["start"], loss["end"])
                or start == 0 and before is not None or end == frames and after is not None
                or any(n is not None and n >= FRAMES for n in (before, after))):
            raise ValueError("labelled loss disagrees with mixer coverage")
        previous = end
        skip = after-before-1 if before is not None and after is not None else None
        row = dict(start=start, end=end, before=before, after=after, source_skip=skip)
        if "gap" in loss:
            edge = by_gap.get(loss["gap"])
            if edge is None or end not in edge["mix_ends"]:
                raise ValueError("labelled loss has no matching raw gap")
            prior, current = edge["prior"][-1], edge["current"][0]
            row.update(packet=edge["packet"], gap=loss["gap"],
                       before_delta=before-prior-(PACKET-1) if before is not None and isinstance(prior, int) else None,
                       after_delta=after-current if after is not None and isinstance(current, int) else None)
        result.append(row)
    return result
