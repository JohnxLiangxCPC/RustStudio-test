"""Cross-check positive native returns on contiguous, gapped and other packet pairs."""
import re

KINDS = ("contiguous", "gap", "other")
FIELDS = ("pairs", "measured", "positive", "polls", "max_result", "wall_ns", "cpu_ns", "peak_ns")
ROW = re.compile(r"(contiguous|gap|other) total (\d{1,20}), measured (\d{1,20}), "
                 r"with positive results (\d{1,20}), polls (\d{1,20}), max result (\d{1,10}), "
                 r"elapsed (\d{1,39}) ns, CPU (\d{1,39}) ns, peak pair (\d{1,20}) ns")


def gap_totals(gaps):
    """Reconstruct the gap row using the independently validated per-pair observations."""
    work = [g["dispatch"]["earlier"] for g in gaps if g["dispatch"]["earlier"] is not None]
    ready = [group["other"]["ready"] for group in work if "ready" in group.get("other", {})]
    return dict(pairs=len(gaps), measured=len(work), positive=len(ready),
                polls=sum(r["count"] for r in ready), max_result=max((r["max_result"] for r in ready), default=0),
                wall_ns=sum(r["wall_ns"] for r in ready), cpu_ns=sum(r["cpu_ns"] for r in ready),
                peak_ns=max((r["wall_ns"] for r in ready), default=0))


def gap_widths(text, name, gaps):
    """Rebuild the width classes using each input's packet before the jump."""
    lines = [s for s in text.splitlines() if s.startswith(f"{name} gap widths:")]
    if not gaps:
        if lines:
            raise ValueError("unexpected width summary without gaps")
        return None
    lengths = []
    one = multiple = other = 0
    for gap in gaps:
        length, width = gap["prior_frames"], gap["frames"]
        if not (type(length) is int and 0 < length < 2**64
                and type(width) is int and 96 < width < 2**64):
            raise ValueError("invalid packet or gap length")
        lengths.append(length)
        periods, remainder = divmod(width, length)
        if remainder:
            other += 1
        elif periods == 1:
            one += 1
        else:
            multiple += 1
    low, high = min(lengths), max(lengths)
    if lines != [f"{name} gap widths: prior packet {low} to {high} frames, one length {one}, "
                 f"multiple lengths {multiple}, other {other}"]:
        raise ValueError("gap widths disagree with prior packets")
    return dict(minimum_prior_frames=low, maximum_prior_frames=high, one=one, multiple=multiple, other=other)


def raw_gap_waits(text, name, gaps):
    """Check every raw gap before clipping to the mixer or the profiler window."""
    prefix = f"{name} raw gap runnable wait:"
    lines = [s for s in text.splitlines() if s.startswith(prefix)]
    if not gaps:
        if lines:
            raise ValueError("unexpected runnable wait summary without gaps")
        return None
    buckets = {key: dict(gaps=0, frames=0) for key in ("below", "reached", "unavailable")}
    # gap_widths has already verified each prior length and raw gap width.
    for gap in gaps:
        wait = gap["wait_ns"]
        key = "unavailable"
        if wait is not None:
            if type(wait) is not int or not 0 <= wait < 2**64:
                raise ValueError("invalid raw gap runnable wait")
            minimum_ns = (gap["prior_frames"] * 10**9 + 47999) // 48000
            key = "reached" if wait >= minimum_ns else "below"
        buckets[key]["gaps"] += 1
        buckets[key]["frames"] += gap["frames"]

    def show(bucket):
        row = buckets[bucket]
        return f"{row['gaps']} gaps {row['frames']} frames"

    if lines != [f"{prefix} below prior duration {show('below')}, at least prior duration {show('reached')}, "
                 f"unavailable {show('unavailable')}"]:
        raise ValueError("raw gap waits disagree with per-packet timings")
    return buckets


def check_ready_prefix(total, retained, omitted):
    """Allow a peak outside the retained prefix only if the residual can contain it."""
    count = total["pairs"] - retained["pairs"]
    measured = total["measured"] - retained["measured"]
    positive = total["positive"] - retained["positive"]
    polls = total["polls"] - retained["polls"]
    wall = total["wall_ns"] - retained["wall_ns"]
    cpu = total["cpu_ns"] - retained["cpu_ns"]
    peak = total["peak_ns"]
    if (count != omitted or not 0 <= positive <= measured <= count or polls < positive
            or bool(polls) != bool(positive) or not 0 <= cpu <= wall <= peak*positive
            or peak < retained["peak_ns"] or peak > retained["peak_ns"] and wall < peak
            or total["max_result"] < retained["max_result"]
            or not positive and total["max_result"] != retained["max_result"]):
        raise ValueError("ready pairs disagree with the recorded gaps")


def wait_buckets(prefix, lines):
    bucket = r"(\d{1,20}) gaps (\d{1,39}) frames"
    pattern = f"{prefix}: below prior duration {bucket}, at least prior duration {bucket}, unavailable {bucket}"
    if len(lines) != 1 or not (match := re.fullmatch(pattern, lines[0])):
        raise ValueError("invalid raw gap wait summary")
    keys = ("below", "reached", "unavailable")
    values = list(map(int, match.groups()))
    total = {key: dict(gaps=values[2*i], frames=values[2*i+1]) for i, key in enumerate(keys)}
    pending = {key: row.copy() for key, row in total.items()}
    return total, pending


def pair_waits(text, name, groups, label, field):
    prefix = f"{name} {label}:"
    rows = [s[len(prefix):].strip() for s in text.splitlines() if s.startswith(prefix)]
    if not rows:
        return False  # Archived logs may lack this group.
    for kind, row in zip(KINDS, rows, strict=True):
        match = re.fullmatch(rf"{kind} below prior duration (\d{{1,20}}), at least prior duration "
                             r"(\d{1,20}), unavailable (\d{1,20})", row)
        if not match:
            raise ValueError(f"invalid {label} summary")
        counts = dict(zip(("below", "reached", "unavailable"), map(int, match.groups()), strict=True))
        if field == "single" and sum(counts.values()) > groups[kind]["positive"]:
            raise ValueError("single waits exceed positive pairs")
        if field == "runnable" and sum(counts.values()) != groups[kind]["pairs"]:
            raise ValueError("runnable waits must cover every pair")
        groups[kind][field] = counts
    return True


def runnable_waits(text, name, groups):
    """Check all pairs, even when the gap trace is truncated or absent."""
    if not pair_waits(text, name, groups, "pair runnable wait", "runnable"):
        return
    prefix = f"{name} raw gap runnable wait"
    lines = [line for line in text.splitlines() if line.startswith(prefix)]
    if not groups["gap"]["pairs"] and not lines:
        return
    total, _ = wait_buckets(prefix, lines)
    if not groups["gap"]["pairs"] or groups["gap"]["runnable"] != {k: v["gaps"] for k, v in total.items()}:
        raise ValueError("runnable pair counts disagree with raw gaps")


def single_ready_waits(text, name, gaps, groups, retained):
    """Only one complete intervening poll can supply one unambiguous wait."""
    if not pair_waits(text, name, groups, "single ready wait", "single"):
        return
    pending = groups["gap"]["single"].copy()
    for gap in gaps:
        work = gap["dispatch"]["earlier"] or {}
        ready = work.get("other", {}).get("ready")
        if not ready or sum(row["count"] for row in work.values()) != 1:
            continue
        wait = ready["wait_ns"]
        prior = gap["prior_frames"]
        if ready["count"] != 1 or not 0 < prior < 2**64:
            raise ValueError("invalid single ready poll")
        key = "unavailable" if wait is None else "reached" if wait*48000 >= prior*10**9 else "below"
        pending[key] -= 1
    hidden = groups["gap"]["positive"] - retained["positive"]
    if min(pending.values()) < 0 or sum(pending.values()) > hidden:
        raise ValueError("single waits disagree with retained gaps")


def ready_pairs(text, name, gaps, *, omitted=0):
    prefix = f"{name} ready pairs:"
    lines = [line[len(prefix):].strip() for line in text.splitlines() if line.startswith(prefix)]
    groups = {}
    for kind, line in zip(KINDS, lines, strict=True):
        row = ROW.fullmatch(line)
        if not row or row[1] != kind:
            raise ValueError("unexpected ready-pair group")
        values = tuple(map(int, row.groups()[1:]))
        pairs, measured, positive, polls, result, wall, cpu, peak = values
        if (not positive <= measured <= pairs < 2**64 or not positive <= polls < 2**64
                or bool(positive) != bool(polls) or bool(positive) != bool(result) or result >= 2**31
                or not peak <= wall <= peak * positive or peak >= 2**64 or cpu > wall
                or not positive and peak):
            raise ValueError("inconsistent ready-pair totals")
        groups[kind] = dict(zip(FIELDS, values, strict=True))
    packets, = re.findall(rf"^{name} input: (\d{{1,20}}) packets, forward gaps ", text, re.M)
    if not 0 < int(packets) < 2**64 or sum(t["pairs"] for t in groups.values()) != int(packets)-1:
        raise ValueError("packet count disagrees with ready-pair totals")
    retained = gap_totals(gaps)
    check_ready_prefix(groups["gap"], retained, omitted)
    runnable_waits(text, name, groups)
    single_ready_waits(text, name, gaps, groups, retained)
    return groups
