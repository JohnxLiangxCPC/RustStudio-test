"""Measure source and timestamp advances across raw stereo silence in locked fixtures."""
from fixture_admission import labelled_blocks
from fixture_cadence import PACKET
from numbered_blocks import step


def brackets(blocks, edges, rejected):
    """Only use immediately adjacent labels. A delivery is independent of admission."""
    changes = {}
    for e in edges:
        p = e["packet"]
        if (type(p) is not int or not 0 < p < len(blocks) or p in changes or type(e["offset"]) is not int
                or e["prior"] != PACKET or e["width"] != PACKET):
            raise ValueError("invalid fixed-width timestamp edge")
        changes[p] = e["offset"]
    i = 0
    while i < len(blocks):
        if blocks[i] != "zero":
            i += 1
            continue
        first = i
        while i < len(blocks) and blocks[i] == "zero":
            i += 1
        frames = (i-first)*PACKET
        row = dict(packet=first, frames=frames, rejected=sum(p in rejected for p in range(first, i)),
                   source=None, timestamp=None, difference=None)
        if first and i < len(blocks):
            row["source"] = step(blocks[first-1], blocks[i])
            row["timestamp"] = frames+sum(changes.get(p, 0) for p in range(first, i+1))
            if row["source"] is not None:
                row["difference"] = row["source"]-row["timestamp"]
            row["refused_neighbor"] = first-1 in rejected or i in rejected
        yield row


def compare(take):
    blocks = labelled_blocks(take)
    stereo = take["stereo_returns"]["system"]
    trace = take["rejections"]["system"]
    if not stereo["complete"] or trace["omitted"]:
        raise ValueError("incomplete stereo history")
    refused = {r["packet"] for r in trace["rows"]}
    retained = set()
    for row in stereo["returns"] + stereo["other_runs"]:
        first, count = row["packet"], row["count"]
        if type(first) is not int or type(count) is not int or first < 0 or not 0 < count <= len(blocks)-first:
            raise ValueError("invalid stereo range")
        for p in range(first, first+count):
            if p in retained:
                raise ValueError("duplicate stereo packet")
            retained.add(p)
    zeros = {p for p, block in enumerate(blocks) if block == "zero"}
    if (retained != zeros-refused or len(zeros) != stereo["raw_stereo"]
            or len(zeros & refused) != stereo["rejected_stereo"]):
        raise ValueError("raw silence disagrees with admission")
    return list(brackets(blocks, take["fixture_steps"]["system"]["edges"], refused))


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(json.loads(args.file.read_text()))))
