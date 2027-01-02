"""Cross-check intact control increments against the independent full follower timelines."""
from collections import Counter

from fixture_cadence import TRACKS
from fixture_gap_audit import audit, wait_band
from fixture_intact import OFFSETS
from fixture_load import contrast

STATES = ("continuous", "covered")
EXCLUDED = ("outside", "unmatched", "missing", "admission", "timing", "clock")


def counts(track, cycle, owner):
    rises = [r for r in track["rises"] if r["first"] < cycle <= r["last"]]
    if not rises:
        return 0
    row, = rises
    if (row["first"] != cycle-1 or row["last"] != cycle or row.get("gaps") != owner
            or type(row["delta"]) is not int or row["delta"] <= 0):
        raise ValueError("ambiguous or misassigned follower transition")
    return row["delta"]


def check(take, item, used):
    tracks = take["cycles"]
    n = take["numbered_period"]
    slot = None
    if set(item["intact"]) != set(OFFSETS) or item["frames"] != n:
        raise ValueError("incomplete control set")
    for name in TRACKS:
        index = item["indices"][name]
        track = tracks[name]
        gap = track["gaps"][index]
        left = gap["before"]
        if (not gap["aligned"] or gap["returning"] != left+2 or slot not in (None, left)
                or gap["start"] != item["start"] or gap["frames"] != gap["prior_frames"]
                or gap["frames"] != n or gap["shared_frames"] != n):
            raise ValueError("inconsistent shared gap")
        slot = left
        a, b = (counts(track, left+j, [index]) for j in (1, 2))
        if (item["returning"][name] != b or item["xruns"][name] != a+b or gap["xrun_delta"] != a+b):
            raise ValueError("wrong central xrun count")

    for key, shift in OFFSETS.items():
        row = item["intact"][key]
        if row["state"] in EXCLUDED and len(row) == 1:
            continue
        if row["state"] not in STATES:
            raise ValueError("unqualified control")
        start = item["start"]+(shift-1)*n
        for name in TRACKS:
            track = tracks[name]
            if not 0 <= start < start+3*n <= 60*48_000 or any(
                    m["start"] < start+3*n and m["end"] > start for m in track["mix_returns"]):
                raise ValueError("control overlaps loss")
            for j, edge in enumerate(("first", "second"), 1):
                cycle = slot+shift+j
                value = row[edge][name]
                if (type(value) is not int or counts(track, cycle, []) != value
                        or shift == 2 and j == 1 and item["following"] is not None
                        and item["following"][name] != value):
                    raise ValueError("wrong control xrun count")
                # Two nearby gaps can refer to the same control cycle.
                used[name][cycle] = value
        if row["wait_ns"] is not None:
            for worker in ("server", "capture"):
                wait_band(row["wait_ns"][worker], n)


def summarize(take):
    verified = audit(take)
    if take["stage"] != "complete":
        return dict(stage=take["stage"], verified=False)
    used = {name: {} for name in TRACKS}
    groups = {key: Counter() for key in OFFSETS}
    waits = {worker: Counter() for worker in ("server", "capture")}
    matched = 0
    centers = set()
    expected = []
    n = take["numbered_period"]
    for loss in take["aac_losses"]:
        if loss["frames"] != n or any(len(loss["inputs"].get(k, [])) != 1 for k in TRACKS):
            continue
        indices = {k: loss["inputs"][k][0] for k in TRACKS}
        gaps = [take["cycles"][k]["gaps"][i] for k, i in indices.items()]
        if all(g["start"] == loss["start"] and g["frames"] == g["prior_frames"] == g["shared_frames"] == n
               for g in gaps):
            expected.append((loss["start"], indices))
    for item, identity in zip(take["one_packet"], expected, strict=True):
        if (item["start"], item["indices"]) != identity or item["frames"] != n:
            raise ValueError("wrong decoded packet identity")
        if not item["matched"]:
            continue
        if item["start"] in centers:
            raise ValueError("duplicate gap")
        centers.add(item["start"])
        check(take, item, used)
        matched += item["frames"]
        for key, row in item["intact"].items():
            groups[key][row["state"]] += 1
            if row["state"] in STATES:
                for edge in ("first", "second"):
                    rises = [n for n in TRACKS if row[edge][n]]
                    if rises:
                        groups[key][edge+"_"+("both" if len(rises) == 2 else rises[0])] += 1
        for worker in waits:
            middle = item["whole"]
            sides = [item["intact"][side].get("wait_ns") for side in ("before", "after")]
            if not middle or not all(sides):
                verdict = "unknown"
            else:
                verdict = contrast(middle[worker]["wait_ns"], *(s[worker] for s in sides))
            waits[worker][verdict] += 1
    charges = {k: sum(values.values()) for k, values in used.items()}
    if matched > verified["mix"]["shared"] or any(
            charges[n] > take["period_workers"]["xruns"][n] for n in TRACKS):
        raise ValueError("controls exceed observed totals")
    return dict(stage=take["stage"], verified=True, matched_frames=matched, controls=groups,
                unique_xruns=charges, waits=waits)


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        result = summarize(json.loads(args.file.read_bytes()))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        parser.error("incomplete or invalid control observations")
    print(json.dumps(result, indent=2))
