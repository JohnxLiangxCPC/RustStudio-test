"""Audit edited MP4 playback against continuous decoding and fresh AAC starts."""
import argparse
from collections import Counter
import json
import math
from pathlib import Path

from preview_compare import natural
from recording_content import LEAD_IN, SHORT
from saved_player_compare import NODES, ROUTES, SIDES, measure, speaker_windows, weak_sets
from seek_frames import checkpoints


def amplitude(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid amplitude")
    return value


def audit(take, frames):
    decoded = take["decoded"]
    edits = decoded["edits"]
    cuts = decoded["cold"]["cuts"]
    if len(edits) != 31 or len(cuts) != 30:
        raise ValueError("expected thirty Full HD cuts")
    total = frames + LEAD_IN
    seeks = peak = padding = 0
    for i, segment in enumerate(edits):
        start = i*48000
        length = min(total-start, 48000)
        packets = (length-padding+1023)//1024
        tail = padding+packets*1024-length
        leading = 3072-padding if i else 0
        targets = len(checkpoints(length//1600))
        fields = ("start", "frames", "audio_packets", "padding", "leading", "seeks")
        if (tuple(natural(segment[k]) for k in fields) != (start, length, packets, tail, leading, targets)
                or not amplitude(segment["first_peak"]) <= amplitude(segment["peak"]) <= .001):
            raise ValueError("invalid MP4 presentation")
        if i:
            # The history-free path starts at the first *new* AAC packet.
            cut = cuts[i-1]
            end_trim = tail if i == len(cuts) else 0
            if (tuple(natural(cut[k]) for k in ("file", "start", "frames"))
                    != (i+1, start+padding-LEAD_IN, packets*1024-end_trim)
                    or amplitude(cut["edited_peak"]) > segment["peak"]):
                raise ValueError("restart disagrees with MP4 edit")
            for key in ("first_peak", "rest_peak", "rms"):
                amplitude(cut[key])
        seeks += targets
        peak = max(peak, segment["peak"])
        padding = tail
    if take["presentation"] != dict(frames=total, seeks=seeks, peak=peak, last=length,
                                     last_window=[leading, leading+length]):
        raise ValueError("inconsistent saved presentation")
    return cuts


def windows(decoded, frames, cuts):
    modes = weak_sets(decoded, frames)
    cold, _ = speaker_windows(decoded["cold"]["weak"], frames//SHORT)
    result = {}
    for route in ROUTES:
        reference = modes["continuous"]
        edited = modes["independent"]

        def positions(values):
            return {(side, index) for side in SIDES for index in values[route, side]}

        def count(items):
            return len({i for _, i in items})

        joined = positions(reference)
        fresh = positions(cold)
        played = positions(edited)
        removed = (fresh-played)-joined
        added = (played-fresh)-joined
        near = set()
        affected = 0
        for cut in cuts:
            start = cut["start"]
            hits = {(side, i) for side, i in removed
                    if i*SHORT < start+1024 and (i+1)*SHORT > start}
            near.update(hits)
            affected += bool(hits)
        result[route] = Counter(continuous=count(joined), cold=count(fresh), edited=count(played),
                                removed=count(removed), removed_sides=len(removed), removed_near=count(near),
                                removed_near_sides=len(near), cuts_affected=affected,
                                added=count(added), added_sides=len(added),
                                shared_extra=count((fresh & played)-joined),
                                missing_reference=count(joined-played))
    return result


def compare(rows):
    totals = {k: Counter() for k in ROUTES}
    records = []
    for row, first in zip(rows, (False, True), strict=True):
        owners = [sorted(NODES), []] if first else [[], sorted(NODES)]
        fields = ("load_case", "save_player", "encoder_nice", "server_slot", "encoder_slot")
        if (row["stage"] != "complete" or row["hold_first"] is not first or row["owners"] != owners + [[]]
                or row["full_hd_pair"] is not True or row["aac_edits"] is not True
                or tuple(natural(row[k]) for k in fields) != (4, 512, 10, 0, 0)):
            raise ValueError("unexpected edited recording trial")
        for take, locked in zip(row["takes"], (first, not first), strict=True):
            metrics = measure(take, 512, locked, full_hd=True)
            if dict(metrics) != take["metrics"] or metrics["observed_ns"] < 27_300_000_000:
                raise ValueError("recording counters changed")
            cuts = audit(take, metrics["frames"])
            tones = windows(take["decoded"], metrics["frames"], cuts)
            for k in ROUTES:
                totals[k].update(tones[k])
            records.append(dict(steady=locked, tones=tones, cuts=len(cuts), seeks=take["presentation"]["seeks"],
                                holes=take["holes"], xruns=take["sample"]["xruns"],
                                peak=take["presentation"]["peak"],
                                max_cold=max(c["first_peak"] for c in cuts),
                                max_edited=max(c["edited_peak"] for c in cuts),
                                lower=sum(c["edited_peak"] < c["first_peak"] for c in cuts),
                                higher=sum(c["edited_peak"] > c["first_peak"] for c in cuts)))
    return dict(totals=totals, takes=records)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(compare(json.loads(args.data.read_bytes())), indent=2))
    except (KeyError, TypeError, ValueError, OSError) as error:
        parser.error(str(error))
