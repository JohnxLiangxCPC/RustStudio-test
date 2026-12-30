"""Compare input callbacks with the first valid mix frame after a connected loss."""
import argparse
import json

from lite_loss_lead import checked_windows
from lite_loss_onsets import locate
from lite_xrun_context import takes

RATE = 48_000
NS = 1_000_000_000


def frame_clock(windows):
    """Bound time from the first sample to its first frame in units of 1/48000 ns."""
    # Each frame position was rounded upward. All endpoints must be
    # compatible with a single origin, including the gaps between reads.
    first = windows[0]["start"]
    earliest, latest = 0, NS-1
    end = 0
    for i, w in enumerate(windows):
        start = w["offset_ns"]
        if start < end or not i and start:
            raise ValueError("invalid sample offsets")
        end = start + w["elapsed_ns"]
        for ns, frame in ((start, w["start"]), (end, w["start"]+w["frames"])):
            phase = ns*RATE - (frame-first)*NS
            earliest = max(earliest, phase)
            latest = min(latest, phase+NS-1)
    if earliest > latest:
        raise ValueError("sample offsets disagree with mix clock")
    return earliest, latest


def check_timing(windows, gap):
    if "callback_ns" not in gap:
        if gap["callback"] is not None or gap["delivery"] is not None or "delivery_lag_ns" in gap:
            raise ValueError("missing callback clock")
        return
    low, high = gap["callback_ns"]
    lag = gap["delivery_lag_ns"]
    if low > high or lag < 0:
        raise ValueError("invalid callback or delivery bounds")
    for key, delta in (("callback", 0), ("delivery", lag)):
        owner = next((j for j, w in enumerate(windows)
                      if w["offset_ns"] <= low+delta and high+delta < w["offset_ns"]+w["elapsed_ns"]), None)
        if owner != gap[key]:
            raise ValueError("callback or delivery in wrong sample")


def check_read(gap, blocks):
    """All inputs fetched by the same mix block share a target and a read."""
    timing = gap.get("mix")
    if timing is None:
        return
    if type(timing.get("accepted")) is not bool and timing.get("accepted") is not None:
        raise ValueError("invalid acceptance flag")
    if set(timing) == {"accepted"}:
        return
    if set(timing) != {"accepted", "block", "due_ns", "read_ns"}:
        raise ValueError("incomplete mixer observation")
    block, due, read = (timing[k] for k in ("block", "due_ns", "read_ns"))
    if (any(type(v) is not int for v in (block, due, read))
            or block < 0 or block != (gap["start"]+gap["frames"])//480*480
            or read < max(0, due)):
        raise ValueError("invalid mixer observation")
    if "callback_ns" not in gap:
        return
    low, high = gap["callback_ns"]
    for key, delta in (("target", due), ("read", read)):
        shift = gap["delivery_lag_ns"] + delta
        bounds = low+shift, high+shift
        prior = blocks.get((block, key), bounds)
        interval = max(bounds[0], prior[0]), min(bounds[1], prior[1])
        if interval[0] > interval[1]:
            raise ValueError(f"conflicting {key} times for one mix block")
        blocks[block, key] = interval


def compare(mix):
    windows = checked_windows(mix)
    if "callbacks" not in mix:
        raise ValueError("per-input callback measurements required")
    earliest, latest = frame_clock(windows)
    blocks = {}
    for name in ("system", "microphone"):
        trace = mix["callbacks"][name]
        if trace["omitted"]:
            raise ValueError("incomplete raw gap history")
        for gap in trace["gaps"]:
            a = gap["start"]
            b = a + gap["frames"]
            overlap = sum(max(0, min(b, y)-max(a, x)) for x, y in mix["loss_spans"][name])
            if b <= a or overlap != gap["overlap"]:
                raise ValueError("raw gap disagrees with mix overlap")
            check_timing(windows, gap)
            check_read(gap, blocks)

    for event in locate(mix):
        source, start, end = event["source"], event["start"], event["recovered_at"]
        entry = dict(source=source, start=start, frames=event["observed_frames"],
                     rising=event["rising"], onset=event["window"], recovery=event["recovery_window"])
        if end is None:
            yield dict(entry, status="cut_off")
            continue
        # The same mix position can occur twice after a clock reset. Avoid
        # selecting an arbitrary callback, even when one match looks exact.
        raw = [g for g in mix["callbacks"][source]["gaps"]
               if g["start"] < end and g["start"] + g["frames"] > start]
        if len(raw) != 1:
            yield dict(entry, status="ambiguous" if raw else "no_raw_gap")
            continue
        gap, = raw
        if gap["start"] != start or gap["frames"] != end-start:
            yield dict(entry, status="partial")
            continue
        if "mix" in gap:
            timing = gap["mix"]
            entry["accepted"] = timing["accepted"]
            if "block" in timing:
                entry.update(block=timing["block"], receipt_to_due_ns=timing["due_ns"],
                             receipt_to_read_ns=timing["read_ns"],
                             read_late_ns=timing["read_ns"]-timing["due_ns"])
        if "callback_ns" not in gap:
            yield dict(entry, status="no_clock")
            continue
        low, high = gap["callback_ns"]
        reference = (end - windows[0]["start"])*NS
        # Round the interval outward. Positive means after the frame's
        # position on the mix clock, not after a mixer processing deadline.
        delay = [(low*RATE-reference-latest)//RATE, -((reference+earliest-high*RATE)//RATE)]
        owner = gap["callback"]
        window = windows[owner] if owner is not None else None
        yield dict(entry, status="matched", callback=owner, delivery=gap["delivery"],
                   callback_minus_recovery_ns=delay, delivery_lag_ns=gap["delivery_lag_ns"],
                   sample_wait_ns=window["wait_ns"] if window else None,
                   sample_elapsed_ns=window["elapsed_ns"] if window else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=argparse.FileType("r", encoding="utf-8"))
    args = parser.parse_args()
    for row, line in enumerate(filter(str.strip, args.observations), 1):
        record = json.loads(line.removeprefix("::notice::LITE "))
        for take, (nice, mode, mix) in enumerate(takes(record), 1):
            for result in compare(mix):
                print(json.dumps(dict(row=row, take=take, nice=nice, mode=mode, **result)))
