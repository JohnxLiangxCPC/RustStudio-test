"""Separate the effects of reselection and the requested steady PipeWire period."""
import argparse
from collections import Counter
from fractions import Fraction
import json
from pathlib import Path

from preview_compare import natural
from preview_pressure import period_cases
from saved_player import order_cases
from saved_player_compare import measure
from worker_trace_pair import NODES


DENOMINATORS = dict(system="frames", microphone="frames", either="frames",
                    continuous_system="windows", continuous_microphone="windows",
                    system_xruns="observed_ns", mic_xruns="observed_ns", background_xruns="observed_ns",
                    server_wait_ns="observed_ns", capture_wait_ns="observed_ns",
                    recording_wait_ns="recording_ns")


def changes(pairs):
    result = {}
    for key, scale in DENOMINATORS.items():
        tally = Counter()
        for before, after in pairs:
            x = Fraction(before[key], before[scale])
            y = Fraction(after[key], after[scale])
            tally["lower" if y < x else "higher" if y > x else "same"] += 1
        result[key] = tally
    return result


def compare(rows):
    groups = {}
    observations = {}
    for row, (index, first) in zip(rows, order_cases(), strict=True):
        period, nice = period_cases()[index-1]
        slot = (index-1)//6
        owners = [sorted(NODES), []] if first else [[], sorted(NODES)]
        actual = tuple(natural(row[k]) for k in ("load_case", "save_player", "encoder_nice",
                                                 "server_slot", "encoder_slot"))
        if (row["stage"] != "complete" or row["hold_first"] is not first or row["owners"] != owners + [[]]
                or actual != (index, period, nice, slot, slot)):
            raise ValueError("mismatched period order trial")
        for selection, (locked, take) in enumerate(zip((first, not first), row["takes"], strict=True)):
            counts = measure(take, period, locked, extended=True)
            if counts["observed_ns"] < 3_300_000_000:
                raise ValueError("incomplete active clock observation")
            if (not natural(take["worker_cpus_at_open"])
                    or take["worker_cpus_at_open"] != natural(take["worker_cpus_at_stop"])):
                raise ValueError("unexpected capture worker placement")
            cell = (slot, nice, period, selection, locked)
            if cell in observations:
                raise ValueError("repeated recording condition")
            observations[cell] = counts
            group = f"{period}-nice{nice}-take{selection+1}-{'on' if locked else 'off'}"
            groups.setdefault(group, Counter()).update(counts)
    if len(observations) != 32 or len(groups) != 16 or any(g["takes"] != 2 for g in groups.values()):
        raise ValueError("incomplete recording matrix")

    comparisons = {}
    for period in (256, 512):
        for nice in (0, 10):
            # Compare within one CPU, then vary one dimension at a time.
            toggle, repeat = [], []
            for slot in (0, 1):
                for selection in (0, 1):
                    toggle.append([observations[slot, nice, period, selection, lock] for lock in (False, True)])
                for lock in (False, True):
                    repeat.append([observations[slot, nice, period, n, lock] for n in (0, 1)])
            comparisons[f"{period}-nice{nice}"] = dict(off_to_on=changes(toggle), first_to_second=changes(repeat))
    return dict(groups=groups, comparisons=comparisons)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(compare(json.loads(args.data.read_bytes())), indent=2))
    except (KeyError, TypeError, ValueError, OSError) as error:
        parser.error(str(error))
