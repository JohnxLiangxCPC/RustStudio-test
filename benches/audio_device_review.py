"""Summarize saved audio_probe_report JSON for review without opening a device."""
import argparse
import json
import math
from pathlib import Path

from mix_buckets import RATE, check_intersection
from pulse_pairs import MAX_TRACE_SECONDS, checked_pulses, pulse_excursion
from worker_clock import rates as worker_rates, stop_summary

INPUTS = ("system", "microphone")
HOUR = 3600 * RATE


def integer(row, key, minimum=0):
    value = row[key]
    if type(value) is not int or value < minimum:
        raise ValueError(f"invalid {key}")
    return value


def bounds(report):
    seconds = integer(report, "requested_seconds", 1)
    frames = integer(report, "mixed_frames", 1)
    # Host callbacks may overlap the end of the wall-clock request.
    if seconds > MAX_TRACE_SECONDS or frames % 480 or frames > (seconds+1)*RATE:
        raise ValueError("invalid mix duration")
    return seconds, frames


def runnable_summary(track):
    """Divide by timed raw pairs only. Keep unknown samples visible."""
    waits = track["runnable_waits"]
    packets = integer(waits, "packets", 1)
    result = dict(packets=packets)
    total = 0
    for kind in ("contiguous", "gap", "other"):
        counts = waits[kind]
        reached = integer(counts, "reached")
        measured = integer(counts, "below") + reached
        unknown = integer(counts, "unavailable")
        if kind == "gap" and measured + unknown != integer(track, "timestamp_gaps"):
            raise ValueError("runnable waits disagree with timestamp gaps")
        total += measured + unknown
        result[kind] = dict(measured=measured, reached=reached, unavailable=unknown,
                            reached_percent=100*reached/measured if measured else None)
    if packets >= 2**64 or total != packets-1:
        raise ValueError("runnable waits disagree with input packet count")
    return result


def gap_timing_summary(track, result):
    """Compare only reported groups. Do not substitute mixer losses for packet counts."""
    if "runnable_waits" not in result or not integer(track, "timestamp_gaps"):
        raise ValueError("late gap groups require traced gaps")
    waits = track["runnable_waits"]["gap"]
    groups = track["gap_lateness"]
    if not isinstance(groups, dict) or set(groups) != {k for k, n in waits.items() if n}:
        raise ValueError("missing or unexpected late gap group")
    summary = result["gap_lateness"] = {}
    for key, row in groups.items():
        counts = {k: integer(row, k) for k in ("dequeue_only", "delivery_only", "both", "neither")}
        if sum(counts.values()) != waits[key]:
            raise ValueError("late intervals disagree with the runnable wait group")
        summary[key] = counts
    if "dequeue_phases" not in track:
        return
    phases = track["dequeue_phases"]
    short = summary.get("below", {})
    count = integer(phases, "gaps", 1)
    measured = integer(phases, "measured")
    if measured > count or count != short.get("dequeue_only", 0)+short.get("both", 0):
        raise ValueError("invalid short wait phase coverage")
    ns, reached = phases["ns"], phases["reached"]
    if (not all(isinstance(v, list) and len(v) == 3 for v in (ns, reached))
            or any(type(n) is not int or n < 0 for n in ns+reached)
            or sum(ns) > measured*(2**64-1) or ns[1] > measured*(2**32-1)
            or sum(ns) < measured*(2_000_001 + (10**9+RATE-1)//RATE)
            or any(n > measured or elapsed*RATE < n*10**9 for elapsed, n in zip(ns, reached))):
        raise ValueError("invalid late dequeue phase totals")
    result["dequeue_phases"] = dict(gaps=count, measured=measured, unavailable=count-measured)
    for key, elapsed, n in zip(("before", "wait", "after"), ns, reached, strict=True):
        result["dequeue_phases"][key] = dict(total_ns=elapsed, reached=n,
                                              mean_us=elapsed/1000/measured if measured else None)
    if "other_waits" in phases and "before_wait" not in phases:
        raise ValueError("missing pre-wait totals")
    if "before_wait" in phases:
        from recording_xrun_windows import BEFORE_FIELDS, check_before_wait

        parts = phases["before_wait"]
        check_before_wait(phases, parts)
        complete = parts["measured"]
        detail = dict(measured=complete, unavailable=measured-complete)
        for key, elapsed, n in zip(BEFORE_FIELDS, parts["ns"], parts["reached"], strict=True):
            detail[key] = dict(total_ns=elapsed, reached=n, mean_us=elapsed/1000/complete if complete else None)
        result["dequeue_phases"]["before_wait"] = detail
        if "other_waits" in phases:
            from recording_xrun_windows import check_other_totals

            split = phases["other_waits"]
            check_other_totals(parts, split)
            row = dict(measured=split["measured"], unavailable=complete-split["measured"],
                       mixed_gaps=split["groups"][2])
            for i, key in enumerate(("ready", "interrupted")):
                row[key] = dict(exclusive_gaps=split["groups"][i], polls=split["polls"][i],
                                total_ns=split["ns"][i], reached=split["reached"][i])
            result["dequeue_phases"]["other_waits"] = row


def packet_summary(track, result):
    """Raw admission is independent of coverage at mix time."""
    from probe_packets import checked_repeats, checked_sizes, checked_transitions, rejected_samples

    if "gap_handoffs" in track and "gap_adjustments" not in track:
        raise ValueError("handoffs without gap adjustments")
    if "gap_adjustments" in track and ("packet_sizes" not in track or "packet_counts" not in track):
        raise ValueError("gap adjustments without packet evidence")
    if "packet_transitions" in track and ("packet_sizes" not in track or "packet_counts" not in track):
        raise ValueError("transitions without packet evidence")
    if "repeated_returns" in track and ("packet_sizes" not in track or "packet_counts" not in track):
        raise ValueError("repeats without packet evidence")

    if "packet_sizes" not in track:
        if "packet_counts" in track or "rejected_positions" in track:
            raise ValueError("packet trace without sizes")
        return
    sizes = track["packet_sizes"]
    values = [integer(sizes, k) for k in ("raw_frames", "rejected_frames", "minimum", "maximum", "changes")]
    raw, dropped, low, high, changes = values
    if result["coverage"] is None:
        raise ValueError("packet sizes without clock coverage")
    accepted = result["coverage"]["accepted"]
    if "packet_counts" not in track:
        # Earlier saved JSON retained frame totals but omitted packet counts.
        if ("rejected_positions" in track or raw != accepted+dropped or not 1 <= low <= high <= 9600
                or bool(changes) != (low != high) or changes >= raw//low
                or any(n and (n+high-1)//high > n//low for n in (accepted, dropped))):
            raise ValueError("inconsistent legacy packet sizes")
    else:
        counts = track["packet_counts"]
        packets, rejected = integer(counts, "raw", 1), integer(counts, "rejected")
        checked_sizes("input", packets, rejected, accepted, *values)
        if ("runnable_waits" in result and result["runnable_waits"]["packets"] != packets
                or result["resyncs"] >= packets-rejected):
            raise ValueError("packet totals disagree with trace")
        result["packet_counts"] = dict(raw=packets, rejected=rejected)
        if "packet_transitions" in track:
            result["packet_transitions"] = checked_transitions(track)
        if "gap_adjustments" in track:
            from probe_adjustments import checked, growth
            result["gap_adjustments"] = checked(track)
            if "gap_handoffs" in track:
                from probe_handoffs import review_handoffs
                result["returning_packets"] = review_handoffs(track)
            if "packet_transitions" in result:
                result["packet_growth"] = growth(result["gap_adjustments"]["events"],
                                                  result["packet_transitions"]["events"])
            result["timestamp_gaps"] = track["timestamp_gaps"]
        if "repeated_returns" in track:
            checked_repeats(track)
            result["timestamp_gaps"] = track["timestamp_gaps"]
            result["repeated_returns"] = track["repeated_returns"]
            if "snapshots" in track["repeated_returns"] and "gap_adjustments" in track:
                from probe_handoffs import repeat_gaps
                result["repeat_gaps"] = repeat_gaps(track)
        if "rejected_positions" in track:
            result["rejected_samples"] = rejected_samples(dict(rejected_frames=dropped,
                                                               rejected_positions=track["rejected_positions"]))
            result["rejected_positions"] = track["rejected_positions"].copy()
    result["packet_sizes"] = dict(raw_frames=raw, rejected_frames=dropped, minimum=low, maximum=high,
                                  changes=changes)


def empty_returns(track, result, mixed):
    """Recheck positions against this input's packet sizes and measured mix totals."""
    row = track["empty_returns"]
    marked = integer(row, "marked", 1)
    count, frames = integer(row, "packets"), integer(row, "frames")
    sizes = result.get("packet_sizes", {})
    low, high = sizes.get("minimum", 1), sizes.get("maximum", 9600)
    gaps = integer(track, "timestamp_gaps")
    if (not count <= marked <= gaps or not low*count <= frames <= high*count
            or "packet_counts" in result and gaps >= result["packet_counts"]["raw"]
            or "raw_frames" in sizes and frames > sizes["raw_frames"]):
        raise ValueError("invalid EMPTY return totals")
    if "packet_counts" in result:
        remaining = result["packet_counts"]["raw"]-count
        if not low*remaining <= sizes["raw_frames"]-frames <= high*remaining:
            raise ValueError("invalid packet lengths outside EMPTY returns")
    checked = dict(marked=marked, packets=count, frames=frames)
    if "first_read" in row:
        read = {key: integer(row["first_read"], key) for key in ("zero", "signal", "missing", "unchecked")}
        length = sum(read.values())
        if (not count or not low <= length <= high
                or not low*(count-1) <= frames-length <= high*(count-1)
                or read["missing"] > result["missing"]
                or read["signal"]+read["zero"] > mixed-result["missing"]):
            raise ValueError("invalid first EMPTY return read")
        checked["first_read"] = read
    if "first_clock" in row:
        verdict = row["first_clock"]
        if verdict not in ("accepted", "rejected") or "first_read" not in checked:
            raise ValueError("invalid first EMPTY return clock")
        if sizes:
            # Remove this one packet from its clock class. The other
            # packets must still fit the observed size bounds.
            rejected = verdict == "rejected"
            dropped = sizes["rejected_frames"]
            left = (dropped if rejected else sizes["raw_frames"]-dropped)-length
            counts = result.get("packet_counts")
            if counts:
                others = (counts["rejected"] if rejected else counts["raw"]-counts["rejected"])-1
                possible = others >= 0 and low*others <= left <= high*others
            else:
                possible = left >= 0 and (left+high-1)//high <= left//low
            if not possible:
                raise ValueError("inconsistent first EMPTY return clock")
        checked["first_clock"] = verdict
    return checked


def track_summary(track, mixed):
    missing = integer(track, "missing")
    loss = {kind: integer(track, kind) for kind in ("expired", "holes", "underrun")}
    if missing >= mixed or missing != sum(loss.values()):
        raise ValueError("inconsistent missing frames")
    result = dict(missing=missing, loss=loss, resyncs=integer(track, "resyncs"), clock=None, coverage=None)
    if "late" in track:
        # Late arrivals are already part of underrun, including on a fresh take.
        late = track["late"]
        fields = ("within_10ms", "through_50ms", "through_200ms")
        if not isinstance(late, dict) or set(late) != {"total", *fields}:
            raise ValueError("invalid late frame buckets")
        total = integer(late, "total")
        buckets = {key: integer(late, key) for key in fields}
        if total > loss["underrun"] or total != sum(buckets.values()):
            raise ValueError("inconsistent late frames")
        result["late"] = dict(total=total, **buckets)
    if "runnable_waits" in track:
        result["runnable_waits"] = runnable_summary(track)
    if "gap_lateness" in track or "dequeue_phases" in track:
        if "gap_lateness" not in track:
            raise ValueError("dequeue phases without late gap groups")
        gap_timing_summary(track, result)
    clock = track["clock"]
    measured = 0
    if clock is not None:
        measured = integer(clock, "input_frames", 1)
        ticks = integer(clock, "elapsed_ticks", 1)
        windows = integer(clock, "windows", 1)
        outside = integer(clock, "outside_limit")
        mean = (measured-ticks)*1_000_000/ticks
        ppm = clock["mean_ppm"]
        if (type(ppm) not in (int, float) or not math.isfinite(ppm) or abs(mean-ppm) > .005001
                or not RATE*windows <= measured < (RATE+9600)*windows or outside > windows):
            raise ValueError("inconsistent clock measurement")
        result["clock"] = dict(mean_ppm=ppm, measured=measured, windows=windows, outside_limit=outside)
    if "coverage" in track:
        coverage = track["coverage"]
        accepted = integer(coverage, "accepted", 1)
        pending = integer(coverage, "pending", 1)
        interrupted = integer(coverage, "interrupted")
        if (integer(coverage, "measured") != measured or pending >= RATE+9600
                or measured+pending+interrupted != accepted):
            raise ValueError("inconsistent clock coverage")
        result["coverage"] = dict(accepted=accepted, interrupted=interrupted, pending=pending,
                                  measured_percent=100*measured/accepted)
    packet_summary(track, result)
    if "empty_returns" in track:
        result["timestamp_gaps"] = integer(track, "timestamp_gaps")
        result["empty_returns"] = empty_returns(track, result, mixed)
    return result


def comparison(pulses, seconds, frames):
    """Recheck the signed endpoints and extrema using the same rules as the probe reader."""
    keys = ("pairs", "system_first", "system_last", "first_frames", "last_frames",
            "min_frames", "max_frames", "change_frames")
    values = [integer(pulses, k, -RATE) for k in keys]
    verified = checked_pulses(seconds, frames, *values)
    return dict(verified, peak_change_frames=pulse_excursion(verified)["frames"])


def saved_mixer_ranges(report, mixed):
    traces, inputs = {}, {}
    for name in INPUTS:
        if "mix_losses" not in report[name]:
            continue
        trace = report[name]["mix_losses"]
        if type(trace["complete"]) is not bool:
            raise ValueError("invalid mixer trace status")
        traces[name] = trace
        if not trace["complete"]:
            if trace.get("spans"):
                raise ValueError("unexpected partial mixer ranges")
            continue
        rows = trace["spans"]
        if not isinstance(rows, list) or len(rows) > 768:
            raise ValueError("invalid saved mixer ranges")
        previous = 0
        inputs[name] = []
        for row in rows:
            start = integer(row, "start")
            end = start + integer(row, "frames", 1)
            if not previous <= start < end <= mixed:
                raise ValueError("invalid saved mixer range")
            inputs[name].append((start, end))
            previous = end
        if sum(b-a for a, b in inputs[name]) != report[name]["missing"]:
            raise ValueError("inconsistent saved mixer loss")
    if len(traces) == 1:
        raise ValueError("incomplete dual-input mixer traces")
    return traces, inputs


def drift_windows(report, summary):
    """Rebuild drift windows from numeric observations only, without copying saved estimates."""
    from pulse_pairs import checked_trace, pulse_windows, trace_seconds

    saved = report["pulse_trace"]
    pairs, seconds = saved["pairs"], saved["missing_by_second"]
    if (not summary or not isinstance(pairs, list) or len(pairs) != summary["pairs"]
            or not isinstance(seconds, list) or len(seconds) != trace_seconds(report)):
        raise ValueError("incomplete device pulse trace")
    positions = [(integer(row, "system"), integer(row, "microphone")) for row in pairs]
    counts = [(integer(row, "system"), integer(row, "microphone")) for row in seconds]
    shared = [integer(row, "both") for row in seconds] if any("both" in row for row in seconds) else None
    saved_mixer_ranges(report, report["mixed_frames"])
    trace = checked_trace(report, positions, counts, shared)
    return pulse_windows(trace, report["mixed_frames"])


def worker_slice(report):
    if "audio_worker_slice_us" not in report:
        return {}
    if report.get("report_type") is not None or integer(report, "audio_worker_slice_us") != 500:
        raise ValueError("invalid PipeWire worker slice")
    return {"audio_worker_slice_us": 500}


def interruption_summary(report, mixed, either, shared):
    """Recheck saved JSON independently for each capture. Copy only measured fields."""
    from probe_continuity import check_sources, merged_ranges, validate_interruptions

    saved = report["interruptions"]
    result = {k: integer(saved, k) for k in ("confirmed", "unconfirmed", "wait_frames", "longest_frames")}
    if "brief_frames" in saved:
        result["brief_frames"] = integer(saved, "brief_frames")
    if "longest_wait" in saved:
        result["longest_wait"] = {k: integer(saved["longest_wait"], k)
                                  for k in ("start", "end", "missing", "brief")}
    if "wait_sources" in saved:
        result["wait_sources"] = {k: integer(saved["wait_sources"], k) for k in (*INPUTS, "both")}
    if ("input_returns" in saved or "return_zeros" in saved) and "wait_sources" not in saved:
        raise ValueError("missing recovery source counts")
    if "input_returns" in saved:
        values = saved["input_returns"]
        result["input_returns"] = {k: None if values[k] is None else integer(values, k) for k in INPUTS}
    if "return_zeros" in saved:
        zeros = saved["return_zeros"]
        if (not isinstance(zeros, list) or len(zeros) != 2
                or any(not isinstance(pair, list) or len(pair) != 2 for pair in zeros)
                or any(type(n) is not int or not 0 <= n <= 480 for pair in zeros for n in pair)):
            raise ValueError("invalid stable return zeros")
        result["return_zeros"] = [pair.copy() for pair in zeros]

    traces, inputs = saved_mixer_ranges(report, mixed)
    spans, _ = merged_ranges(traces or None)
    if spans is not None and sum(b-a for a, b in spans) != either:
        raise ValueError("inconsistent shared mixer loss")
    if "longest_wait" in result:
        verified = spans is not None
        if saved.get("verified_ranges") is not verified:
            raise ValueError("incorrect recovery verification status")
        result["verified_ranges"] = verified
    elif "verified_ranges" in saved:
        raise ValueError("no recovered wait to verify")
    validate_interruptions(result, mixed, either, spans, inputs=inputs)
    check_sources(result, report, shared, inputs)
    return result


def capture(report, *, baseline):
    if (report.get("interrupted", False) is not False or "interrupted_worker" in report
            or "interrupted_waits" in report or "dispatch_stop" in report):
        raise ValueError("expected a completed probe")
    seconds, frames = bounds(report)
    if report.get("report_type") not in (None, "offline_clock_replay"):
        raise ValueError("unknown probe type")
    needs = []
    if report.get("report_type") == "offline_clock_replay":
        needs.append("offline_replay")
    if baseline and (seconds < 3600 or frames < HOUR):
        needs.append("short_mix")
    tracks = {name: track_summary(report[name], frames) for name in INPUTS}
    if report.get("report_type") == "offline_clock_replay" and any("empty_returns" in t for t in tracks.values()):
        raise ValueError("unexpected PipeWire EMPTY returns in offline replay")
    for field in ("packet_sizes", "packet_counts", "rejected_positions", "packet_transitions",
                  "gap_adjustments", "returning_packets"):
        observed = [field in tracks[name] for name in INPUTS]
        if any(observed) and (not all(observed) or report.get("report_type") is not None):
            raise ValueError("inconsistent dual-input packet evidence")
    # Both PipeWire inputs share the trace setting within one take. A new
    # selection can have a different setting from the original baseline.
    traced = [name for name in INPUTS if "runnable_waits" in tracks[name]]
    if traced and (len(traced) != len(INPUTS) or report.get("report_type") == "offline_clock_replay"):
        raise ValueError("expected a complete dual-input scheduler trace from a live capture")
    if ("late" in tracks["system"]) != ("late" in tracks["microphone"]):
        raise ValueError("missing late frames for one input")
    if any("gap_lateness" in t for t in tracks.values()):
        if any(integer(report[k], "timestamp_gaps") and "gap_lateness" not in tracks[k] for k in INPUTS):
            raise ValueError("missing late gap groups for one input")
    system, mic = (tracks[k]["missing"] for k in INPUTS)
    both = integer(report, "both_missing")
    if not max(0, system+mic-frames) <= both <= min(system, mic):
        raise ValueError("impossible simultaneous loss")
    if baseline:
        for name, track in tracks.items():
            if track["clock"] is None:
                needs.append(name+"_clock_unavailable")
            if track["coverage"] is None:
                needs.append(name+"_coverage_unavailable")
    pulses = None
    if "pulses" in report:
        pulses = comparison(report["pulses"], seconds, frames)
    else:
        needs.append("no_pulse_comparison")
    result = dict(requested_seconds=seconds, mixed_frames=frames, any_missing=system+mic-both,
                  both_missing=both, only_missing=dict(system=system-both, microphone=mic-both),
                  tracks=tracks, pulses=pulses, limitations=needs)
    result.update(worker_slice(report))
    if "pulse_trace" in report:
        result["pulse_windows"] = drift_windows(report, pulses)
    if "interruptions" in report:
        result["interruptions"] = interruption_summary(report, frames, result["any_missing"], both)
    if "worker" in report:
        if report.get("report_type") is not None:
            raise ValueError("unexpected worker counters in offline replay")
        result["worker"] = worker_rates(report["worker"])
    return result


def stopped(report):
    """Keep only the measured prefix. It cannot identify what stopped the device."""
    seconds, frames = bounds(report)
    rows = report.get("seconds")
    if (report.get("interrupted") is not True or report.get("report_type") is not None
            or "worker" in report
            or not isinstance(rows, list) or seconds < 3 or frames >= seconds*RATE
            or len(rows) != (frames+RATE-1)//RATE):
        raise ValueError("invalid interruption prefix")
    ending = None
    if "ending_frames" in report:
        ending = {k: integer(report["ending_frames"], k) for k in (*INPUTS, "both")}
        if (max(ending.values()) > frames
                or ending["both"] != min(ending["system"], ending["microphone"])):
            raise ValueError("invalid terminal missing interval")
    missing = dict.fromkeys(INPUTS, 0)
    markers = dict.fromkeys(INPUTS, 0)
    shared = "both_missing" in report
    both = 0
    for i, row in enumerate(rows):
        size = min(RATE, frames-i*RATE)
        losses = row["missing"]
        if integer(row, "frames") != size or ("both" in losses) != shared:
            raise ValueError("incomplete interruption bucket")
        for name in INPUTS:
            lost = integer(losses, name)
            count = integer(row["markers"], name)
            # A final marker may finish its quiet guard in the next second,
            # but never inside the known missing tail.
            available_end = frames - (ending[name] if ending else 0)
            overhang = min(671, max(0, available_end-i*RATE-size))
            required = max(0, count*672-overhang) + (240 if i == 0 and count else 0)
            if lost+required > size:
                raise ValueError("invalid interruption counts")
            if ending is not None:
                start = frames-ending[name]-i*RATE
                if lost < size-max(0, start) or (0 < start <= size and lost == size):
                    raise ValueError("terminal loss differs from measured seconds")
            missing[name] += lost
            markers[name] += count
        if shared:
            overlap = integer(losses, "both")
            check_intersection(losses["system"], losses["microphone"], overlap, size)
            if ending and overlap < size-max(0, frames-ending["both"]-i*RATE):
                raise ValueError("missing shared terminal loss")
            both += overlap
    if shared and both != integer(report, "both_missing"):
        raise ValueError("shared interruption totals disagree")
    result = dict(requested_seconds=seconds, mixed_frames=frames, missing=missing, markers=markers,
                  both_missing=both if shared else None, ending_frames=ending)
    if shared:
        result["only_missing"] = {k: n-both for k, n in missing.items()}
        result["any_missing"] = sum(missing.values()) - both
    result.update(worker_slice(report))
    if "interrupted_worker" in report:
        if ending is None or not shared:
            raise ValueError("interrupted worker needs a measured ending and shared loss")
        result["worker"] = worker_rates(report["interrupted_worker"])
    if "dispatch_stop" in report:
        if ending is None or not shared:
            raise ValueError("dispatch stop needs measured terminal loss")
        result["dispatch_stop"] = stop_summary(report["dispatch_stop"], report.get("interrupted_worker"))
    if "interrupted_waits" in report:
        waits = report["interrupted_waits"]
        if ending is None or not shared or not isinstance(waits, dict) or set(waits) != set(INPUTS):
            raise ValueError("invalid interrupted waits")
        result["runnable_waits"] = {name: runnable_summary(waits[name]) for name in INPUTS}
        if "inputs" in report:
            for name in INPUTS:
                accepted = integer(report["inputs"][name], "accepted_packets", 1)
                if accepted > result["runnable_waits"][name]["packets"]:
                    raise ValueError("more accepted packets than interrupted raw packets")
    return result


def restart_change(baseline, restarted):
    """Fresh minus baseline, using each completed take's own clocks and denominators."""
    if any("offline_replay" in take["limitations"] for take in (baseline, restarted)):
        return None

    def delta(old, new, scale, numerator, denominator):
        a, b = old[denominator], new[denominator]
        if not a or not b:
            return None
        return (new[numerator]*a-old[numerator]*b)*scale/(a*b)

    def missing(key, name=None):
        def row(take):
            source = take["tracks"][name] if name else take
            return dict(lost=source[key], total=take["mixed_frames"])
        return delta(row(baseline), row(restarted), 60_000, "lost", "total")

    result = dict(any_missing_ms_per_minute=missing("any_missing"),
                  both_missing_ms_per_minute=missing("both_missing"))
    for name in INPUTS:
        old, new = (take["tracks"][name] for take in (baseline, restarted))
        values = dict(missing_ms_per_minute=missing("missing", name), clock_mean_ppm=None,
                      rejected_per_1000_packets=None, gap_wait_reached_percentage_points=None)
        if old["clock"] and new["clock"]:
            values["clock_mean_ppm"] = new["clock"]["mean_ppm"]-old["clock"]["mean_ppm"]
        if "packet_counts" in old and "packet_counts" in new:
            values["rejected_per_1000_packets"] = delta(
                old["packet_counts"], new["packet_counts"], 1000, "rejected", "raw")
        if "runnable_waits" in old and "runnable_waits" in new:
            values["gap_wait_reached_percentage_points"] = delta(
                old["runnable_waits"]["gap"], new["runnable_waits"]["gap"], 100, "reached", "measured")
        result[name] = values

    result["worker_wait_ms_per_second"] = None
    if all(take.get("worker", {}).get("wait_observed") for take in (baseline, restarted)):
        result["worker_wait_ms_per_second"] = delta(
            baseline["worker"], restarted["worker"], 1000, "runnable_wait_ns", "elapsed_ns")
    return result


def review(baseline, origin, *, permission=None, hotplug=None):
    hour = capture(baseline, baseline=True)
    recovery = {}
    for event, reports in (("permission", permission), ("hotplug", hotplug)):
        if reports is None:
            continue
        prefix, restart = reports
        fresh = capture(restart, baseline=False)
        recovery[event] = dict(interrupted=stopped(prefix), restarted=fresh,
                               restart_change=restart_change(hour, fresh))
    complete = len(recovery) == 2 and all(not item["restarted"]["limitations"] for item in recovery.values())
    return dict(declared_origin=origin, baseline=hour, recovery=recovery,
                physical_hour_for_review=origin == "physical" and not hour["limitations"],
                physical_recovery_for_review=origin == "physical" and complete)


def unique_fields(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate report field")
    return row


def read(path):
    with path.open(encoding="utf-8-sig") as file:
        return json.load(file, object_pairs_hook=unique_fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path, help="one complete audio_probe_report JSON")
    parser.add_argument("--origin", choices=("physical", "synthetic", "unknown"), default="unknown",
                        help="operator declaration for the supplied observations")
    for name in ("permission", "hotplug"):
        parser.add_argument("--"+name, nargs=2, type=Path, metavar=("STOPPED", "RESTARTED"),
                            help="separate interrupted and fresh probe JSON files for "+name)
    args = parser.parse_args()
    try:
        pairs = {name: getattr(args, name) for name in ("permission", "hotplug") if getattr(args, name)}
        paths = [args.baseline, *(path for pair in pairs.values() for path in pair)]
        for i, path in enumerate(paths):
            if any(path.samefile(other) for other in paths[:i]):
                raise ValueError("reused observation")
        observations = {name: [read(path) for path in pair] for name, pair in pairs.items()}
        result = review(read(args.baseline), args.origin, **observations)
        print(json.dumps(result, indent=2, allow_nan=False))
    except (OSError, KeyError, ValueError, OverflowError, TypeError, AttributeError, RecursionError):
        parser.error("invalid or unreadable dual-input evidence")
    if not result["physical_hour_for_review"]:
        parser.exit(1, "physical hour evidence incomplete\n")
    if pairs and not result["physical_recovery_for_review"]:
        parser.exit(1, "physical recovery evidence incomplete\n")


if __name__ == "__main__":
    main()
