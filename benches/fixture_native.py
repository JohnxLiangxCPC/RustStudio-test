"""Inspect the first delivered block after each raw gap on fixed-period graphs."""
from collections import Counter
import re

from fixture_admission import labelled_blocks, review
from fixture_cadence import TRACKS, RATE, PACKET
from fixture_repeat import returning_blocks, source_evidence, matches, partition
from pipewire_cycles import packet_reasons, empty_span


def gaps(steps, track):
    edges = [row for row in steps["edges"] if "gap" in row]
    for i, (edge, gap) in enumerate(zip(edges, track["gaps"], strict=True)):
        if (edge["gap"] != i or edge["offset"] != gap["frames"] or edge["prior"] != gap["prior_frames"]
                or edge["driver"] != gap["driver_step"] or edge["wait_ns"] != gap["wait_ns"]
                or edge["xrun_delta"] != gap["xrun_delta"]):
            raise ValueError("inconsistent native gap order")
        yield edge, gap


def attach(text, name, steps, track):
    """Save discontinuity flags alongside the exact packet, before discarding the native log."""
    from pipewire_retry_recording import native_span

    indices = re.findall(rf"^{name} gap native: (\d+) packet (\d+) driver ", text, re.M)
    for (edge, gap), (index, packet) in zip(gaps(steps, track), indices, strict=True):
        if (int(index), int(packet)) != (edge["gap"], edge["packet"]):
            raise ValueError("native return packet moved")
        raw = dict(driver=edge["driver"], prior=edge["prior"], frames=edge["offset"])
        item = native_span(text, int(index), raw, name)
        if item["empty"] != gap.get("empty_span", dict(status=gap["empty"])):
            raise ValueError("native declaration changed")
        edge["native"] = dict(packet=int(packet), reasons=item["reasons"], available=item["available"])


def declaration(edge, gap, *, period=PACKET):
    native = edge["native"]
    prior, current = native["reasons"]
    left, right = native["available"]
    if native["packet"] != edge["packet"] or any(type(v) is not int or v < 0 for v in (left, right)):
        raise ValueError("invalid native return")
    for reasons in (prior, current):
        if packet_reasons("+".join(reasons) or "none", bool(reasons)) != reasons:
            raise ValueError("invalid discontinuity flags")
    status = gap["empty"]
    text = status
    if status == "positioned":
        span = gap["empty_span"]
        text = f'{span["chunks"]} chunks {span["frames"]} frames at {span["offset"]}'
    checked = empty_span(text, current, period, gap["frames"])
    if checked != gap.get("empty_span", dict(status=status)) or checked["status"] != status:
        raise ValueError("inconsistent EMPTY declaration")
    return checked


def overlap(rows, start, end):
    return sum(max(0, min(end, row["end"])-max(start, row["start"])) for row in rows)


def inspect(take):
    admission = review(take)
    tracks = take["cycles"] if take["stage"] == "complete" else take["packets"]
    period = take.get("numbered_period", PACKET)
    blocks = labelled_blocks(take, period=period)
    verified = matches(source_evidence(take, tracks["system"]))
    buckets, _ = partition([(0, RATE*60, "outside")], tracks, verified, take["capture"])
    result = dict(stage=take["stage"], mix=buckets["outside"], tracks={})
    for name in TRACKS:
        rows = []
        for edge, gap in gaps(take["fixture_steps"][name], tracks[name]):
            native = declaration(edge, gap, period=period)
            packet = edge["packet"]
            start = gap["start"] + gap["frames"]
            if (type(start) is not int or edge["width"] != period or edge["prior"] != period
                    or type(gap["frames"]) is not int or gap["frames"] <= 96):
                raise ValueError("invalid fixed-period return")
            row = dict(packet=packet, raw_end=start, gap_frames=gap["frames"], empty=native["status"],
                       reasons=edge["native"]["reasons"][1], accepted=edge["accepted"],
                       late_frames=edge["late_frames"], xrun_delta=edge["xrun_delta"], wait_ns=edge["wait_ns"])
            if name == "system":
                row["block"] = returning_blocks(blocks, packet, period=period)
            # Compare raw timestamps to both loss maps. A corrected packet can move or be refused.
            if 0 <= start <= RATE*60-period:
                row["missing_at_raw_end"] = {n: overlap(tracks[n]["mix_returns"], start, start+period)
                                             for n in TRACKS}
            rows.append(row)
        kinds = Counter((r["block"]["first"] if name == "system" else "unlabelled", r["empty"]) for r in rows)
        result["tracks"][name] = dict(rejected=admission[name]["rejected"], gaps=len(rows),
                                      returns=[dict(block=k, empty=s, count=v) for (k, s), v in sorted(kinds.items())],
                                      rows=rows)
    return result


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        result = inspect(json.loads(args.file.read_text()))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        parser.error("invalid or incomplete recorded returns")
    print(json.dumps(result, indent=2))
