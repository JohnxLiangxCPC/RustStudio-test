"""Time the actual returning packet without estimating a wake from runnable wait."""
from full_hd_return_order import bounds
from full_hd_wake import both_inside, delivery, earlier_ready, read_timing

RATE = 48_000
NS = 1_000_000_000


def describe(gap):
    dispatch = gap["dispatch"]
    h = dispatch["handoff_ns"]
    period = gap["prior_frames"]*NS
    wait = gap["wait_ns"]
    if (not period or any(type(v) is not int or v < 0 for v in h.values())
            or h["total"] != h["held"]+h["producer"]+h["consumer"]
            or h["delivery_step"] != h["dequeue_step"]+h["total"]-h["previous"]
            or wait is not None and (type(wait) is not int or wait < 0)):
        raise ValueError("inconsistent input dispatch times")
    row = dict(short_wait=None if wait is None else wait*RATE < period,
               dequeue_step_ns=h["dequeue_step"], delivery_step_ns=h["delivery_step"],
               handoff_ns=h["total"], consumer_ns=h["consumer"],
               handoff_reached_period=h["total"]*RATE >= period)
    if not gap.get("aligned") or gap["frames"] != gap["prior_frames"] or gap["returning"] != gap["before"]+2:
        return dict(state="unmatched", **row)
    order = dispatch.get("order")
    if not order or bounds(order, "exit_ns") is None or bounds(order, "dequeue_ns") is None:
        return dict(state="no_anchor", **row)
    timing = read_timing(gap, None, require_pair=False)
    if timing is None:
        return dict(state="no_wait_sample", **row)
    exit_time, dequeue = order["exit_ns"], order["dequeue_ns"]
    signal = order.get("return_input_ns")
    observed = delivery(gap, exit_time, dequeue)
    row.update(state=observed["state"], exit_to_dequeue_ns=timing["dequeue_minus_exit_ns"],
               final_poll_ns=dispatch["poll_ns"]["wait"])
    if signal is not None:
        row.update(exit_minus_signal_ns=observed["exit_minus_signal_ns"],
                   delivery_minus_signal_ns=[t+h["total"]-signal for t in dequeue])
    if "signal_to_awake_ns" in observed:
        row["wake_ns"] = observed["signal_to_awake_ns"]
        if observed["state"] == "ordered":
            row["delivery_minus_awake_ns"] = [t+h["total"] for t in observed["dequeue_minus_awake_ns"]]
    prior = order.get("prior_input_ns")
    if prior is not None:
        sample = dispatch["signals"]["preceding"]
        if (not sample or sample["cycle"] != gap["returning"]-1
                or sample["exit_minus_signal_ns"] != [t-prior for t in exit_time]):
            raise ValueError("unmatched prior signal")
        row["exit_minus_prior_ns"] = sample["exit_minus_signal_ns"]
        if signal is not None:
            if signal <= prior:
                raise ValueError("non-advancing input signals")
            row["signal_spacing_ns"] = signal-prior
            row["both_in_final"] = both_inside(exit_time, row["final_poll_ns"], prior, signal)
            ready = earlier_ready(dispatch, exit_time, prior, signal)
            if ready is not None:
                row["both_in_earlier_ready"] = ready["both_inside"]
    return row


def verify_summary(text, name, steps):
    """Check the CLI against the separate per-packet timings in trace order."""
    gaps = [e["delivery"] for e in steps["edges"] if "gap" in e]
    short = [(i, d) for i, d in enumerate(gaps) if d["short_wait"]]
    count = sum(d["handoff_reached_period"] for _, d in short)
    unavailable = sum(d["short_wait"] is None for d in gaps)
    prefix = f"{name} returning packets:"
    line = (f"{prefix} {len(short)} of {len(gaps)} traced gaps with runnable wait below prior duration, "
            f"{unavailable} unavailable")
    result = dict(short=len(short), reached=count, unavailable=unavailable)
    if short:
        index, peak = max(short, key=lambda row: row[1]["handoff_ns"])
        line += (f", {count} of those short waits with handoff at least prior duration, peak dequeue to delivery "
                 f"{peak['handoff_ns']} ns at gap {index} including {peak['consumer_ns']} ns after dispatch")
        result.update(gap=index, peak_ns=peak["handoff_ns"], consumer_ns=peak["consumer_ns"])
    if [s for s in text.splitlines() if s.startswith(prefix)] != ([line] if gaps else []):
        raise ValueError("returning packet summary disagrees with handoff trace")
    return result


def attach(steps, track):
    edges = [e for e in steps["edges"] if "gap" in e]
    for i, (e, gap) in enumerate(zip(edges, track["gaps"], strict=True)):
        if (e["gap"] != i or e["offset"] != gap["frames"] or e["prior"] != gap["prior_frames"]
                or e["wait_ns"] != gap["wait_ns"] or e["xrun_delta"] != gap["xrun_delta"]):
            raise ValueError("input gap order changed")
        e["delivery"] = describe(gap)
        observations = track.get("target_signals", {}).get("observations")
        if observations is not None:
            targets = []
            for row in observations:
                if row["gap"] != i:
                    continue
                if not gap["before"] < row["cycle"] <= gap["returning"]:
                    raise ValueError("xrun outside assigned gap")
                target = dict(from_return=row["cycle"]-gap["returning"], status=row["status"],
                              signal=row["signal"], delta=row["delta"], wake_ns=row["wake_ns"])
                for key, sample in gap["dispatch"].get("signals", {}).items():
                    if sample and sample.get("observed") == row["cycle"]:
                        notified = row["cycle"] - int(row["signal"] == "previous")
                        if sample["cycle"] != notified or sample["wake_ns"] != row["wake_ns"]:
                            raise ValueError("target signal disagrees with packet timing")
                        target["notification"] = key
                targets.append(target)
            e["delivery"]["targets"] = targets
