"""Reconcile paired worker observations with independent follower counters and mixer evidence."""
import argparse
from collections import Counter
import json
from pathlib import Path

from full_hd_dispatch import shared_packet_lines
from full_hd_empty_schedule import compare


def verify_counts(take, entry, gaps):
    """Cross-check the central window and its two return edges without inventing missing samples."""
    for name, gap in gaps.items():
        i = entry["indices"][name]
        if "cycles" in take:
            window = gap["return_window"]
            delta = gap["xrun_delta"]
            returning = window["returning"]["delta"]
            following = window["following"]
            if following is not None:
                following = following["delta"]
        else:
            window = take["discontinuity"]["unaligned"]["local"]["windows"][name][i]
            delta, returning, following = (window[k] for k in ("gap_delta", "returning", "following"))
        if (delta != entry["xruns"][name] or returning != entry["returning"][name]
                or entry["following"] is not None and entry["following"][name] != following):
            raise ValueError("counter windows disagree")


def summarize(take):
    strict = take["stage"] == "complete"
    if (not strict and take["stage"] != "profile") or strict == ("discontinuity" in take):
        raise ValueError("inconsistent profile status")
    tracks = take["cycles" if strict else "packets"]
    if "shared_packet_lines" in take and shared_packet_lines(tracks) != take["shared_packet_lines"]:
        raise ValueError("incorrect shared packet totals")
    names = ("system", "microphone")
    expected = []
    for loss in take["aac_losses"]:
        indices = loss["inputs"]
        if any(len(indices.get(n, [])) != 1 for n in names):
            continue
        indices = {n: indices[n][0] for n in names}
        gaps = {n: tracks[n]["gaps"][i] for n, i in indices.items()}
        size = loss["frames"]
        if all(g["start"] == loss["start"] and g["shared_frames"] == g["prior_frames"] == g["frames"] == size
               for g in gaps.values()):
            expected.append((loss["start"], size, indices, gaps))
    frames = Counter()
    groups = Counter()
    for (start, size, indices, gaps), entry in zip(expected, take["one_packet"], strict=True):
        if (entry["start"], entry["frames"], entry["indices"]) != (start, size, indices):
            raise ValueError("decoded loss disagrees with single packet trace")
        frames["decoded"] += size
        if not entry["matched"]:
            frames["unmatched"] += size
            continue
        verify_counts(take, entry, gaps)
        if compare(entry["whole"], entry["before"], entry["after"]) != entry["change"]:
            raise ValueError("wrong scheduling comparison")
        frames["matched"] += size
        change = entry["change"]
        waits = []
        for gap in gaps.values():
            ns = gap["wait_ns"]
            long = None if ns is None else ns*48_000 >= size*10**9
            if gap["dispatch"]["waited_period"] is not long:
                raise ValueError("incorrect recorder wait threshold")
            waits.append(long)
        recorder = "unknown" if None in waits else ("neither", "one", "both")[sum(waits)]
        if entry["following"] is None:
            edges = "unknown"
        elif all(entry["returning"][n] > 0 and entry["following"][n] > 0 for n in names):
            edges = "two_rises"
        elif all(entry["xruns"][n] == entry["following"][n] == 0 for n in names):
            edges = "flat"
        else:
            edges = "other"
        groups[recorder, edges, change["server"]["wait_ns"], change["capture"]["wait_ns"]] += size
    if frames["decoded"] > take["capture"]["both"]:
        raise ValueError("single packet frames exceed shared loss")
    return dict(continuous_clock=strict, player_frames=take["player_frames"], shared=take["capture"]["both"],
                decoded=frames["decoded"], matched=frames["matched"], unmatched=frames["unmatched"],
                groups=[dict(recorder=r, xruns=x, server=s, capture=c, frames=n)
                        for (r, x, s, c), n in sorted(groups.items())])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        rows = json.loads(args.report.read_bytes())["takes"]
        print(json.dumps([summarize(t) for t in rows], indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
