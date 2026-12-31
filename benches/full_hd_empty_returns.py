"""Match paired trailing EMPTY callbacks to decoded loss and local profiler bounds."""
import argparse
import json
import math
from pathlib import Path


INPUTS = ("system", "microphone")


def trailing(gap):
    size = gap["prior_frames"]
    if (size <= 0 or gap["frames"] != 2*size or gap["shared_frames"] != gap["frames"]
            or gap["empty"] != "positioned"):
        return False
    span = gap["empty_span"]
    return (span["chunks"] == 1 and span["offset"] == span["frames"] == size
            and span["overlap"] == span["uncovered"] == size and span["trailing"] == 0)


def waits(gap):
    """Never interpret aggregated callback waits as a single observation."""
    data = gap["dispatch"]
    cb = (data.get("earlier") or {}).get("callback") or {}
    earlier = None
    if (data.get("intervening") == 1 and cb.get("count") == 1
            and cb.get("routes") == ["empty_sized"]):
        earlier = cb.get("wait_ns")
    final = (data.get("poll_ns") or {}).get("wait")
    runnable = gap.get("wait_ns")
    for value in (earlier, final, runnable):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("invalid EMPTY wait")
    result = dict(earlier_ns=earlier, final_ns=final, runnable_ns=runnable)
    if "waits_ns" in cb:
        values = cb["waits_ns"]
        if (not 2 <= len(values) <= 8 or len(values) != cb["count"]
                or any(type(ns) is not int or not 0 <= ns < 2**32-1 for ns in values)
                or sum(values) != cb["wait_ns"]):
            raise ValueError("invalid archived callback waits")
        result["callbacks"] = [dict(route=route, wait_ns=ns)
                               for route, ns in zip(cb["routes"], values, strict=True)]
    return result


def decoded_halves(loss):
    """Never reconstruct per-half levels from the RMS of the whole loss."""
    if "empty_windows" not in loss:
        return None
    a, b = loss["empty_windows"]
    whole = loss["missing"]
    size = loss["frames"]//2
    if (not size or 2*size != loss["frames"] or a["frames"] != size or b["frames"] != size
            or a["start"] != loss["start"] or b["start"] != loss["start"]+size
            or (a["marked"], b["marked"]) != ("neither", "both")):
        raise ValueError("wrong trailing EMPTY split")
    for part, n in ((a, size), (b, size), (whole, 2*size)):
        if (not 0 <= part["restart_frames"] <= n or not math.isfinite(part["max_difference"])
                or part["max_difference"] < 0):
            raise ValueError("invalid decoder restart evidence")
        for mode in ("independent", "continuous"):
            levels = part[mode]["rms"]
            if len(levels) != 2 or any(v < 0 or not math.isfinite(v) for v in levels):
                raise ValueError("invalid stereo RMS")
    if (a["restart_frames"] + b["restart_frames"] != whole["restart_frames"]
            or max(a["max_difference"], b["max_difference"]) != whole["max_difference"]):
        raise ValueError("inconsistent decoder restarts")
    for mode in ("independent", "continuous"):
        for left, right, total in zip(a[mode]["rms"], b[mode]["rms"], whole[mode]["rms"], strict=True):
            if not math.isclose(math.hypot(left, right), math.sqrt(2)*total, rel_tol=1e-12):
                raise ValueError("inconsistent EMPTY energy")
    holes = [x.get("buffered_holes") for x in (a, b, loss)]
    if any(v is not None for v in holes):
        if (any(type(v) is not int for v in holes) or not 0 <= holes[0] <= size
                or not 0 <= holes[1] <= size or holes[0]+holes[1] != holes[2]):
            raise ValueError("inconsistent buffered holes")
    return dict(unmarked=a, marked=b)


def summarize(take):
    """Pair only identical mix ranges and retain rejected clocks as rejected."""
    strict = take["stage"] == "complete"
    if (not strict and take["stage"] != "profile") or strict == ("discontinuity" in take):
        raise ValueError("inconsistent capture status")
    tracks = take["cycles" if strict else "packets"]
    details = take.get("discontinuity", {}).get("unaligned", {}).get("repeat_details", [])
    selected = {}
    for name in INPUTS:
        by_span = {}
        for index, gap in enumerate(tracks[name]["gaps"]):
            if not trailing(gap):
                continue
            key = gap["start"], gap["frames"]
            if key in by_span:
                raise ValueError("ambiguous double loss")
            by_span[key] = index, gap
        selected[name] = by_span
    pairs = []
    for start, frames in sorted(selected["system"].keys() & selected["microphone"].keys()):
        rows = {name: selected[name][start, frames] for name in INPUTS}
        indices = {name: i for name, (i, _) in rows.items()}
        decoded = [loss for loss in take["aac_losses"] if (loss["start"], loss["frames"]) == (start, frames)]
        if len(decoded) != 1 or decoded[0]["inputs"] != {k: [i] for k, i in indices.items()}:
            raise ValueError("no unique decoded loss at EMPTY pair")
        matched = [w for w in details if w["exact"] == indices]
        if len(matched) > 1:
            raise ValueError("ambiguous repeated clock window")
        row = dict(start=start, frames=frames, indices=indices,
                   waits={name: waits(gap) for name, (_, gap) in rows.items()}, repeat=None)
        row["decoded"] = decoded_halves(decoded[0])
        if matched:
            w, = matched
            if (not w["unique"] or w["span"] != w["position"] or w["omitted"]
                    or any(w["partial"][n] or g["driver_step"] != w["span"]
                           or g["prior_frames"]+frames != w["span"] for n, (_, g) in rows.items())):
                raise ValueError("inconsistent local repeat bounds")
            row["repeat"] = dict(offset_ns=w["offset_ns"], span_ns=w["span_ns"], xruns=w["xruns"])
        pairs.append(row)
    return dict(continuous_clock=strict, candidates={k: len(v) for k, v in selected.items()}, pairs=pairs)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.report.read_bytes())
        print(json.dumps([summarize(t) for t in data["takes"]], indent=2))
    except (OSError, KeyError, ValueError, TypeError) as error:
        parser.error(str(error))
