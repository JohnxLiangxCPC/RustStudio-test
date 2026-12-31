"""Bound the poll containing a trailing EMPTY without choosing a duplicate clock."""
import argparse
import json
from pathlib import Path

from full_hd_empty_returns import INPUTS, summarize
from full_hd_repeat_report import audit, count
from full_hd_schedule import ROUNDING_NS


def poll(dispatch, end_from_target, next_log):
    """Work back from the unique return using all possible between-poll slack."""
    earlier = dispatch.get("earlier") or {}
    cb = earlier.get("callback") or {}
    parts = dispatch.get("poll_ns") or {}
    anchor = dispatch.get("callback_cycle_ns")
    if (dispatch.get("intervening") != 1 or cb.get("count") != 1 or cb.get("routes") != ["empty_sized"]
            or anchor is None or "before_first_ns" not in cb or "wait_ns" not in cb or "wait" not in parts):
        return None
    a, b = anchor
    if (type(a) is not int or type(b) is not int or not -(2**63) <= a <= b < 2**63
            or set(earlier) != {"callback"}
            or dispatch["counts"] != dict(with_callback=1, timeouts=0, interrupted=0)):
        raise ValueError("inconsistent preceding poll")
    final = sum(count(parts[k]) for k in ("before", "wait", "after"))
    slack = count(parts["between_polls"])
    wall = count(cb["wall_ns"])
    until_first = count(cb["before_first_ns"])
    until_return = count(cb["before_ns"])+count(cb["wait_ns"])
    if (until_return+count(cb["after_ns"]) != wall or wall != count(parts["intervening"])
            or not until_return <= until_first <= wall):
        raise ValueError("inconsistent elapsed callback time")
    # Only the last endpoint is rounded. The preceding poll can be anywhere
    # between its earliest and latest placements around the unobserved slack.
    base = end_from_target-final-wall
    low = base+a-slack-ROUNDING_NS
    high = base+b+ROUNDING_NS
    return dict(wait_return_ns=[low+until_return, high+until_return],
                first_callback_ns=[low+until_first, high+until_first],
                wait_return_minus_log_ns=[low+until_return-next_log-999, high+until_return-next_log])


def analyze(take):
    if take["stage"] == "complete" and "discontinuity" not in take:
        return None
    verified = audit(take)
    timers = take["driver_deadlines"]
    pairs = {p["repeat"]["offset_ns"]: p for p in summarize(take)["pairs"] if p["repeat"]}
    results = []
    for w in verified["timer_windows"]:
        start = w["offset_ns"]
        if start not in pairs or w["copies"] != [0, 3]:
            continue
        end = start+w["span_ns"]
        repeat, = [r for r in timers["repeats"] if start < r["offset_ns"] < end]
        if repeat.get("events") != [dict(recover=False, status="triggered", cycle_delta=0),
                                    dict(recover=True, status="finished", cycle_delta=0),
                                    dict(recover=False, status="finished", cycle_delta=1)]:
            continue
        target = repeat["offset_ns"]
        log = repeat["next_log_minus_target_ns"]
        polls = {n: poll(take["packets"][n]["gaps"][w["exact"][n]]["dispatch"], end-target, log)
                 for n in INPUTS}
        result = dict(target_ns=target, next_log_ns=[log, log+999], waits=w["waits"], xruns=w["xruns"], polls=polls)
        if "timeline" in timers:
            event, = [e for e in timers["timeline"] if e["offset_ns"] == target]
            if event["status"] != "finished" or "before" not in event:
                raise ValueError("unpaired graph recovery")
            if "ready_ns" in event:
                ready, finish = event["ready_ns"], event["finish_ns"]
                if (not event["start_ns"] <= ready <= finish <= log+999
                        or log-finish != event["next_log_minus_finish_ns"]
                        or repeat["log_minus_target_ns"]-event["start_ns"] != event["log_minus_start_ns"]):
                    raise ValueError("inconsistent driver recovery offsets")
                result.update(ready_ns=ready, finish_ns=finish)
        results.append(result)
    return dict(continuous_clock=False, rejected_windows=verified["windows"], matched=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps([analyze(t) for t in json.loads(args.report.read_bytes())["takes"]], indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
