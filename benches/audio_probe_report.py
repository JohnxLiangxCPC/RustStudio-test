"""Selected offline device checks for the synthetic wait-count fixture."""
from mix_buckets import RATE
from pulse_pairs import one


def timestamp_summary(name, jumps, widest):
    if (jumps and widest <= RATE // 500) or (not jumps and widest):
        raise ValueError(f"inconsistent {name} timestamp gap width")
    return dict(timestamp_gaps=jumps, widest_jump=widest)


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
    if recovery:
        _, start = gap_offsets(text, name, jumps, runs, longest, mixed)
        timing.update(missing_runs=runs, longest_gap_start=start)
    return packets, rejected, resets, missing, longest, gaps, None, timing
