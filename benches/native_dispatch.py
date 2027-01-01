"""Keep per-gap thread CPU brackets separate from Linux schedstat deltas."""
import re

from native_capture import TRACKS, count
from native_polls import collect_polls, partition


NUMBER = r"([0-9]{1,20})"
SCHED = rf"elapsed {NUMBER} ns, CPU {NUMBER} ns, runnable wait {NUMBER} ns, timeslices {NUMBER}"
CPU = rf"CPU {NUMBER} ns in {NUMBER} to {NUMBER} ns"


def readings(text, name, label, pattern, keys, length):
    lines = [line for line in text.splitlines() if line.startswith(f"{name} gap {label}:")]
    if len(lines) != length:
        raise ValueError(f"wrong {label} sample count")
    result = []
    for i, line in enumerate(lines):
        prefix = f"{name} gap {label}: {i} "
        if line == prefix + "unavailable":
            result.append(None)
            continue
        match = re.fullmatch(prefix + pattern, line)
        if not match:
            raise ValueError(f"invalid {label} observation")
        result.append(dict(zip(keys, map(int, match.groups()), strict=True)))
    return result


def check_samples(scheduler, clock):
    for reading, fields in ((scheduler, {"elapsed_ns", "runtime_ns", "wait_ns", "timeslices"}),
                            (clock, {"cpu_ns", "lower_ns", "upper_ns"})):
        if reading is not None and (set(reading) != fields or any(
                not count(v) or v >= 2**64 for v in reading.values())):
            raise ValueError("invalid worker counters")
    if scheduler is not None and not scheduler["elapsed_ns"]:
        raise ValueError("empty dispatch interval")
    if clock is not None and (not clock["upper_ns"] or max(clock["cpu_ns"], clock["lower_ns"]) > clock["upper_ns"]):
        raise ValueError("inconsistent worker clock bounds")


def handoff_samples(text, name, count):
    scheduler = readings(text, name, "dispatch", SCHED,
                         ("elapsed_ns", "runtime_ns", "wait_ns", "timeslices"), count)
    buffers = readings(text, name, "buffer",
                       rf"prior {NUMBER} frames held {NUMBER} ns, next dequeue {NUMBER} ns after return",
                       ("frames", "held", "after"), count)
    handoffs = readings(text, name, "handoff",
                        rf"prior producer {NUMBER} ns consumer {NUMBER} ns, next held {NUMBER} ns "
                        rf"producer {NUMBER} ns consumer {NUMBER} ns",
                        ("producer", "consumer", "held", "sent", "received"), count)
    return scheduler, buffers, handoffs


def handoff(buf, send):
    """Reconstruct both deliveries on one recorder clock, including batched packets."""
    prior = buf["held"] + send["producer"] + send["consumer"]
    queue = send["held"] + send["sent"]
    total = queue + send["received"]
    step = buf["held"] + buf["after"]
    dispatch = buf["after"] + queue
    delivered = step + total - prior
    if (send["producer"] > buf["after"] and send["producer"] != dispatch) or delivered < 0:
        raise ValueError("out-of-order audio handoff")
    return dict(dequeue_step=step, previous=prior, delivery_step=delivered,
                held=send["held"], producer=send["sent"], consumer=send["received"], total=total)


def collect(text, edges, *, include_earlier=False):
    traces = {}
    for name in TRACKS:
        raw = edges[name]
        scheduler, buffers, handoffs = handoff_samples(text, name, len(raw))
        clock = readings(text, name, "worker", CPU, ("cpu_ns", "lower_ns", "upper_ns"), len(raw))
        polls = collect_polls(text, name, raw, buffers, handoffs, include_earlier=include_earlier)
        traces[name] = []
        for edge, sched, cpu, (poll, earlier) in zip(raw, scheduler, clock, polls, strict=True):
            check_samples(sched, cpu)
            if (sched and sched["wait_ns"]) != edge["wait_ns"]:
                raise ValueError("worker wait changed between observations")
            traces[name].append(dict(start=edge["start"], frames=edge["frames"], prior_frames=edge["prior_frames"],
                                     scheduler=sched, clock=cpu, poll=poll))
            if include_earlier:
                index = len(traces[name])-1
                traces[name][-1]["earlier"] = earlier
                traces[name][-1]["handoff_ns"] = handoff(buffers[index], handoffs[index])
    return traces


def summarize(row):
    """Count a packet once per input even when its mixer loss has several parts."""
    if set(row["dispatch"]) != set(TRACKS):
        raise ValueError("missing dispatch track")
    result = {}
    has_polls = any("poll" in gap for gaps in row["dispatch"].values() for gap in gaps)
    for name in TRACKS:
        gaps = row["dispatch"][name]
        if len(gaps) > 64:
            raise ValueError("too many dispatch samples")
        items = result[name] = []
        for i, gap in enumerate(gaps):
            if (type(gap["start"]) is not int or not all(count(gap[k]) and gap[k] > 0 for k in
                                                        ("frames", "prior_frames"))):
                raise ValueError("invalid packet interval")
            sched, clock = gap["scheduler"], gap["clock"]
            check_samples(sched, clock)
            # The thread clock brackets and schedstat sample different instants.
            # Runnable time may already overlap this non-running interval.
            bounds = None
            if clock is not None:
                bounds = [max(0, clock[k] - clock["cpu_ns"]) for k in ("lower_ns", "upper_ns")]
            items.append(dict(gap=i, missing=0, cpu_ns=clock and clock["cpu_ns"],
                              off_cpu_ns=bounds, wait_ns=sched and sched["wait_ns"]))
            if has_polls:
                if "poll" not in gap:
                    raise ValueError("missing poll observation")
                items[-1]["poll_ns"] = partition(gap["poll"])
                if gap["poll"] is not None:
                    items[-1]["intervening"] = gap["poll"]["intervening_polls"]
                    items[-1]["counts"] = gap["poll"]["counts"]
        for run in row["capture"][name]:
            if run["status"] != "unique":
                continue
            i = run["index"]
            if not count(i) or i >= len(gaps):
                raise ValueError("missing dispatch sample")
            gap = gaps[i]
            if (gap["start"] != run["start"] - run["offset"] or gap["frames"] != run["frames"]
                    or gap["prior_frames"] != run["prior_frames"] or items[i]["wait_ns"] != run["wait_ns"]):
                raise ValueError("dispatch and mixer traces disagree")
            items[i]["missing"] += run["end"] - run["start"]
    return result


def verify_summary(text, dispatch, capture, shared):
    """Recompute the CLI peak independently from actual missing mixer positions."""
    expected, polls = [], []
    measured = summarize(dict(dispatch=dispatch, capture=capture))
    for source, label in zip(TRACKS, ("System audio", "Microphone"), strict=True):
        totals = [0, 0]
        covered = [0, 0]
        peaks = [None, None]
        for run in capture[source]:
            start, end = run["start"], run["end"]
            both = len(shared.intersection(range(start, end)))
            for k, frames in enumerate((end-start-both, both)):
                totals[k] += frames
                if not frames or run["status"] != "unique":
                    continue
                sample = measured[source][run["index"]]
                if sample["off_cpu_ns"] is None:
                    continue
                covered[k] += frames
                low, high = sample["off_cpu_ns"]
                candidate = (low, -run["index"], high, sample["cpu_ns"])
                if peaks[k] is None or candidate[:2] > peaks[k][:2]:
                    peaks[k] = candidate
        for k, kind in enumerate(("single-input", "shared")):
            if peaks[k] is not None:
                low, negated, high, cpu = peaks[k]
                expected.append(f"{label} worker CPU timing covered {covered[k]} of {totals[k]} {kind} missing frames. "
                                f"Largest lower bound at gap {-negated} with {low} to {high} ns off CPU and {cpu} ns on CPU.")
                sample = dispatch[source][-negated].get("poll")
                if sample is None:
                    continue
                first, final = sample["until_first_process_ns"], sample["until_dequeue_ns"]
                prefix = (f"{label} {kind} loss at gap {-negated} from dispatch to dequeue. "
                          f"Before final poll {sample['before_final_poll_ns']} ns ({sample['intervening_polls']} intervening polls), ")
                if first is None:
                    polls.append(prefix + f"final poll to dequeue {final} ns.")
                else:
                    wait = measured[source][-negated]["poll_ns"].get("wait")
                    detail = "" if wait is None else f" (including {wait} ns in event wait)"
                    polls.append(prefix + f"until first audio callback {first} ns{detail}, then {final-first} ns to dequeue.")
    if [line for line in text.splitlines() if " from dispatch to dequeue." in line] != polls:
        raise ValueError("incorrect worker poll summary")
    actual = [line for line in text.splitlines() if "worker CPU timing covered" in line]
    if actual != expected:
        raise ValueError("incorrect worker CPU summary")
