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


def driver_group(take, entry, gap):
    """Use the system input consistently, preserving absent samples and controls."""
    size = entry["frames"]
    prior = take["preceding"]["system"][entry["indices"]["system"]]
    prev = (prior["wait_ns"] if prior and not prior["offset"]
            and prior["frames"] == prior["cycle"] == prior["driver"] == size else None)
    back = gap["wait_ns"]
    if prev is None or back is None:
        waits = "unknown"
    else:
        waits = ("neither", "prior", "return", "both")[
            (prev*48_000 >= size*10**9) + 2*(back*48_000 >= size*10**9)]
    spacing = (gap["dispatch"].get("spacing") or {}).get("gap")
    ns = spacing.get("input_ns") if spacing else None
    short = "unknown" if ns is None else "short" if ns*96_000 < size*10**9 else "ordinary"
    center, left, right = (entry["driver"][k] for k in ("gap", "before", "after"))
    for row in (center, left, right):
        if row is None:
            continue
        for key in ("through_signal", "until_next_tick"):
            lo, hi = row[key]["wait_ns"]
            if (any(type(n) is not int or n < 0 for n in (lo, hi) if n is not None)
                    or None not in (lo, hi) and lo > hi):
                raise ValueError("invalid server wait bounds")
    if None in (center, left, right):
        return waits, short, "unknown", "unknown", "unknown"

    def higher(key):
        lo = center[key]["wait_ns"][0]
        maxima = [side[key]["wait_ns"][1] for side in (left, right)]
        if lo is None or None in maxima:
            return "unknown"
        return "higher" if lo > max(maxima) else "not_proven"

    later = center["offset_ns"] > max(left["offset_ns"], right["offset_ns"])
    return (waits, short, "later" if later else "not_later",
            higher("through_signal"), higher("until_next_tick"))


def worker_coverage(gaps, edge):
    """Both inputs must report the same return edge relative to the worker span."""
    flags = []
    for gap in gaps.values():
        row = (gap.get("return_window") or {}).get(edge)
        flag = row.get("in_worker") if row is not None else None
        if flag is not None and type(flag) is not bool:
            raise ValueError("invalid worker coverage")
        flags.append(flag)
    if None in flags or gaps["system"].get("returning") is None:
        return "unknown"
    if gaps["system"]["returning"] != gaps["microphone"].get("returning"):
        return "unknown"
    if flags[0] != flags[1]:
        raise ValueError("inconsistent worker coverage")
    return "inside" if flags[0] else "outside"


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
    drivers = Counter()
    unmatched = []
    for (start, size, indices, gaps), entry in zip(expected, take["one_packet"], strict=True):
        if (entry["start"], entry["frames"], entry["indices"]) != (start, size, indices):
            raise ValueError("decoded loss disagrees with single packet trace")
        frames["decoded"] += size
        if not entry["matched"]:
            frames["unmatched"] += size
            coverage = {edge: worker_coverage(gaps, edge) if strict else "unknown"
                        for edge in ("returning", "following")}
            unmatched.append(dict(start=start, frames=size, **coverage))
            continue
        verify_counts(take, entry, gaps)
        if "driver" in entry:
            drivers[driver_group(take, entry, gaps["system"])] += 1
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
    result = dict(continuous_clock=strict, player_frames=take["player_frames"], shared=take["capture"]["both"],
                  decoded=frames["decoded"], matched=frames["matched"], unmatched=frames["unmatched"],
                  groups=[dict(recorder=r, xruns=x, server=s, capture=c, frames=n)
                          for (r, x, s, c), n in sorted(groups.items())])
    if unmatched:
        result["unmatched_windows"] = unmatched
    if drivers:
        result["driver_groups"] = [
            dict(waits=w, spacing=s, signal=d, through_signal=a, until_next_tick=b, events=n)
            for (w, s, d, a, b), n in sorted(drivers.items())]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        rows = json.loads(args.report.read_bytes())["takes"]
        print(json.dumps([summarize(t) for t in rows], indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
