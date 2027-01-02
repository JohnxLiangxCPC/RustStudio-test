"""Match rejected raw packets to delivery indices, without exporting clock origins."""
from collections import Counter
import re

from pipewire_cycles import empty_declaration, packet_reasons, ticks
from recording_xruns import gap_history


def rejected(text, name, sizes):
    """Check the bounded prefix against independent packet and frame totals."""
    total, = re.findall(rf"^{name}: .*?, rejected (\d{{1,20}}), latest rate ", text, re.M)
    header, = re.findall(rf"^{name} clock rejections: (.*)$", text, re.M)
    prefix = f"{name} clock rejection:"
    lines = [line for line in text.splitlines() if line.startswith(prefix)]
    match = re.fullmatch(r"(\d{1,2}) retained, (\d{1,20}) omitted, (\d{1,39}) omitted frames", header)
    if not match:
        raise ValueError("invalid clock rejection header")
    kept, omitted, frames = map(int, match.groups())
    low, high = sizes["min_frames"], sizes["max_frames"]
    if (not kept+omitted == int(total) <= sizes["packets"] or kept != min(64, int(total))
            or kept != len(lines) or not low*omitted <= frames <= high*omitted):
        raise ValueError("inconsistent clock rejection totals")
    rows = {}
    last = -1
    for line in lines:
        match = re.fullmatch(re.escape(prefix) + r" packet (\d{1,20}) starts (-?\d{1,20}) for (\d{1,20}) frames, "
                             r"cycle (\d{1,20}), steps (?:unavailable|start (-?\d{1,20}) cycle (-?\d{1,20})), "
                             r"reasons ([a-z_+]+), empty (.*)", line)
        if not match:
            raise ValueError("invalid rejected packet")
        packet, start, length, cycle = map(int, match.groups()[:4])
        if (not last < packet < sizes["packets"]-omitted or not low <= length <= high
                or max(abs(start), cycle) >= 2**64 or (packet == 0) != (match[5] is None)):
            raise ValueError("inconsistent rejected packet")
        reasons = packet_reasons(match[7], match[7] != "none")
        row = dict(packet=packet, start=start, frames=length, reasons=reasons,
                   empty=empty_declaration(match[8], reasons))
        if packet:
            step, advance = int(match[5]), int(match[6])
            if (max(abs(step), abs(start-step)) >= 2**64 or not 0 <= cycle-advance < 2**64):
                raise ValueError("impossible clock steps")
            if packet-1 in rows:
                prev, stamp = rows[packet-1]
                if (start-step, cycle-advance) != (prev["start"], stamp):
                    raise ValueError("inconsistent consecutive rejections")
            row.update(start_step=step, cycle_step=advance)
        rows[packet] = row, cycle
        last = packet
    if frames + sum(row["frames"] for row, _ in rows.values()) != sizes["rejected_frames"]:
        raise ValueError("rejected frame totals disagree")
    if rows and f"{name} size changes:" in text:
        from probe_packets import transitions
        transitions(text, name, rejections=rows)
    return rows, dict(omitted=omitted, omitted_frames=frames)


def check_windows(windows, positions, count, sizes):
    """Reject impossible totals without joining counts across different pairs."""
    if (positions is None or not isinstance(windows, dict)
            or set(windows) != {"open", "occupied", "unavailable", "intact"}
            or any(type(n) is not int or n < 0 for n in windows.values())):
        raise ValueError("invalid repeat windows")
    total = sum(positions.values())
    opened, intact = windows["open"], windows["intact"]
    minimum = max(97, sizes["min_frames"])
    maximum = sizes["max_frames"]
    # Each incomplete pair needs a non-open prior position or an
    # unavailable return position. These failures can overlap.
    broken = count-intact
    capacity = min(broken*maximum, total-intact*minimum)
    if (opened+windows["occupied"]+windows["unavailable"] != total
            or not count*minimum <= total <= count*maximum
            or not 0 <= broken <= total-opened+positions["unavailable"]
            or max(total-opened, positions["unavailable"]) > capacity):
        raise ValueError("repeat windows disagree with packet counts")


GAP_FIELDS = ("open", "occupied", "passed", "expired", "pending")
RETURN_FIELDS = ("equal", "different", "passed", "expired", "holes", "pending")


def parse_snapshots(lines, name):
    header = re.fullmatch(rf"{name} repeat snapshots: (\d{{1,2}}) retained, (\d{{1,20}}) omitted", lines[0])
    if not header or len(lines) != 1+int(header[1]) or int(header[1]) > 64:
        raise ValueError("incomplete repeat snapshots")
    pattern = (rf"{name} repeat snapshot: packet (\d{{1,20}}) for (\d{{1,20}}) frames, gap "
               + ", ".join(r"(\d{1,20}) "+k for k in GAP_FIELDS)
               + ", return " + ", ".join(r"(\d{1,20}) "+k for k in RETURN_FIELDS))
    rows = []
    for line in lines[1:]:
        if not (m := re.fullmatch(pattern, line)):
            raise ValueError("invalid repeat snapshot")
        p, n, *values = map(int, m.groups())
        gap = dict(zip(GAP_FIELDS, values[:5], strict=True))
        returned = dict(zip(RETURN_FIELDS, values[5:], strict=True))
        intact = gap["open"] == n and returned["equal"]+returned["different"] == n
        rows.append(dict(packet=p, frames=n, gap=gap, returned=returned, intact=intact))
    return dict(rows=rows, omitted=int(header[2]))


def check_snapshots(data, sizes, summary):
    """Recheck a bounded snapshot inventory even without a full recording trace."""
    count = summary["reported"]
    if (not isinstance(data, dict) or set(data) != {"rows", "omitted"} or "windows" not in summary
            or not isinstance(data["rows"], list) or len(data["rows"]) != min(count, 64)
            or type(data["omitted"]) is not int or data["omitted"] != count-len(data["rows"])):
        raise ValueError("incomplete repeat snapshots")
    remaining = dict(**summary["positions"], **{k: summary["windows"][k] for k in ("open", "occupied", "intact")})
    hidden = summary["windows"]["unavailable"]
    previous = -1
    for index, row in enumerate(data["rows"]):
        if not isinstance(row, dict) or set(row) != {"packet", "frames", "gap", "returned", "intact"}:
            raise ValueError("invalid repeat fields")
        p, n = row["packet"], row["frames"]
        # A new repeat needs two adjacent accepted deliveries after the last refusal.
        if (type(p) is not int or type(n) is not int or not previous+3 <= p < sizes["packets"]
                or not max(97, sizes["min_frames"]) <= n <= sizes["max_frames"]):
            raise ValueError("invalid repeat delivery")
        previous = p
        gap, returned = row["gap"], row["returned"]
        for part, fields in ((gap, GAP_FIELDS), (returned, RETURN_FIELDS)):
            if (not isinstance(part, dict) or set(part) != set(fields)
                    or any(type(v) is not int or v < 0 for v in part.values())):
                raise ValueError("invalid repeat coverage counts")
        if (sum(gap.values()) != n or sum(returned.values()) != n
                or returned["passed"] and gap["passed"] != n
                or returned["expired"] and gap["passed"]+gap["expired"] != n
                or gap["pending"] and returned["pending"] != n):
            raise ValueError("inconsistent repeat retention")
        unavailable = n-returned["equal"]-returned["different"]
        if index == 0 and "first" in summary:
            expected = dict(equal=returned["equal"], different=returned["different"], unavailable=unavailable)
            if summary["first"] != expected:
                raise ValueError("first comparison disagrees with repeat snapshot")
        intact = gap["open"] == n and not unavailable
        for k in ("open", "occupied"):
            remaining[k] -= gap[k]
        for k in ("equal", "different"):
            remaining[k] -= returned[k]
        remaining["unavailable"] -= unavailable
        remaining["intact"] -= int(intact)
        hidden -= n-gap["open"]-gap["occupied"]
        if row["intact"] is not intact:
            raise ValueError("wrong repeat status")
    if previous+3*data["omitted"] >= sizes["packets"] or min(hidden, *remaining.values()) < 0:
        raise ValueError("snapshot exceeds live totals")
    check_windows(dict(open=remaining["open"], occupied=remaining["occupied"],
                       unavailable=hidden, intact=remaining["intact"]),
                  {k: remaining[k] for k in ("equal", "different", "unavailable")}, data["omitted"], sizes)


def repeat_snapshots(lines, name, sizes, summary, candidates, last, omitted):
    """Check delivery identities using the independent recording trace."""
    data = parse_snapshots(lines, name)
    check_snapshots(data, sizes, summary)
    result = data["rows"]
    if any(candidates.get(row["packet"]) != row["frames"] for row in result):
        raise ValueError("repeat snapshot differs from rejected packet")
    previous = result[-1]["packet"]
    # The repeat prefix can extend past the independent rejection prefix.
    # It still has to follow a recorded gap and respect the remaining budget.
    tail = sum(row["packet"] > last for row in result)
    if tail > omitted or data["omitted"] > min(omitted-tail, sum(p > previous for p in candidates)):
        raise ValueError("unaccounted repeat snapshot suffix")
    if sizes["min_frames"] == sizes["max_frames"]:
        known = [p for p in candidates if p <= last]
        if [row["packet"] for row in result if row["packet"] <= last] != known:
            raise ValueError("missing known repeated delivery")
    return data


def repeat_count(text, name, sizes, gaps, returns, rows, omitted, *, current=False):
    """Bound the live count using delivery indices, independent of driver ticks."""
    result = repeat_summary(text, name, sizes)
    lines = [s for s in text.splitlines() if s.startswith(f"{name} repeat snapshot")]
    if result is None:
        if lines:
            raise ValueError("snapshot without repeat count")
        if not current:
            return None
        # Current recordings suppress only zero. Check that claim against
        # the delivery sequence even when every repeat line is absent.
        result = {"reported": 0}
    count = result["reported"]
    fixed = sizes["min_frames"] == sizes["max_frames"]
    last = max(rows, default=-1)
    candidates = {}
    located = possible = unknown = 0
    for gap, packet in zip(gaps, returns, strict=True):
        length = gap["prior_frames"]
        if (length <= 96 or length != gap["frames"] or packet-1 in rows or packet in rows
                or packet+1 >= sizes["packets"]):
            continue
        if packet+1 not in rows:
            # Rejections are retained in order. Only a later index could be omitted.
            if packet+1 > last and omitted:
                candidates[packet+1] = length
                unknown += 1
            continue
        row, _ = rows[packet+1]
        if row["start_step"] or row["reasons"] or row["frames"] != length:
            continue
        if row["start"] != gap["start"]+length:
            raise ValueError("rejected repeat disagrees with return position")
        candidates[packet+1] = length
        possible += 1
        # A variable-sized stream does not tell us the accepted return's size.
        located += fixed
    upper = possible + min(omitted, unknown)
    if not located <= count <= upper:
        raise ValueError("rejected repeat count disagrees with packet order")
    if lines:
        result["snapshots"] = repeat_snapshots(lines, name, sizes, result, candidates, last, omitted)
    return dict(result, located=located, upper=upper)


def check_first_timing(timing):
    """Offsets are expressed in 48 kHz frames. A stream reset can hide only its tick delta."""
    fields = {"dequeue_ns", "delivery_ns", "graph_step", "stream_step"}
    if not isinstance(timing, dict) or set(timing) != fields:
        raise ValueError("invalid first repeat timing fields")
    for key in fields:
        n = timing[key]
        if n is None and key in ("graph_step", "stream_step"):
            continue
        if type(n) is not int or not -(2**64) < n < 2**64 or (key != "graph_step" and n < 0):
            raise ValueError("invalid first repeat timing value")
    if timing["graph_step"] is None and timing["stream_step"] is not None:
        raise ValueError("stream step without graph clock")


def check_first_repeat(summary, minimum, maximum, low, high):
    """Intersect the first packet and remaining repeats with the whole-input budget."""
    if "first_timing" in summary:
        if "first" not in summary:
            raise ValueError("repeat timing without comparison")
        check_first_timing(summary["first_timing"])
    if "first_dispatch" in summary:
        dispatch = summary["first_dispatch"]
        if ("first_timing" not in summary or summary["first_timing"]["graph_step"] is None
                or not isinstance(dispatch, dict) or set(dispatch) != {"same_dispatch", "queue_change"}
                or type(dispatch["same_dispatch"]) is not bool or type(dispatch["queue_change"]) is not int
                or abs(dispatch["queue_change"]) > 2*(2**64-1)):
            raise ValueError("invalid first repeat dispatch")
    if "first" not in summary:
        return
    first = summary["first"]
    if (not isinstance(first, dict) or set(first) != {"equal", "different", "unavailable"}
            or any(type(v) is not int or v < 0 for v in first.values())):
        raise ValueError("invalid first repeat comparison")
    width = sum(first.values())
    minimum = max(97, minimum)
    remaining = summary["reported"]-1
    if "positions" in summary:
        totals = summary["positions"]
        if any(first[k] > totals[k] for k in first):
            raise ValueError("first repeat exceeds position counts")
        total = sum(totals.values())
        low, high = max(low, total), min(high, total)
    if (not minimum <= width <= maximum
            or max(low, width+remaining*minimum) > min(high, width+remaining*maximum)):
        raise ValueError("impossible first repeat length")


def repeat_summary(text, name, sizes):
    """Counters only. Device summaries lack the ordered deliveries needed to locate pairs."""
    prefix = f"{name} rejected repeated starts immediately after one-packet gaps"
    lines = [line for line in text.splitlines() if line.startswith(prefix)]
    first = [line for line in text.splitlines() if line.startswith(f"{name} first rejected repeat")]
    positions = [line for line in text.splitlines() if line.startswith(f"{name} rejected repeat positions")]
    windows = [line for line in text.splitlines() if line.startswith(f"{name} rejected repeat windows")]
    timing = [s for s in text.splitlines() if s.startswith(f"{name} return to first rejected repeat")]
    dispatch = [s for s in text.splitlines() if s.startswith(f"{name} first repeat dispatch")]
    if dispatch and not timing:
        raise ValueError("first repeat dispatch without timing")
    if timing and not first:
        raise ValueError("repeat timing without comparison")
    if windows and not positions:
        raise ValueError("repeat windows without positions")
    if not lines and (positions or first):
        raise ValueError("repeat positions without packet count")
    if not lines:
        return None  # Zero is suppressed. Older binaries have no counter.
    if len(lines) != 1 or not (m := re.fullmatch(re.escape(prefix) + r": ([1-9]\d{0,19})", lines[0])):
        raise ValueError("invalid rejected repeat count")
    count = int(m[1])
    result = dict(reported=count)
    if timing:
        pattern = (rf"{name} return to first rejected repeat: dequeue (\d{{1,20}}) ns, "
                   r"mixer delivery (\d{1,20}) ns, graph clock (?:(-?\d{1,20}) frames|unavailable), "
                   r"stream ticks (?:(\d{1,20}) frames|unavailable)")
        if len(timing) != 1 or not (match := re.fullmatch(pattern, timing[0])):
            raise ValueError("invalid first repeat timing")
        fields = ("dequeue_ns", "delivery_ns", "graph_step", "stream_step")
        result["first_timing"] = dict(zip(fields, (None if v is None else int(v) for v in match.groups()), strict=True))
    if dispatch:
        pattern = rf"{name} first repeat dispatch: same dispatch (true|false), queue change (-?\d{{1,20}}) frames"
        if len(dispatch) != 1 or not (match := re.fullmatch(pattern, dispatch[0])):
            raise ValueError("invalid first repeat dispatch")
        result["first_dispatch"] = dict(same_dispatch=match[1] == "true", queue_change=int(match[2]))
    if positions:
        pattern = (rf"{name} rejected repeat positions: (\d{{1,20}}) equal, "
                   r"(\d{1,20}) different, (\d{1,20}) unavailable")
        if len(positions) != 1 or not (m := re.fullmatch(pattern, positions[0])):
            raise ValueError("invalid repeat positions")
        equal, different, unavailable = map(int, m.groups())
        frames = equal + different + unavailable
        if not count*sizes["min_frames"] <= frames <= min(count*sizes["max_frames"], sizes["rejected_frames"]):
            raise ValueError("repeat positions disagree with packet sizes")
        result["positions"] = dict(equal=equal, different=different, unavailable=unavailable)
    if first:
        pattern = (rf"{name} first rejected repeat vs buffered audio: (\d{{1,20}}) identical, "
                   r"(\d{1,20}) different, (\d{1,20}) unavailable stereo frames")
        if len(first) != 1 or not (m := re.fullmatch(pattern, first[0])):
            raise ValueError("invalid first rejected repeat")
        result["first"] = dict(zip(("equal", "different", "unavailable"), map(int, m.groups()), strict=True))
        check_first_repeat(result, sizes["min_frames"], sizes["max_frames"], 0, sizes["rejected_frames"])
    if windows:
        pattern = (rf"{name} rejected repeat windows: (\d{{1,20}}) open, (\d{{1,20}}) occupied, "
                   r"(\d{1,20}) unavailable, (\d{1,20}) intact pairs")
        if len(windows) != 1 or not (m := re.fullmatch(pattern, windows[0])):
            raise ValueError("invalid repeat window summary")
        opened, occupied, unavailable, intact = map(int, m.groups())
        result["windows"] = dict(open=opened, occupied=occupied, unavailable=unavailable, intact=intact)
        check_windows(result["windows"], result["positions"], count, sizes)
    return result


def gap_admission(text, name, sizes, count, rows, omitted):
    """Check prior, returning and following pushes against the independent rejection prefix."""
    from probe_relink import gap_late_pairs, late_bins

    underrun, = re.findall(rf"^{name} missing frames: expired \d+, holes \d+, underrun (\d+)$", text, re.M)
    late = late_bins(text, name, int(underrun))
    pairs = gap_late_pairs(text, name, dict(jumps=count, late=late))
    last = max(rows, default=-1)
    tail = {}
    result = []
    for pair in pairs:
        packet = pair["packet"]
        item = dict(packet=packet)
        for field, offset in (("prior", -1), ("next", 0), ("following", 1)):
            number = packet + offset
            if (field in pair) != (number < sizes["packets"]):
                raise ValueError("gap neighbors disagree with input length")
            if field not in pair:
                continue
            bins = pair[field]
            refused = bins is None
            if omitted and number > last:
                # A delivery can have multiple roles across consecutive gaps.
                tail[number] = refused
                evidence = "unknown"
            else:
                if refused != (number in rows):
                    raise ValueError("gap decision disagrees with clock rejections")
                evidence = "matched" if refused else "absent"
            item["returning" if field == "next" else field] = dict(
                accepted=not refused, late_frames=None if refused else sum(bins), rejection=evidence)
        result.append(item)
    known = sum(tail.values())
    if not 0 <= omitted-known <= sizes["packets"]-1-last-len(tail):
        raise ValueError("gap decisions disagree with omitted rejections")
    return result


def annotate(text, name, sizes, track, stamps, lower, upper):
    rows, result = rejected(text, name, sizes)
    pairs, _ = gap_history(text, name)
    packets = re.findall(rf"^{name} gap native: (\d+) packet (\d+) driver ", text, re.M)
    links = {}
    last = 0
    for i, (gap, pair, (index, packet)) in enumerate(zip(track["gaps"], pairs, packets, strict=True)):
        packet = int(packet)
        if int(index) != i or not last < packet < sizes["packets"]:
            raise ValueError("inconsistent gap packet order")
        last = packet
        for number, role in ((packet-1, "prior"), (packet, "returning"), (packet+1, "following")):
            if number not in rows:
                continue
            row, cycle = rows[number]
            if role == "prior" and (cycle != int(pair[0]) or row["frames"] != gap["prior_frames"]
                                    or row["start"] + row["frames"] != gap["start"]):
                raise ValueError("rejected prior packet disagrees with gap")
            if role == "returning" and (cycle != int(pair[1]) or row["start"] != gap["start"]+gap["frames"]
                                        or row["start_step"] != gap["prior_frames"]+gap["frames"]
                                        or row["cycle_step"] != int(pair[1])-int(pair[0])):
                raise ValueError("rejected returning packet disagrees with gap")
            # The following delivery can repeat the PCM start even while
            # the graph advances. Reconstruct both coordinates separately.
            if role == "following" and (cycle-row["cycle_step"] != int(pair[1])
                                        or row["start"]-row["start_step"] != gap["start"]+gap["frames"]):
                raise ValueError("rejected successor disagrees with return")
            links.setdefault(number, []).append(dict(gap=i, role=role))
    repeats = repeat_count(text, name, sizes, track["gaps"], (int(p) for _, p in packets),
                           rows, result["omitted"])
    if repeats is not None:
        result["repeated_returns"] = repeats
    if f"{name} gap late:" in text or f"{name} gap following:" in text:
        result["gap_packets"] = gap_admission(text, name, sizes, len(packets), rows, result["omitted"])
    result["rows"] = []
    for packet, (row, cycle) in rows.items():
        # A repeated raw position may already be covered by accepted PCM.
        # Intersections are per rejection, never additive across rejected packets.
        def overlap(start, frames):
            return sum(max(0, min(start+frames, loss["start"]+loss["frames"])-max(start, loss["start"]))
                       for loss in track["losses"])

        row["mix_overlap"] = overlap(row["start"], row["frames"])
        empty = row["empty"]
        if empty["status"] == "positioned":
            empty["mix_overlap"] = overlap(row["start"]+empty["offset"], empty["frames"])
        row["neighbors"] = links.get(packet, [])
        # Count all matching observations without picking an xrun counter.
        row["observations"] = stamps[cycle] if stamps is not None and lower < cycle < upper else None
        result["rows"].append(row)
    return result


def packet_rejections(text, sizes, tracks):
    """Keep recorder evidence without treating an absent profiler as zero observations."""
    return {name: annotate(text, name, sizes[name], tracks[name], None, None, None)
            for name in ("system", "microphone")}


def correlate(text, sizes, tracks, records, lower, upper):
    # Call only after validating either the uninterrupted profile or the
    # repeated-clock fallback. Exclude both rounded observation boundaries.
    stamps = Counter(ticks(r["nsec"]) for r in records if r.get("type") == "clock"
                     and lower <= r["nsec"] <= upper)
    return {name: annotate(text, name, sizes[name], tracks[name], stamps, ticks(lower), ticks(upper))
            for name in ("system", "microphone")}
