"""Join zero-channel label failures to actual pre-gain reads and worker waits."""
from collections import Counter
import re

from clock_rejections import rejected
from numbered_returns import PACKET
from pipewire_cycles import dispatch_scheduler
from pipewire_retry_recording import pre_gain_span, zero_packets
from worker_trace_pair import NODES, ProfileBreak, _counter_rows, _gap_counter_bounds


def mix_window(evidence, track, missing):
    """Compare run-local reads with the complete 60-second system loss list."""
    from capture_slice_xruns import number

    end = 60 * 48_000
    last = total = 0
    losses = []
    for loss in track["losses"]:
        start, frames = number(loss["start"]), number(loss["frames"])
        if not frames or start < last or start+frames > end:
            raise ValueError("invalid system loss interval")
        last = start+frames
        total += frames
        losses.append((start, last))
    if total != number(missing):
        raise ValueError("incomplete system loss list")

    before = after = unchecked = overlap = 0
    for run in evidence["runs"]:
        start = run["start"]
        stop = start+PACKET*run["count"]
        left = max(0, min(0, stop)-start)
        right = max(0, stop-max(start, end))
        lost = sum(max(0, min(b, stop)-max(a, start)) for a, b in losses)
        read = run["read"]
        unseen = read["unchecked"]-left-right
        if unseen < 0 or not read["missing"] <= lost <= read["missing"]+unseen:
            raise ValueError("zero reads disagree with mixer positions")
        before += left
        after += right
        unchecked += unseen
        overlap += lost
    return dict(before=before, after=after, unchecked_inside=unchecked, loss_overlap=overlap)


def masks(data):
    result = {}
    for row in data["channels"]:
        mask = (row["left"]["zeros"] == PACKET) + 2*(row["right"]["zeros"] == PACKET)
        if mask:
            result[row["packet"]] = mask
    return result


def accepted_runs(packets):
    """Exactly the stream ordering and raw adjacency used by ZeroTrace."""
    runs = []
    for row in packets:
        if row["rejected"]:
            continue
        p, start, mask = row["packet"], row["start"], row["mask"]
        if (runs and runs[-1]["packet"]+runs[-1]["count"] == p and runs[-1]["mask"] == mask
                and runs[-1]["start"]+PACKET*runs[-1]["count"] == start):
            runs[-1]["count"] += 1
        else:
            runs.append(dict(packet=p, count=1, start=start, mask=mask))
    return runs


def longest_received(runs):
    """Reconstruct the first maximum from accepted packets and all pre-gain buckets."""
    complete = [r for r in runs if r["mask"] == 3 and r["read"]["both"] == r["count"]*PACKET]
    if not complete:
        return None
    first = max(complete, key=lambda r: r["count"])
    return dict(packet=first["packet"], count=first["count"], start=first["start"],
                frames=first["count"]*PACKET)


def capture(text, data, sizes, records, lower, upper):
    zero = zero_packets(text, "system")
    expected = masks(data)
    if len(expected) > 64 or list(zero) != list(expected):
        raise ValueError("incomplete zero packet trace")
    refused, totals = rejected(text, "system", sizes)
    if totals["omitted"]:
        raise ValueError("incomplete clock decisions")
    packets, pairs = [], []
    for p, raw in zero.items():
        mask = expected[p]
        failed = p in refused
        if (raw["mask"] != mask or raw["frames"] != PACKET
                or raw["clock"] not in (None, "rejected" if failed else "accepted")
                or failed and refused[p][1] != raw["cycle"]):
            raise ValueError("zero packet identity mismatch")
        line, = re.findall(rf"^system delivery dispatch: packet {p} (.*)$", text, re.M)
        timing = dispatch_scheduler(line, "system")
        previous = raw["previous"]
        if (previous == "none") != (p == 0):
            raise ValueError("invalid previous zero packet edge")
        before = int(previous.split()[0]) if p else raw["cycle"]
        step = raw["cycle"]-before if p else None
        offset = int(previous.split()[-1]) if p else None
        if failed:
            check_rejection(refused[p][0], raw["start"], step, offset)
        pairs.append((before, raw["cycle"]))
        packets.append(dict(packet=p, start=raw["start"], mask=mask, rejected=failed,
                            wait_ns=timing["runnable_wait_ns"] if timing else None,
                            cycle_step=step, offset=offset, xruns=None))

    # Retain the independently usable PCM data on a bad profile. The main
    # recording check still rejects skips and backwards timestamps.
    if packets:
        try:
            counters = _counter_rows(records, lower, upper, allow_equal=True)
        except ProfileBreak:
            pass
        else:
            ranges = _gap_counter_bounds(counters, lower, upper, pairs, NODES[0])
            for row, bounds in zip(packets, ranges, strict=True):
                row["xruns"] = bounds

    runs = accepted_runs(packets)
    reads = re.findall(r"^system zero read: packet (\d+) ", text, re.M)
    if list(map(int, reads)) != [r["packet"] for r in runs]:
        raise ValueError("inconsistent zero read starts")
    for run in runs:
        run["read"] = pre_gain_span(text, "system", run["packet"], run["count"]*PACKET)
        if run["read"] is None:
            raise ValueError("partial pre-gain observation")
    result = dict(packets=packets, runs=runs)
    # Older fixtures did not print a summary. Never infer it was emitted.
    lines = re.findall(r"^system longest retained stereo silence(.*)$", text, re.M)
    if lines:
        line, = lines
        match = re.fullmatch(r": packet (\d+) count (\d+), start (-?\d+) frames (\d+)\. "
                             r"Both channels were zero before gain at every position, with no missing frames\.", line)
        if not match:
            raise ValueError("invalid stereo silence summary")
        row = dict(zip(("packet", "count", "start", "frames"), map(int, match.groups()), strict=True))
        if row != longest_received(runs):
            raise ValueError("stereo silence disagrees with pre-gain reads")
        result["longest_received"] = row
    return result


def check_rejection(row, start, step, offset):
    if (row["start"] != start or row["frames"] != PACKET or row.get("cycle_step") != step
            or row.get("start_step") != (None if offset is None else offset+PACKET)):
        raise ValueError("zero packet disagrees with rejected clock transition")


def summarize(data, refused):
    from full_hd_empty_returns import counter_range

    expected = masks(data)
    evidence = data["zero_reads"]
    packets = evidence["packets"]
    if len(expected) > 64 or list(expected) != [p["packet"] for p in packets]:
        raise ValueError("zero deliveries differ from failed channel indices")
    totals = Counter()
    for row in packets:
        p, wait = row["packet"], row["wait_ns"]
        if (type(p) is not int or type(row["mask"]) is not int or row["mask"] != expected[p]
                or type(row["start"]) is not int or row["rejected"] is not (p in refused)
                or wait is not None and (type(wait) is not int or wait < 0)
                or any((type(row[k]) is not int if p else row[k] is not None)
                       for k in ("cycle_step", "offset"))):
            raise ValueError("inconsistent zero delivery")
        if p in refused:
            check_rejection(refused[p], row["start"], row["cycle_step"], row["offset"])
        bounds = counter_range(row["xruns"])
        if bounds is not None and (not p or row["cycle_step"] <= 0):
            raise ValueError("non-forward zero counter edge")
        totals["unobserved" if bounds is None else "flat" if bounds[1] == 0 else
               "rise" if bounds[0] else "ambiguous"] += 1
        totals["wait_unknown" if wait is None else
               "wait_period" if wait*48_000 >= PACKET*10**9 else "wait_short"] += 1

    counts = Counter()
    for raw, actual in zip(accepted_runs(packets), evidence["runs"], strict=True):
        if any(type(actual[k]) is not int or actual[k] != value for k, value in raw.items()):
            raise ValueError("zero run identity mismatch")
        read = actual["read"]
        if (set(read) != {"neither", "left", "right", "both", "missing", "unchecked"}
                or any(type(v) is not int or v < 0 for v in read.values())
                or sum(read.values()) != raw["count"]*PACKET):
            raise ValueError("zero read counts disagree")
        counts.update(read)
    result = dict(raw=len(packets), rejected=sum(p in refused for p in expected),
                  counter_edges=dict(totals), pre_gain=dict(counts))
    if "longest_received" in evidence:
        row = evidence["longest_received"]
        if (not isinstance(row, dict) or any(type(v) is not int for v in row.values())
                or row != longest_received(evidence["runs"])):
            raise ValueError("invalid retained stereo silence")
        result["longest_received"] = row
    return result
