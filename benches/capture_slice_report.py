"""Compare two orders of the same four private 1080p30 audio trials."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re

from capture_slice import EXTERNAL_NS, SHORT_NS
from full_hd_one_packet_report import summarize


def ordinary_schedule(take):
    """No profiler means no graph counters, even if no samples were missing."""
    return counter_schedule(take, packet_clocks=False)


def counter_schedule(take, *, packet_clocks):
    if (take.get("profiler") is not False or take.get("gap_trace") is not packet_clocks
            or ("packets" in take) != packet_clocks
            or {"worker", "paired_workers", "cycles", "one_packet", "packet_summary",
                "aac_cuts", "aac_losses", "node_logs", "encoder_activity"}.intersection(take)):
        mode = "packet clock" if packet_clocks else "ordinary"
        raise ValueError(f"expected {mode} recording without profiler evidence")
    return counter_bounds(take["capture_schedule"])


def counter_bounds(schedule):
    start, stop = schedule["inner_ns"], schedule["outer_ns"]
    if (not 56_000_000_000 <= start <= stop <= 58_000_000_000 or schedule["slices"] <= 0
            or schedule["cpu_ns"] > stop):
        raise ValueError("inconsistent capture counter interval")
    return {k: schedule[k] for k in ("inner_ns", "outer_ns", "wait_ns", "cpu_ns", "slices")}


def flat_evidence(row):
    """Classify a shared gap with flat endpoint counters on both inputs."""
    evidence = dict(source="unknown", driver="unknown", callbacks="unknown", driver_xruns="unknown")
    source = row.get("source")
    if source is not None:
        skip, absent = source["skipped"], source["absent"]
        if skip is not None or absent is not None:
            if (type(skip) is not int or not isinstance(absent, (list, tuple)) or len(absent) != 2
                    or any(type(n) is not int for n in absent) or not 0 <= absent[0] <= absent[1] <= skip):
                raise ValueError("invalid source coverage bounds")
            # A skip can be filled by another accepted packet. Attribute
            # mix frames to the bracket, never sum overlapping source spans.
            evidence["source"] = ("continuous" if not skip else "absent" if absent[0]
                                  else "possible" if absent[1] else "covered")
    if "driver" not in row and "callbacks" not in row:
        return evidence
    steps, callbacks = row.get("driver"), row.get("callbacks")
    kinds = ("normal", "wide", "repeated", "rounded", "short")
    if (row.get("same_ticks") is not True or not isinstance(steps, dict)
            or set(steps) != {*kinds, "xruns"} or not isinstance(callbacks, dict)
            or set(callbacks) != {"system", "microphone"}):
        raise ValueError("incomplete shared clock evidence")
    check_counts({k: v for k, v in steps.items() if k != "xruns" or v is not None})
    if not any(steps[k] for k in kinds):
        raise ValueError("empty shared driver window")
    if steps["xruns"] is not None:
        evidence["driver_xruns"] = "rise" if steps["xruns"] else "flat"
    evidence["driver"] = ("repeat_wide" if steps["repeated"] and steps["wide"]
                          else "repeat" if steps["repeated"] else "wide" if steps["wide"]
                          else "other" if steps["rounded"] or steps["short"] else "normal")
    values = list(callbacks.values())
    if any(v not in (None, "uncertain", "below", "reached") for v in values):
        raise ValueError("invalid shared callback period")
    if None not in values and "uncertain" not in values:
        evidence["callbacks"] = ("neither", "one", "both")[values.count("reached")]
    return evidence


def recovery_order(row):
    """Compare observed step order and actual return/successor decisions independently."""
    if "wide_steps" not in row:
        return "unknown", "unknown"  # Older traces lack relative positions.
    counts = row["driver"]
    length = sum(counts[k] for k in ("normal", "wide", "repeated", "rounded", "short"))

    def positions(items, count):
        if not isinstance(items, list) or len(items) != count:
            raise ValueError("missing driver step positions")
        steps = [item["step"] for item in items]
        if (any(type(i) is not int or not 0 <= i < length for i in steps)
                or steps != sorted(set(steps))):
            raise ValueError("invalid driver step order")
        return steps

    wide = positions(row["wide_steps"], counts["wide"])
    repeated = positions(row.get("repeated_driver", []), counts["repeated"])
    if set(wide).intersection(repeated):
        raise ValueError("conflicting driver step observations")
    for item in row["wide_steps"]:
        frames, period = item["frames"], item["duration"]
        if type(frames) is not int or type(period) is not int or not frames > period > 0:
            raise ValueError("invalid wide driver distance")
    if not repeated:
        return ("wide_only" if wide else "neither"), "no_repeat"
    if not wide:
        order = "repeat_only"
    elif repeated[-1] < wide[0]:
        order = "next_wide" if wide[0] == repeated[-1]+1 else "later_wide"
    elif wide[-1] < repeated[0]:
        order = "prior_wide"
    else:
        order = "mixed"

    outcomes = []
    for name in ("system", "microphone"):
        follower = row["followers"][name]
        if positions(follower["observations"], len(repeated)) != repeated:
            raise ValueError("follower steps disagree with driver")
        packets = follower["packets"]
        if packets is None:
            outcomes.append("unknown")
        elif (not isinstance(packets, (tuple, list)) or len(packets) != 2
              or packets[0] not in ("accepted", "repeat", "rejected")
              or packets[1] not in ("accepted", "repeat", "rejected", "end")):
            raise ValueError("invalid recovery decisions")
        else:
            outcomes.extend(packets)
    # Even a partial inventory can prove a rejection, never full acceptance.
    for state in ("repeat", "rejected", "unknown", "end"):
        if state in outcomes:
            return order, state
    return order, "accepted"


def repeated_cycle(row, wide, repeated):
    """Match two descriptions of the same profiler snapshot at adjacent steps."""
    from driver_recovery import STATES
    if "after" not in wide:
        return "unknown"
    same = repeated.get("same_cycle")
    if same is not None and type(same) is not bool:
        raise ValueError("invalid driver cycle comparison")
    for name in ("driver", "system", "microphone"):
        observation = repeated if name == "driver" else row["followers"][name]["observations"][0]
        states = observation.get("status")
        if (not isinstance(states, (list, tuple)) or len(states) != 2
                or any(state not in STATES for state in states)
                or states[0] != wide["after"][name]["status"]):
            raise ValueError("inconsistent status at shared observation")
    return "unknown" if same is None else "same" if same else "different"


def wide_recovery(row):
    """Only called for a last wide step known to precede the first repeat."""
    from driver_recovery import STATES
    wide = row["wide_steps"][-1]
    repeated = row["repeated_driver"][0]
    between = repeated["step"]-wide["step"]-1
    if between < 0:
        raise ValueError("wide step must precede repeat")
    result = dict(spacing="adjacent" if not between else "one" if between == 1 else "several")
    left, right = wide["recovery"], repeated["recovery"]
    for flags in (left, right):
        if (not isinstance(flags, (list, tuple)) or len(flags) != 2
                or any(v is not None and type(v) is not bool for v in flags)):
            raise ValueError("invalid recovery flags")
    if not between and left[1] != right[0]:
        raise ValueError("inconsistent recovery at shared observation")
    flags = (*left, *right)
    if None in flags:
        result["recovery"] = "unknown"
    elif flags == (False, True, True, False):
        result["recovery"] = "enters_exits"
    elif not between and flags == (False, False, False, True):
        result["recovery"] = "enters_on_repeat"
    else:
        result["recovery"] = "other"

    def completion(sample):
        order = ("early", "below", "one", "multiple")
        status = sample["status"]
        values = [sample[k] for k in ("signal", "awake", "finish")]
        used = {"triggered": 1, "awake": 2, "finished": 3}.get(status, 0)
        present = [v for v in values if v is not None]
        if (status not in STATES or len(present) > used or values[:len(present)] != present
                or any(v not in order for v in present) or sorted(present, key=order.index) != present
                or status == "finished" and len(present) == 2):
            raise ValueError("inconsistent scheduled node timing")
        if status in ("triggered", "awake"):
            return "pending"
        return values[-1] or "unknown"

    for point in ("before", "after"):
        if not {"before", "after"}.intersection(wide):
            result[point] = "unknown"  # Older recordings have step order only.
            continue
        nodes = wide.get(point)
        if not isinstance(nodes, dict) or set(nodes) != {"driver", "system", "microphone"}:
            raise ValueError("incomplete wide step observations")
        driver, system, mic = (completion(nodes[k]) for k in ("driver", "system", "microphone"))
        result[point] = "all_"+driver if driver == system == mic else "mixed"
    if not between:
        result["adjacent_cycle"] = repeated_cycle(row, wide, repeated)
    return result


def compact_positions(take):
    """Count each mix frame once, even when the two gap clocks cannot be paired."""
    names = ("system", "microphone")
    phases = ("before", "worker", "after", "boundary", "unanchored")
    tracks = [take["compact_xruns"][name]["observed"] for name in names]
    groups = take["compact_shared"]
    if not any("mix_positions" in item for item in tracks+groups):
        return {}  # A complete older report has no positional evidence.
    if not all(isinstance(item.get("mix_positions"), dict) for item in tracks+groups):
        raise ValueError("incomplete mix position evidence")
    common = Counter()
    evidence = Counter()
    endpoints = dict.fromkeys(("flat", "rise", "uncertain"), 0)
    for row in groups:
        split = row["mix_positions"]
        check_counts(split)
        if (split.keys()-set(phases) or not split or min(split.values()) <= 0
                or sum(split.values()) != row["frames"]):
            raise ValueError("invalid shared mix positions")
        common.update(split)
        changes = [row[name]["xruns"] for name in names]
        if set(changes)-{"flat", "rise", "possible", "unknown"}:
            raise ValueError("invalid gap counter change")
        # These observations cover the raw gap endpoints. They need not
        # be wholly inside the sample where a missing mix frame falls.
        category = "rise" if "rise" in changes else "flat" if changes == ["flat"]*2 else "uncertain"
        frames = split.get("worker", 0)
        endpoints[category] += frames
        if category == "flat" and frames:
            facts = flat_evidence(row)
            facts["order"], facts["packets"] = recovery_order(row)
            if facts["order"] == "prior_wide":
                facts.update(wide_recovery(row))
            for field, state in facts.items():
                evidence[f"flat_{field}_{state}"] += frames

    totals = Counter()
    for name, track in zip(names, tracks, strict=True):
        split = track["mix_positions"]
        if split.keys()-set(phases):
            raise ValueError("unknown mix position phase")
        loss = 0
        for phase in phases:
            entry = split.get(phase, dict(missing=0, shared=0))
            check_counts(entry)
            if (set(entry) != {"missing", "shared"} or entry["shared"] != common[phase]
                    or entry["missing"] < entry["shared"] or phase in split and not entry["missing"]):
                raise ValueError("mix position disagrees with shared frames")
            loss += entry["missing"]
            totals[phase] += entry["missing"]
        if loss != take["capture"][name]:
            raise ValueError("mix positions do not cover input")
    result = {"shared_worker_gap_"+k: n for k, n in endpoints.items()}
    result.update(evidence)
    for phase in phases:
        result["missing_"+phase] = totals[phase]-common[phase]
        result["shared_"+phase] = common[phase]
    if (sum(common.values()) != take["capture"]["both"]
            or sum(totals.values())-sum(common.values()) != take["capture"]["missing"]
            or result["missing_unanchored"] not in (0, take["capture"]["missing"])):
        raise ValueError("inconsistent mix position coverage")
    return result


def validate_prior(side, delay):
    """A prior execution describes overlap only, never the current callback's owner."""
    prior = side.get("prior_activation")
    if not isinstance(prior, dict) or set(prior) != {"state", "phase", "retained"}:
        raise ValueError("incomplete prior execution")
    state, phase, kept = prior["state"], prior["phase"], prior["retained"]
    if state in ("ordered", "overlap"):
        if kept not in ("none", "wake", "finish", "both"):
            raise ValueError("invalid prior timestamp equality")
        if delay in ("recovery", "unknown_flags", "unmatched"):
            raise ValueError("prior input comparison across unusable clocks")
        if delay == "no_callback":
            if phase is not None:
                raise ValueError("prior execution phase without callback")
        elif phase not in ("before", "inside", "after", "uncertain"):
            raise ValueError("invalid prior execution phase")
    elif (state not in ("unmatched", "disconnected", "unavailable", "no_signal",
                        "same", "reversed", "pending", "invalid")
          or phase is not None or kept is not None):
        raise ValueError("unexpected prior activation evidence")


SIGNAL_ORDER = ("dequeued_before", "during_transfer", "callback_at_or_after", "uncertain")
SIGNAL_OBSERVED = SIGNAL_ORDER + ("same", "reversed", "no_signal")


def validate_next_signal(result):
    if not isinstance(result, dict) or set(result) != {"driver", "input"}:
        raise ValueError("incomplete next signal observation")
    driver, source = result["driver"], result["input"]
    if driver in SIGNAL_OBSERVED and source in SIGNAL_OBSERVED:
        return
    if driver != source or driver not in ("unmatched", "disconnected", "unavailable", "no_callback"):
        raise ValueError("inconsistent next signal coverage")


START_STAGES = ("before_dispatch", "before_poll", "in_poll", "before_wait", "in_wait",
                "after_wait", "before_input", "in_callback", "after_dequeue", "uncertain",
                "no_signal", "reversed", "same")


def validate_gap_start(value, delay):
    if not isinstance(value, dict) or set(value) not in ({"driver", "input"}, {"driver", "input", "wait_remaining"}):
        raise ValueError("incomplete gap start evidence")
    driver, source = value["driver"], value["input"]
    if "wait_remaining" in value:
        remaining = value["wait_remaining"]
        if (driver == "in_wait" and remaining not in ("below", "reached", "uncertain")
                or driver != "in_wait" and remaining is not None):
            raise ValueError("remaining wait disagrees with driver signal")
    if driver == source and driver in ("no_timing", "no_start", "unavailable", "unmatched"):
        if (driver == "unmatched") == (delay == "unmatched"):
            return
    elif (driver in START_STAGES and source in START_STAGES
          and delay not in ("unmatched", "no_callback")):
        return
    raise ValueError("inconsistent gap start evidence")


def gap_start_counts(result, row, frames, group):
    """Charge each missing frame once per signal, preserving the order of the two inputs."""
    if "gap_start" not in row["system"]:
        result[f"{group}_start_legacy"] += frames
        return
    for clock in ("driver", "input"):
        states = [row[name]["gap_start"][clock] for name in ("system", "microphone")]
        result[f"{group}_start_{clock}_{states[0]}__{states[1]}"] += frames
    starts = [row[name]["gap_start"] for name in ("system", "microphone")]
    if all(s["driver"] == "in_wait" for s in starts):
        a, b = (s.get("wait_remaining", "legacy") for s in starts)
        result[f"{group}_remaining_{a}_{b}"] += frames


def return_wakes(row, *, with_prior=False, with_next=False, with_start=False):
    """Validate both routes even when an interval is excluded from the latency cohort."""
    readings = []
    for name in ("system", "microphone"):
        side = row[name]
        if side["wait"] in ("no_gap", "multiple"):
            if any(key in side for key in ("return_wake", "prior_activation", "next_signal", "gap_start")):
                raise ValueError("return callback without a unique gap")
            readings.append(None)
            continue
        value = side.get("return_wake")
        if not isinstance(value, dict) or set(value) != {"driver_to_callback", "follower"}:
            raise ValueError("incomplete return wake evidence")
        delay, phase = value["driver_to_callback"], value["follower"]
        if delay in ("recovery", "unknown_flags", "unmatched", "no_callback"):
            if phase is not None:
                raise ValueError("input execution inferred without callback evidence")
        elif (delay not in ("early", "below", "reached", "uncertain", "no_wake")
              or phase not in ("before", "inside", "after", "uncertain", "unavailable")):
            raise ValueError("invalid return callback classification")
        if with_prior:
            validate_prior(side, delay)
        if with_start:
            validate_gap_start(side.get("gap_start"), delay)
        if with_next:
            validate_next_signal(side.get("next_signal"))
            follow = side.get("wake_follow")
            if not isinstance(follow, dict) or not {"status", "next_state"} <= follow.keys():
                raise ValueError("missing adjacent input observation")
            if delay in ("unmatched", "no_callback", "unknown_flags", "recovery") and (
                    side["next_signal"]["driver"] in SIGNAL_OBSERVED):
                raise ValueError("signal comparison without valid callback clocks")
        readings.append((delay, phase))
    return readings


def pending_signals(result, row, frames):
    """Partition the far short-wait cohort once, independently of wake attribution."""
    routes = [row["system"], row["microphone"]]
    if "next_signal" not in routes[0]:
        result["far_next_legacy"] += frames
        return
    if not row.get("same_ticks") or not all(
            side["prior_activation"]["state"] == "pending"
            and side["wake_follow"]["status"] == "triggered"
            and side["wake_follow"]["next_state"] == "changed" for side in routes):
        result["far_next_other"] += frames
        return
    result["far_next_pending"] += frames
    for key in ("driver", "input"):
        system, mic = (side["next_signal"][key] for side in routes)
        if system not in SIGNAL_ORDER or mic not in SIGNAL_ORDER:
            category = "unmeasured"
        else:
            category = system+"_"+mic
        result[f"pending_{key}_{category}"] += frames


def distant_wakes(result, row, readings, frames):
    """Keep missing historical evidence in the shared far/rising/short-wait denominator."""
    for name in ("system", "microphone"):
        prior = row[name].get("prior_activation")
        if prior is None:
            result[f"far_{name}_prior_legacy"] += frames
            continue
        result[f"far_{name}_prior_{prior['state']}"] += frames
        if prior["retained"] is not None:
            result[f"far_{name}_retained_{prior['retained']}"] += frames
            result[f"far_{name}_prior_phase_{prior['phase'] or 'unmeasured'}"] += frames
    if readings is None:
        result["far_wake_legacy"] += frames
        return
    same = row.get("same_ticks")
    if type(same) is not bool or None in readings:
        raise ValueError("need the endpoint comparison for both short waits")
    if not same:
        kind = "different_ticks"
    elif any(delay not in ("below", "reached") for delay, _ in readings):
        kind = "unresolved"
    elif not all(phase == "inside" for _, phase in readings):
        kind = "unconfirmed_execution"
    else:
        kind = "_".join(delay for delay, _ in readings)
    result["far_wake_"+kind] += frames
    for name, (delay, phase) in zip(("system", "microphone"), readings, strict=True):
        result[f"far_{name}_delay_{delay}"] += frames
        result[f"far_{name}_execution_{phase or 'unresolved'}"] += frames


def distance_xruns(take, rows):
    """Check joint endpoint states against both the distance and shared-gap inventories."""
    items = take["compact_skips"]["xrun_distances"]
    if not isinstance(items, list):
        raise ValueError("invalid distance evidence")
    states = ("flat", "rise", "possible", "unknown", "no_gap", "multiple", None)
    seen = set()
    partitions = Counter()
    channels, shared, result = Counter(), Counter(), Counter(distance_xrun_measured=1)
    for item in items:
        if not isinstance(item, dict) or set(item) != {"system", "microphone", "distance", "frames"}:
            raise ValueError("invalid distance observation")
        label, n = item["distance"], item["frames"]
        a, b = item["system"], item["microphone"]
        if (not isinstance(label, str) or label not in rows or type(n) is not int or n <= 0
                or a not in states or b not in states or a is b is None or (label, a, b) in seen):
            raise ValueError("invalid or repeated distance observation")
        seen.add((label, a, b))
        if a and b:
            shared[a, b] += n
            partitions[label, a, b] += n
            channel = "shared"
            kind = ("both_rise" if a == b == "rise" else "system_rise" if a == "rise"
                    else "microphone_rise" if b == "rise" else "flat" if a == b == "flat" else "uncertain")
        else:
            channel = "system" if a else "microphone"
            kind = a or b
        channels[label, channel] += n
        result[f"distance_xrun_{label}_{channel}_{kind}"] += n

    def state(info):
        return info["wait"] if info["wait"] in ("multiple", "no_gap") else info["xruns"]

    expected = Counter()
    by_distance = Counter()
    with_waits = any("worker_distances" in row for row in take["compact_shared"])
    with_start = any("gap_start" in row[name] for row in take["compact_shared"]
                     for name in ("system", "microphone"))
    with_remaining = any(isinstance(row[name].get("gap_start"), dict)
                         and "wait_remaining" in row[name]["gap_start"]
                         for row in take["compact_shared"] for name in ("system", "microphone"))
    with_next = with_start or any("next_signal" in row[name] for row in take["compact_shared"]
                                  for name in ("system", "microphone"))
    with_prior = with_next or any("prior_activation" in row[name] for row in take["compact_shared"]
                                  for name in ("system", "microphone"))
    with_wakes = with_prior or any("return_wake" in row[name] for row in take["compact_shared"]
                                   for name in ("system", "microphone"))
    for row in take["compact_shared"]:
        a, b = (state(row[name]) for name in ("system", "microphone"))
        frames = row["mix_positions"].get("worker", 0)
        expected[a, b] += frames
        readings = return_wakes(row, with_prior=with_prior, with_next=with_next,
                                with_start=with_start) if with_wakes else None
        if with_remaining and any("gap_start" in row[name] and "wait_remaining" not in row[name]["gap_start"]
                                  for name in ("system", "microphone")):
            raise ValueError("partial remaining wait evidence")
        if not with_waits:
            continue
        split = row.get("worker_distances")
        if not isinstance(split, dict) or split.keys()-rows.keys():
            raise ValueError("invalid shared distances")
        check_counts(split)
        if 0 in split.values() or sum(split.values()) != frames:
            raise ValueError("shared distances disagree with worker coverage")
        waits = [row[name]["wait"] for name in ("system", "microphone")]
        if any(v not in ("reached", "below", "unavailable", "multiple", "no_gap") for v in waits):
            raise ValueError("unexpected raw gap wait")
        change = ("both_rise" if a == b == "rise" else "rise" if "rise" in (a, b)
                  else "flat" if a == b == "flat" else "uncertain")
        for label, n in split.items():
            by_distance[label, a, b] += n
            result[f"shared_wait_{label}_{change}_{waits[0]}_{waits[1]}"] += n
            if label == "far" and change == "both_rise" and waits == ["below", "below"]:
                distant_wakes(result, row, readings, n)
                pending_signals(result, row, n)
                gap_start_counts(result, row, n, "far")
            elif label == "no_skip" and change == "both_rise":
                # No observed driver skip means no nearest distance. Retain
                # both runnable-wait categories even when they disagree.
                gap_start_counts(result, row, n, f"no_skip_{waits[0]}_{waits[1]}")
    if with_waits and partitions != by_distance:
        raise ValueError("shared distances disagree with endpoint pairs")
    if (shared != expected or any(channels[label, name] != n for label, row in rows.items()
                                  for name, n in row.items())):
        raise ValueError("distance observations disagree with shared counters or input losses")
    return result


def distance_counts(take, positions):
    """Check skip intersections against independent per-input worker losses before pooling."""
    skips = take.get("compact_skips")
    has_evidence = skips is not None and "xrun_distances" in skips
    has_waits = any("worker_distances" in row for row in take.get("compact_shared", ()))
    if "missing_worker" not in positions:
        if has_evidence or has_waits:
            raise ValueError("distance observations require worker positions")
        return {}
    if not has_evidence and has_waits:
        raise ValueError("shared distances without endpoint observations")
    if has_evidence and skips.get("distances") is None:
        raise ValueError("distance evidence without observed distances")
    if skips is None or "distances" not in skips:
        return dict(skip_unmeasured=1, skip_unclassified=positions["missing_worker"])
    check_counts({k: skips[k] for k in ("outside", "disconnected")})
    rows = skips["distances"]
    if skips["outside"] or skips["disconnected"]:
        if rows is not None:
            raise ValueError("cannot rank distances with incomplete driver observations")
        return dict(skip_unmeasured=1, skip_unclassified=positions["missing_worker"])
    windows = skips["windows"]
    if not isinstance(windows, dict) or windows.keys()-{"repeat", "other", "unknown"}:
        raise ValueError("invalid skip windows")
    inside = Counter()
    for item in windows.values():
        if not isinstance(item, dict) or set(item) != {"count", "frames", "missing", "shared",
                                                        "with_loss", "with_shared"}:
            raise ValueError("invalid skip inventory")
        check_counts(item)
        if not (0 < item["count"] <= item["frames"]
                and item["with_shared"] <= item["with_loss"] <= item["count"]
                and item["shared"] <= item["missing"] <= item["frames"]
                and item["with_shared"] <= item["shared"] and item["with_loss"] <= item["missing"]
                and bool(item["with_loss"]) == bool(item["missing"])
                and bool(item["with_shared"]) == bool(item["shared"])):
            raise ValueError("inconsistent skip inventory")
        inside.update(item)
    labels = {"inside", "far", "before_128", "after_128", "tie_128", "before_256", "after_256", "tie_256"}
    if not isinstance(rows, dict) or rows.keys()-(labels if windows else {"no_skip"}):
        raise ValueError("invalid distance categories")
    counts = dict(skip_measured=1, skip_intervals=inside["count"], skip_frames=inside["frames"])
    channels = Counter()
    for key, row in rows.items():
        if not isinstance(row, dict) or set(row) != {"shared", "system", "microphone"}:
            raise ValueError("invalid distance partition")
        check_counts(row)
        channels.update(row)
        counts["skip_missing_"+key] = sum(row.values())
        counts["skip_shared_"+key] = row["shared"]
    if (counts.get("skip_missing_inside", 0) != inside["missing"]
            or counts.get("skip_shared_inside", 0) != inside["shared"]
            or sum(channels.values()) != positions["missing_worker"]
            or channels["shared"] != positions["shared_worker"]):
        raise ValueError("skip distances disagree with mix coverage")
    for name in ("system", "microphone"):
        track = take["compact_xruns"][name]["observed"]["mix_positions"]
        if channels[name]+channels["shared"] != track.get("worker", {}).get("missing", 0):
            raise ValueError("skip distances disagree with input coverage")
    if has_evidence:
        counts.update(distance_xruns(take, rows))
    return counts


def repeat_signal_counts(pairs):
    """Count transfers, not lost frames. A legacy pair has neither observation."""
    counts = Counter()
    for pair in pairs:
        if "return_next" not in pair and "rejected_next" not in pair:
            counts["repeat_next_legacy"] += 1
            continue
        for role in ("return", "rejected"):
            result = pair.get(role+"_next")
            validate_next_signal(result)
            for key, state in result.items():
                counts[f"repeat_next_{role}_{key}_{state}"] += 1
        # With the same graph stamp both transfers are tested against the
        # same following signal. The second callback cannot precede the
        # preceding dequeue when the dispatches are independent.
        if pair["deliveries"]["rejected_step"] == 0:
            for key, state in pair["return_next"].items():
                after = pair["rejected_next"][key]
                if (state in ("during_transfer", "callback_at_or_after")
                        and after in SIGNAL_OBSERVED and after != "callback_at_or_after"):
                    raise ValueError("rejection contradicts the preceding dequeue")
    return counts


def compact_schedule(take):
    """Use only the worker interval for xruns and both counter reads for rates."""
    if (take.get("profiler") is not True or take.get("gap_trace") is not True
            or take["capture_slice"]["mode"] not in ("inherited", "native")
            or take.get("locks") != [] or take.get("released_locks") != []
            or not isinstance(take.get("compact_audio"), dict) or take["compact_source"]["verified"] <= 0
            or {"packets", "cycles", "worker", "paired_workers"}.intersection(take)):
        raise ValueError("need uninterrupted numbered compact captures with stable startup slices")
    result = counter_bounds(take["capture_schedule"])
    result.update(compact_positions(take))
    distances = distance_counts(take, result)
    if "shared_worker" in result:
        # Older captures may have positions and even counter states, but
        # cannot contribute waits for a specific distance. Preserve their denominator.
        classified = sum(v for k, v in distances.items() if k.startswith("shared_wait_"))
        result["unclassified_shared_wait"] = result["shared_worker"]-classified
    result.update(distances)
    if sum(g["frames"] for g in take["compact_shared"]) != take["capture"]["both"]:
        raise ValueError("inconsistent shared loss")
    for name in ("system", "microphone"):
        view = take["compact_xruns"][name]
        gaps = take["compact_gaps"][name]
        observed = view["observed"]
        counts = gaps["repeats"]
        pairs = view["repeat_windows"]
        if (counts is None or pairs is None or gaps["rejection_dispatch"]["omitted"]
                or len(pairs) != counts["pairs"] or len(pairs) > counts["rejected"]
                or counts["rejected"] != sum(gaps["rejection_dispatch"].values())
                or view["xruns"] != observed["deltas"]["worker"]
                or view["xruns"] != sum(view["increments"].values())):
            raise ValueError("incomplete repeat inventory or worker xrun coverage")
        check_counts(view["increments"])
        check_counts(gaps["rejection_dispatch"])
        check_counts(gaps["mix"])
        loss = take["capture"][name]
        phases = [v for phase in observed["loss"].values() for v in phase.values()]
        if (sum(gaps["mix"].values()) != loss or sum(v["missing"] for v in phases) != loss
                or sum(v["shared"] for v in phases) != take["capture"]["both"]):
            raise ValueError("inconsistent compact phase loss")
        missing = dict.fromkeys(("below", "reached", "unavailable"), 0)
        for wait, states in view["windows"].items():
            if wait not in missing:
                raise ValueError("unknown capture wait")
            for values in states.values():
                check_counts(values)
                missing[wait] += values["missing"]
        unassigned = gaps["mix"]["ambiguous"] + gaps["mix"]["unmatched"]
        if sum(missing.values()) + unassigned != loss:
            raise ValueError("inconsistent compact wait coverage")
        last = -1
        still = advanced = unknown = 0
        for pair in pairs:
            packet = pair["deliveries"]["packet"]
            step = pair["clocks"]["current"]
            if (not last < packet < take["input_sizes"][name]["packets"]
                    or step["start"] != 0 or step["graph"] != pair["deliveries"]["rejected_step"]):
                raise ValueError("inconsistent repeat clocks")
            last = packet
            if step["stream"] is None:
                unknown += 1
            elif step["stream"] == 0:
                still += 1
            else:
                check_counts(dict(stream=step["stream"]))
                advanced += 1
        metrics = dict(worker_xruns=view["xruns"], rejected=counts["rejected"], repeats=len(pairs),
                       stream_unchanged=still, stream_advanced=advanced, stream_unknown=unknown,
                       unassigned=unassigned, **missing)
        metrics.update(repeat_signal_counts(pairs))
        result.update({name+"_"+k: v for k, v in metrics.items()})
    return result


def packet_schedule(take):
    if take["capture_slice"]["mode"] not in ("native", "inherited"):
        raise ValueError("packet clocks need a stable startup slice")
    return _packet_waits(take)


def _packet_waits(take):
    """Charge a shared interval once and retain gaps outside either clock test."""
    from full_hd_empty_returns import recorder_clocks, waited_period
    from full_hd_wake import recorder_peer_returns

    schedule = counter_schedule(take, packet_clocks=True)
    pairs = recorder_clocks(take)
    double = pairs["double_clocks"]
    if take["double_clocks"] != double:
        raise ValueError("inconsistent double packet clocks")
    single = dict(matched=0, different=0, unverified=0)
    waits = dict(both=0, one=0, neither=0, unknown=0)
    tracks = take["packets"]
    inputs = ("system", "microphone")
    capture = take["capture"]

    def windows(name):
        track = tracks[name]
        spans = {}
        end = count = 0
        for loss in track["losses"]:
            start, size = loss["start"], loss["frames"]
            if not 0 <= end <= start < start+size <= 60*48000:
                raise ValueError("invalid mixer intervals")
            end = start+size
            count += size
        if count != capture[name]:
            raise ValueError("mixer loss total disagrees")
        for gap in track["gaps"]:
            if gap.get("xrun_delta") is not None:
                raise ValueError("unexpected recorder-only xrun")
            # The balanced slice experiment fixes 128 frames upstream. A
            # recorder-only trace can also negotiate another packet length.
            size = gap["prior_frames"]
            if type(size) is not int or size <= 0:
                raise ValueError("invalid observed packet length")
            if not gap["shared_frames"] == gap["frames"] == size:
                continue
            key = gap["start"], size
            if key in spans:
                raise ValueError("duplicate shared packet")
            left = gap.get("driver_minus_raw_start")
            if type(left) is not int or left != gap.get("driver_minus_raw_end") or gap["driver_step"] != 2*size:
                left = None
            reached = waited_period(gap)
            if gap["dispatch"]["waited_period"] is not reached:
                raise ValueError("inconsistent packet wait")
            spans[key] = left, reached
        return spans

    a, b = map(windows, inputs)
    def overlap(name, start, size):
        return sum(max(0, min(start+size, r["start"]+r["frames"])-max(start, r["start"]))
                   for r in tracks[name]["losses"])

    shared = sum(overlap("microphone", r["start"], r["frames"]) for r in tracks["system"]["losses"])
    if shared != capture["both"]:
        raise ValueError("shared mixer coverage disagrees")
    ranges = [(e["start"], e["frames"]) for e in pairs["events"]]
    for key in a.keys() & b.keys():
        ranges.append(key)
        _, size = key
        (left, one), (right, two) = a[key], b[key]
        if None in (left, right):
            single["unverified"] += size
        elif left != right:
            single["different"] += size
        else:
            single["matched"] += size
            group = "unknown" if None in (one, two) else ("neither", "one", "both")[one+two]
            waits[group] += size
    if single != take["packet_clocks"]:
        raise ValueError("inconsistent single packet clocks")
    end = 0
    for start, size in sorted(ranges):
        if start < end or any(overlap(name, start, size) != size for name in inputs):
            raise ValueError("shared packet outside unique mix coverage")
        end = start+size
    remaining = shared - sum(double.values()) - sum(single.values())
    peers = recorder_peer_returns(take)
    for name in inputs:
        total = sum(e["frames"] for e in peers if e["input"] == name)
        if total > capture[name]-capture["both"]:
            raise ValueError("peer PCM outside isolated loss")
        schedule[name+"_peer_pcm"] = total
    schedule.update({"single_"+k: v for k, v in single.items()})
    schedule.update({"single_wait_"+k: v for k, v in waits.items()})
    schedule.update({"double_"+k: v for k, v in double.items()})
    schedule["other_shared"] = remaining
    return schedule


def profiled_schedule(take):
    if "capture_schedule" in take or take.get("profiler") is False or take.get("gap_trace") is False:
        raise ValueError("expected profiled recording")
    worker = take["worker"]
    sampler = take["paired_workers"]["sampler"]
    if (sampler["delay_us"] != 1000 or sampler["cpu_ns"] <= 0
            or worker["periods"] != [dict(frames=128, cycles=worker["cycles"])]
            or worker["period_changes"] or worker["cycles"] <= 0 or not 56_000_000 <= worker["span_us"] <= 58_000_000):
        raise ValueError("unmatched sampling or driver period")
    if worker["xruns"] != [take["cycles"][n]["worker_xruns"] for n in ("system", "microphone")]:
        raise ValueError("inconsistent worker counters")
    if (not take["aac_cuts"]["edited"]
            or [cut["file"] for cut in take["aac_cuts"]["cuts"]] != list(range(2, 8))):
        raise ValueError("missing AAC cuts")
    observed = summarize(take)
    if "packet_summary" in take and take["packet_summary"] != observed:
        raise ValueError("inconsistent saved packet summary")
    windows = observed.get("unmatched_windows", [])
    excluded = sum(w["frames"] for w in windows if w["returning"] == "outside")
    return dict(paired=observed["matched"], unpaired=observed["unmatched"], return_outside=excluded,
                system_xruns=worker["xruns"][0], mic_xruns=worker["xruns"][1],
                span_us=worker["span_us"], wait_us=worker["wait_us"], cpu_us=worker["cpu_us"],
                sampler_cpu_ns=sampler["cpu_ns"])


def recording_conditions(take, *, player_trial=False):
    """Check finished media and workload independently of the profiler clock."""
    config = take["capture_slice"]
    mode = config["mode"]
    # The CLI changes the slice before any external read. Use the process
    # leader only as a cross-check against the unmodified control workers.
    if mode == "native":
        if "baseline_ns" in config:
            raise ValueError("expected CLI startup without an external change")
        base = config.get("leader_ns")
    else:
        if mode == "100us" and take.get("slice_cycles_only") is not True:
            raise ValueError("100 us requires an isolated cycle control")
        if mode not in ("inherited", *EXTERNAL_NS) or "leader_ns" in config:
            raise ValueError("expected an external capture slice comparison")
        base = config.get("baseline_ns")
    if (type(base) is not int or base <= SHORT_NS or type(config.get("active_ns")) is not int
            or config["active_ns"] != (base if mode == "inherited" else EXTERNAL_NS.get(mode, SHORT_NS))):
        raise ValueError("unverified capture time slice")
    settings, totals = _loaded_recording(take, 128, player_trial=player_trial)
    return mode, (base, *settings), totals


def _loaded_recording(take, frames, *, player_trial=False):
    cgroup = take["cgroup"]
    quota = cgroup["quota_us"]
    period = cgroup.get("period_us")
    if ((quota is not None and (type(quota) is not int or quota <= 0 or period is None))
            or (period is not None and (type(period) is not int or period <= 0))):
        raise ValueError("invalid CPU quota or period")
    timers = take.get("driver_deadlines", {})
    if player_trial:
        from numbered_player import inspect_hold
        inspect_hold(take)
    if (not isinstance(timers, dict) or "pause" in timers
            or not player_trial and take.get("audio_player_pause") is not None
            or any(take.get(k) is not None for k in ("pause", "audio_server_pause", "driver_timer_error"))):
        raise ValueError("interrupted recording or invalid timer evidence")
    priority = take["priority"]
    load = re.fullmatch(r"allowed=([1-9][0-9]*) encoded=([0-9]+) load_us=([0-9]+)", take["external"])
    if (not load or not take["extra_encoder"] or take["extra_encoder_fps"] != 30
            or priority["encoder_policy"] != "other" or priority["encoder_nice"] or priority["capture_nice"]
            or int(load[2]) != priority["frames"] or priority["frames"] <= 0
            or int(load[3]) != priority["cpu_ns"]//1000 or priority["cpu_ns"] <= 0
            or take.get("temporary_player") is not None):
        raise ValueError("unmatched encoder or sampler load")
    if (take["first_input"] != "system" or take["quantum"] is not None or take["player_frames"] != frames
            or take["player_request"] != f"{frames}/48000"
            or take["requests"] != {"ruststudio-system": "960/48000", "ruststudio-mic": "960/48000"}):
        raise ValueError("unmatched audio settings")
    for name in ("system", "microphone"):
        sizes = take["input_sizes"][name]
        if sizes["min_frames"] != frames or sizes["max_frames"] != frames or sizes["size_changes"]:
            raise ValueError("inconsistent observed packets")
    audio = take["capture"]
    if audio["frames"] != 1800 or [s["video_packets"] for s in take["files"]] != [300]*6+[1]:
        raise ValueError("incomplete sixty second recording")
    left, right, both = audio["system"], audio["microphone"], audio["both"]
    if not 0 <= both <= min(left, right) or not left+right-both == audio["missing"] <= 60*48000:
        raise ValueError("invalid input union")
    totals = dict(missing=audio["missing"], shared=both, system_only=left-both, mic_only=right-both,
                  load_frames=priority["frames"], over_budget=audio["encoder"]["over_budget"],
                  drops=audio["drops"], late_slots=audio["late_slots"], repeats=audio["repeats"])
    check_counts(totals)
    return (int(load[1]), quota, period, "driver_deadlines" in take), totals


def compare_player_locks(takes):
    """Compare observed waits in four distinct player and lock combinations."""
    from worker_trace_pair import NODES

    rows = []
    settings = set()
    cells = set()
    for take in takes:
        frames = take["player_frames"]
        owners = take["locks"]
        if (type(frames) is not int or frames not in (128, 256, 512)
                or owners not in ([], sorted(NODES)) or take["released_locks"] != []
                or "capture_slice" in take or "driver_deadlines" in take
                or any("leading" in segment for segment in take["files"])):
            raise ValueError("expected a released single-player lock trial with plain AAC")
        condition, totals = _loaded_recording(take, frames)
        settings.add(condition)
        cells.add((frames, bool(owners)))
        waits = _packet_waits(take)
        check_counts(waits)
        rows.append(dict(frames=frames, locked=bool(owners), **totals, **waits))
    if len(settings) != 1:
        raise ValueError("CPU allocation changed between recordings")
    if len(rows) != 4 or len(cells) != 4 or len({n for n, _ in cells}) != 2:
        raise ValueError("need two playback periods each with and without the lock")
    return rows


def check_counts(values):
    if any(type(v) is not int or v < 0 for v in values.values()):
        raise ValueError("invalid observation counters")


def measure(take, *, ordinary=False, packet_clocks=False, compact=False):
    if sum((ordinary, packet_clocks, compact)) > 1:
        raise ValueError("choose one recording mode")
    if take["stage"] != ("compact coverage" if compact else "complete") or "discontinuity" in take:
        raise ValueError("incomplete capture or broken clock")
    mode, settings, totals = recording_conditions(take)
    if take.get("slice_cycles_only"):
        raise ValueError("use cycle controls for two-checkpoint profiles")
    read = packet_schedule if packet_clocks else ordinary_schedule if ordinary else profiled_schedule
    observations = compact_schedule(take) if compact else read(take)
    check_counts(observations)
    totals.update(observations)
    return mode, settings, totals


def compare(takes, *, ordinary=False, packet_clocks=False, compact=False):
    if len(takes) != 4:
        raise ValueError("expected four captures")
    modes, settings, rows = zip(*(measure(t, ordinary=ordinary, packet_clocks=packet_clocks, compact=compact)
                                  for t in takes))
    if compact and len({"missing_worker" in row for row in rows}) != 1:
        raise ValueError("mixed versions of position evidence")
    if modes != modes[::-1] or modes[0] == modes[1] or "inherited" not in modes:
        raise ValueError("expected a balanced four-take order")
    if len(set(settings)) != 1:
        raise ValueError("inherited slice, CPU allocation or timer tracing changed")
    result = {}
    for mode in ("inherited", "native" if "native" in modes else "short"):
        totals = Counter()
        for label, row in zip(modes, rows):
            if label == mode:
                totals.update(row)
        result[mode] = dict(totals)
        for metric in ("wait", "cpu"):
            key = metric+"_ms_per_second"
            if ordinary or packet_clocks or compact:
                # Round outwards to keep even sub-microsecond differences inside the bounds.
                scaled = totals[metric+"_ns"]*1_000_000
                low = scaled//totals["outer_ns"]
                high = -(-scaled//totals["inner_ns"])
                result[mode][key] = [low/1000, high/1000]
            else:
                result[mode][key] = round(1000*totals[metric+"_us"]/totals["span_us"], 3)
    return dict(first=modes[0], inherited_ns=settings[0][0], **result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--ordinary", action="store_true", help="require two counter reads without graph tracing")
    modes.add_argument("--packet-clocks-only", action="store_true", help="compare recorder clocks without profiling")
    modes.add_argument("--compact-xruns", action="store_true", help="compare numbered compact xrun captures")
    modes.add_argument("--player-locks", action="store_true", help="compare two periods with and without locking")
    args = parser.parse_args()
    try:
        data = json.loads(args.report.read_bytes())
        if args.player_locks:
            result = compare_player_locks(data["takes"])
        else:
            result = compare(data["takes"], ordinary=args.ordinary, packet_clocks=args.packet_clocks_only,
                             compact=args.compact_xruns)
        print(json.dumps(result, indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
