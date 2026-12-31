"""Relate Lite saved holes to weak decoded stereo tones in matched playback trials."""
import argparse
from collections import Counter
from fractions import Fraction
import json
from pathlib import Path

from preview_compare import natural
from preview_pressure import period_cases
from recording_content import LEAD_IN, SHORT
from worker_trace_pair import NODES


ROUTES = ("system", "microphone")
MODES = ("continuous", "independent")
SIDES = ("left", "right")


def speaker_windows(tones, count):
    if set(tones) != set(ROUTES):
        raise ValueError("missing decoded tone")
    result = {}
    lengths = []
    for route in ROUTES:
        channels = tones[route]
        if set(channels) != set(SIDES):
            raise ValueError("missing speaker")
        for side in SIDES:
            indices = channels[side]
            if indices != sorted(set(indices)) or any(natural(i) >= count for i in indices):
                raise ValueError("invalid weak window indices")
            result[route, side] = set(indices)
        lengths.append([len(channels[side]) for side in SIDES])
    return result, lengths


def weak_sets(decoded, frames):
    """Rebuild exact positions instead of subtracting aggregate weak counts."""
    count = frames // SHORT
    expected = (frames + LEAD_IN + 47999) // 48000
    if natural(decoded["windows"]) != count or natural(decoded["segments"]) != expected:
        raise ValueError("unexpected decoded coverage")
    path = decoded["tone_path"]
    if set(path) != set(MODES) or set(decoded["weak"]) != set(MODES):
        raise ValueError("missing decode mode")
    result = {}
    for mode in MODES:
        result[mode], lengths = speaker_windows(path[mode], count)
        if lengths != decoded["weak"][mode]:
            raise ValueError("weak totals disagree with positions")
    return result


def measure(take, period, locked, *, extended=False, full_hd=False):
    if (take["steady_requested"] is not locked or not natural(take["encoder_progress"])
            or take["packets"] != [str(period)] * 2):
        raise ValueError("unexpected recording condition")
    decoded = take["decoded"]
    frames = natural(decoded["pictures"]) * 1600
    cuts = 30 if full_hd else 4 if extended else 1
    if not cuts * 48000 < frames + LEAD_IN <= (cuts+1) * 48000:
        raise ValueError("unexpected number of 30 fps cuts")
    if (full_hd or extended) and frames < (30 * cuts + 3) * 1600:
        raise ValueError("short extended recording")
    system, mic, shared = map(natural, take["holes"])
    either = system + mic - shared
    if shared > min(system, mic) or either > frames:
        raise ValueError("invalid overlap")
    weak = weak_sets(decoded, frames)
    # Round the cumulative video endpoint once at each cut. AAC remainders
    # carry across files even when the decoder restarts.
    restarts = [((i * 48000 + 1023) // 1024) * 1024 - LEAD_IN for i in range(1, cuts+1)]
    result = Counter(frames=frames, system=system, microphone=mic, shared=shared, either=either,
                     windows=frames//SHORT, with_loss=int(either > 0), takes=1)
    for route in ROUTES:
        for mode in MODES:
            left, right = [weak[mode][route, side] for side in SIDES]
            result[f"{mode}_{route}"] = len(left | right)
            result[f"{mode}_{route}_both"] = len(left & right)
        for side in SIDES:
            joined, separate = [weak[mode][route, side] for mode in MODES]
            for label, indices in (("independent_only", separate-joined), ("continuous_only", joined-separate)):
                result[label] += len(indices)
                for cut, restart in enumerate(restarts, 1):
                    overlap = sum(i*SHORT < restart+1024 and (i+1)*SHORT > restart for i in indices)
                    result[label+"_near_cut"] += overlap
                    if extended or full_hd:
                        result[f"{label}_cut{cut}"] += overlap
    sample = take["sample"]
    if not natural(sample["cycles"]) or natural(sample["repeated"]) >= sample["cycles"]:
        raise ValueError("invalid clock counters")
    for name in ("system", "mic", "background"):
        result[name+"_xruns"] = natural(sample["xruns"][name])
    for name in ("observed_ns", "server_wait_ns", "capture_wait_ns", "repeated"):
        result[name] = natural(sample[name])
    worker = take["recording_worker"]
    result["recording_ns"] = natural(worker["elapsed_ns"])
    result["recording_wait_ns"] = natural(worker["wait_ns"])
    if not result["recording_ns"] or not result["observed_ns"]:
        raise ValueError("empty sampling interval")
    return result


def compare(rows):
    totals = {}
    pairs = {}
    for index, (row, (period, nice)) in enumerate(zip(rows, period_cases(), strict=True)):
        slot = index // 6
        values = tuple(natural(row[k]) for k in ("load_case", "save_player", "encoder_nice",
                                                  "server_slot", "encoder_slot"))
        if (row["stage"] != "complete" or values != (index+1, period, nice, slot, slot)
                or row["owners"] != [[], sorted(NODES), []]):
            raise ValueError("incomplete or mixed recording trials")
        for locked, take in zip((False, True), row["takes"], strict=True):
            counts = measure(take, period, locked)
            pairs.setdefault((slot, nice, locked), {})[period] = counts
            totals.setdefault(period, Counter()).update(counts)
    if len(pairs) != 8 or any(set(v) != {128, 256, 512} for v in pairs.values()):
        raise ValueError("expected eight matched recording groups")
    changes = {}
    for a, b in ((128, 256), (128, 512), (256, 512)):
        tests = changes[f"{a}-{b}"] = {}
        for key in ("system", "microphone", "either", "continuous_system", "continuous_microphone"):
            denom = "windows" if key.startswith("continuous_") else "frames"
            tally = Counter()
            for series in pairs.values():
                x, y = (Fraction(series[p][key], series[p][denom]) for p in (a, b))
                tally["lower" if y < x else "higher" if y > x else "same"] += 1
            tests[key] = tally
    return dict(totals=totals, changes=changes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(compare(json.loads(args.data.read_bytes())), indent=2))
    except (KeyError, ValueError, TypeError, OSError) as error:
        parser.error(str(error))
