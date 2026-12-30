"""Selected offline device checks for the synthetic wait-count fixture."""
from mix_buckets import RATE
from pulse_pairs import one


def timestamp_summary(name, jumps, widest):
    if (jumps and widest <= RATE // 500) or (not jumps and widest):
        raise ValueError(f"inconsistent {name} timestamp gap width")
    return dict(timestamp_gaps=jumps, widest_jump=widest)


def gap_timing_totals(text, name, timing):
    """Use aggregate counters only. Raw gap details may end at packet gap 64."""
    from full_hd_pairs import wait_buckets
    from recording_xrun_windows import dequeue_phases, event_coverage, late_coverage

    def rows(label):
        return [line for line in text.splitlines() if line.startswith(f"{name} {label}")]

    lines = rows("raw gap late intervals")
    phases = rows("late dequeue at raw gaps")
    before = rows("late dequeue before final wait")
    other = rows("late dequeue other waits")
    if other and (len(other) != 1 or not before):
        raise ValueError("unpaired or duplicate other wait summary")
    if before and (len(before) != 1 or not phases):
        raise ValueError("unpaired or duplicate pre-wait summary")
    if not timing["timestamp_gaps"]:
        if lines or phases:
            raise ValueError("gap timing without timestamp gaps")
        return
    if "runnable_waits" not in timing or not lines:
        raise ValueError("missing scheduler or late interval groups")
    total, _ = wait_buckets(f"{name} raw gap runnable wait", rows("raw gap runnable wait"))
    groups = late_coverage(text, name, lines, total, {k: [0]*4 for k in total})
    labels = ("dequeue_only", "delivery_only", "both", "neither")
    timing["gap_lateness"] = {k: dict(zip(labels, v["total"], strict=True)) for k, v in groups.items()}
    if phases:
        line, = phases
        events = event_coverage(name, rows("raw gap final event wait"), [], [], [], [],
                                total["below"], timing["widest_jump"])
        coverage = dict(late=groups, final_events=events)
        timing["dequeue_phases"] = dequeue_phases(
            name, line, [], [], [], coverage, before_line=before[0] if before else None,
            other_line=other[0] if other else None)["total"]


def device_row(text, name, mixed, *, recovery):
    aligned, total, missing, resets, rejected, runs, longest = one(
        text, f"{name}: ",
        r"(\d+)/(\d+) aligned frames, missing (\d+), peak \d+\.\d+, discontinuities \d+, "
        r"resyncs (\d+), rejected (\d+), latest rate (?:unavailable|[+-]\d+\.\d+ ppm), "
        r"missing runs (\d+), longest (\d+) frames")
    packets, jumps, widest, overlaps, repeats, backwards = one(
        text, f"{name} input: ", r"(\d+) packets, forward gaps (\d+), widest (\d+) frames, "
        r"overlaps (\d+), repeated timestamps (\d+), backwards (\d+)")
    if jumps + overlaps + repeats + backwards >= packets:
        raise ValueError(f"inconsistent {name} timestamp counts")
    gaps = one(text, f"{name} missing frames: ", r"expired (\d+), holes (\d+), underrun (\d+)")
    if total != mixed or aligned + missing != total or rejected >= packets:
        raise ValueError(f"inconsistent {name} input totals")
    if missing:
        if not 1 <= runs <= missing or not longest + runs - 1 <= missing <= runs * longest:
            raise ValueError(f"inconsistent {name} gap counts")
    elif runs:
        raise ValueError(f"unexpected {name} gaps")
    timing = timestamp_summary(name, jumps, widest)
    if " pair runnable wait:" in text:
        from full_hd_pairs import ready_pairs

        # This reader checks whole-input totals only. It does not retain the
        # individual gap rows, even when the probe printed a trace prefix.
        groups = ready_pairs(text, name, [], omitted=jumps)
        if "runnable" not in groups["gap"]:
            raise ValueError(f"missing {name} runnable waits")
        timing["runnable_waits"] = dict(
            packets=packets, **{kind: group["runnable"] for kind, group in groups.items()})
    if " raw gap late intervals" in text or " late dequeue " in text:
        gap_timing_totals(text, name, timing)
    if recovery:
        _, start = gap_offsets(text, name, jumps, runs, longest, mixed)
        timing.update(missing_runs=runs, longest_gap_start=start)
    return packets, rejected, resets, missing, longest, gaps, None, timing
