"""Raw device packet counts and rejection-time comparisons, before mixer reads."""
import re


REJECTION_FIELDS = ("consumed", "expired", "holes", "beyond", "equal", "left_differs", "right_differs", "both_differ")


def rejected_positions(output, name, rejected_frames):
    """Partition attempted positions at rejection time, independently of mix losses."""
    rows = re.findall(rf"^{name} rejected positions: (.*)$", output, re.M)
    match = re.fullmatch(r"(\d+) consumed, (\d+) expired, (\d+) holes, (\d+) beyond, (\d+) equal, "
                         r"(\d+) left differs, (\d+) right differs, (\d+) both differ",
                         rows[0]) if len(rows) == 1 else None
    if not match or sum(map(int, match.groups())) != rejected_frames:
        raise ValueError(f"invalid {name} rejected positions")
    return dict(zip(REJECTION_FIELDS, map(int, match.groups()), strict=True))


def packet_sizes(output, name, packets, rejected, accepted):
    """Check raw sizes against both sides of the input clock filter."""
    rows = re.findall(rf"^{name} packet sizes: (.*)$", output, re.M)
    match = re.fullmatch(r"(\d+) raw frames, (\d+) rejected frames, min (\d+), max (\d+), (\d+) changes",
                         rows[0]) if len(rows) == 1 else None
    if not match:
        raise ValueError(f"missing or invalid {name} packet sizes")
    return checked_sizes(name, packets, rejected, accepted, *map(int, match.groups()))


def checked_sizes(name, packets, rejected, accepted, raw, dropped, low, high, changes):
    valid = packets - rejected
    # Both extrema must occur. A change between consecutive packets is
    # possible only for a nonconstant size, even when a stamp was rejected.
    if (not 0 <= rejected < packets < 2**64 or not 1 <= low <= high <= 9600 or not 0 <= changes < packets
            or bool(changes) != (low != high)
            or not (packets - 1) * low + high <= raw <= (packets - 1) * high + low
            or raw != accepted + dropped or not rejected * low <= dropped <= rejected * high
            or not valid * low <= accepted <= valid * high):
        raise ValueError(f"inconsistent {name} packet sizes")
    return dict(raw_frames=raw, rejected_frames=dropped, minimum=low, maximum=high, changes=changes)


def rejected_samples(track):
    """Input-wide comparisons, including positions outside the published prefix."""
    counts = track["rejected_positions"]
    frames = track.get("rejected_frames")
    if (not isinstance(counts, dict) or set(counts) != set(REJECTION_FIELDS)
            or any(type(n) is not int or n < 0 for n in counts.values())
            or type(frames) is not int or sum(counts.values()) != frames):
        raise ValueError("invalid rejected position counts")
    different = counts["left_differs"] + counts["right_differs"] + counts["both_differ"]
    comparable = counts["equal"] + different
    return dict(comparable=comparable, different=different, unavailable=frames-comparable)


def parse_channels(lines, name):
    """Each line belongs to one retained repeat, never to the omitted suffix."""
    if len(lines) > 64:
        raise ValueError("too many repeat channel comparisons")
    pattern = (rf"{name} repeat channels: packet (\d{{1,20}}), (\d{{1,20}}) left only, "
               r"(\d{1,20}) right only, (\d{1,20}) both differ")
    result = []
    for line in lines:
        match = re.fullmatch(pattern, line)
        if not match:
            raise ValueError("invalid repeat channel comparison")
        packet, left, right, both = map(int, match.groups())
        result.append(dict(packet=packet, left_only=left, right_only=right, both=both))
    return result


def checked_channels(rows, snapshots, positions):
    """Check both the per-packet splits and the budget for the entire input."""
    if not isinstance(rows, list) or len(rows) != len(snapshots):
        raise ValueError("incomplete repeat channel comparisons")
    remaining = positions.copy()
    channels = {}
    for event, row in zip(snapshots, rows, strict=True):
        if (not isinstance(row, dict) or set(row) != {"packet", "left_only", "right_only", "both"}
                or any(type(n) is not int or n < 0 for n in row.values())):
            raise ValueError("invalid saved repeat channel comparison")
        packet, left, right, both = row["packet"], row["left_only"], row["right_only"], row["both"]
        returned = event["returned"]
        if packet != event["packet"] or left+right+both != returned["different"]:
            raise ValueError("repeat channels disagree with snapshot")
        values = dict(equal=returned["equal"], left_differs=left, right_differs=right, both_differ=both,
                      consumed=returned["passed"], expired=returned["expired"], holes=returned["holes"],
                      beyond=returned["pending"])
        for key, value in values.items():
            remaining[key] -= value
            if remaining[key] < 0:
                raise ValueError("repeat channels exceed route comparisons")
        unavailable = event["frames"]-returned["equal"]-returned["different"]
        channels[packet] = dict(equal=returned["equal"], left_only=left, right_only=right,
                                both=both, unavailable=unavailable)
    return channels


def checked_repeats(track):
    """A repeat consumes two accepted deliveries and one refusal, all of equal length."""
    from clock_rejections import check_first_repeat, check_windows

    repeat = track["repeated_returns"]
    allowed = {"reported", "positions", "windows", "snapshots", "channels", "first", "first_timing", "first_dispatch"}
    if not isinstance(repeat, dict) or not set(repeat) <= allowed:
        raise ValueError("invalid repeat fields")
    if "channels" in repeat and ("snapshots" not in repeat or "rejected_positions" not in track):
        raise ValueError("repeat channels require snapshots and input comparisons")
    sizes, counts = track["packet_sizes"], track["packet_counts"]
    n = repeat.get("reported")
    gaps = track.get("timestamp_gaps")
    rejected = counts["rejected"]
    accepted = counts["raw"]-rejected
    if (type(n) is not int or type(gaps) is not int or not 0 < n <= min(rejected, accepted//2, gaps)
            or gaps+n >= counts["raw"]):
        raise ValueError("impossible repeat population")
    # The remaining accepted and rejected packets must independently fit
    # within the observed length bounds. Do not assign a guessed length.
    a, b = sizes["minimum"], sizes["maximum"]
    dropped = sizes["rejected_frames"]
    kept = sizes["raw_frames"]-dropped
    low = max(n*max(97, a), dropped-(rejected-n)*b, (kept-(accepted-2*n)*b+1)//2)
    high = min(n*b, dropped-(rejected-n)*a, (kept-(accepted-2*n)*a)//2)
    if low > high:
        raise ValueError("repeat lengths disagree with accepted and rejected packets")
    def check_budget(comparison):
        if "rejected_positions" in track:
            totals = rejected_samples(dict(rejected_positions=track["rejected_positions"], rejected_frames=dropped))
            if (comparison["equal"] > track["rejected_positions"]["equal"]
                    or any(comparison[k] > totals[k] for k in ("different", "unavailable"))):
                raise ValueError("repeat comparison exceeds all rejection comparisons")

    if "positions" not in repeat:
        check_first_repeat(repeat, a, b, low, high)
        if "first" in repeat:
            check_budget(repeat["first"])
        if "windows" in repeat or "snapshots" in repeat:
            raise ValueError("repeat windows without position counts")
        return
    positions = repeat["positions"]
    if (not isinstance(positions, dict) or set(positions) != {"equal", "different", "unavailable"}
            or any(type(v) is not int or v < 0 for v in positions.values())
            or not low <= sum(positions.values()) <= high):
        raise ValueError("impossible repeat position counts")
    check_first_repeat(repeat, a, b, low, high)
    check_budget(positions)
    limits = dict(min_frames=a, max_frames=b, packets=counts["raw"])
    if "windows" in repeat:
        check_windows(repeat["windows"], positions, n, limits)
    if "snapshots" in repeat:
        from clock_rejections import check_snapshots
        check_snapshots(repeat["snapshots"], limits, repeat)
        if "channels" in repeat:
            checked_channels(repeat["channels"], repeat["snapshots"]["rows"], track["rejected_positions"])
        elif "rejected_positions" in track:
            for key, total in (("passed", "consumed"), ("expired", "expired"),
                               ("holes", "holes"), ("pending", "beyond")):
                seen = sum(r["returned"][key] for r in repeat["snapshots"]["rows"])
                if seen > track["rejected_positions"][total]:
                    raise ValueError("repeat retention exceeds rejection totals")


def transitions(text, name, *, rejections=None):
    """Keep relative packet indices, waits and admission decisions, never graph timestamps."""
    lines = re.findall(rf"^{name} (size (?:changes?|clock):.*)$", text, re.M)
    header = re.fullmatch(r"size changes: (\d+) retained, (\d+) omitted", lines[0]) if lines else None
    if not header or int(header[1]) > 64 or len(lines) != 1 + 2*int(header[1]):
        raise ValueError(f"invalid {name} size trace")
    events = []
    for change, clock in zip(lines[1::2], lines[2::2], strict=True):
        edge = re.fullmatch(r"size change: packet (\d+) starts (-?\d+), (\d+) to (\d+) frames, "
                            r"offset (-?\d+), cycle (\d+), wait (?:unknown|(\d+) ns)", change)
        decision = re.fullmatch(r"size clock: packet (\d+) (?:unavailable|(continuous|reset|rejected), "
                                r"marked (true|false), corrected offset (?:unknown|(-?\d+)))", clock)
        if not edge or not decision or edge[1] != decision[1]:
            raise ValueError(f"unpaired {name} size change")
        packet, start, before, after, offset, cycle = map(int, edge.groups()[:6])
        if rejections is not None and packet in rejections:
            # Both recorder traces refer to the same raw delivery, even if
            # the profiler clock cannot be used for xrun attribution.
            row, stamp = rejections[packet]
            if (decision[2] != "rejected" or stamp != cycle or row["start"] != start
                    or row["frames"] != after or row.get("start_step") != before+offset):
                raise ValueError("rejected delivery disagrees with packet length trace")
        events.append(dict(packet=packet, before=before, after=after,
                           offset=offset, wait_ns=None if edge[7] is None else int(edge[7]),
                           clock=decision[2], marked=None if decision[3] is None else decision[3] == "true",
                           corrected=None if decision[4] is None else int(decision[4])))
    return dict(events=events, omitted=int(header[2]))


def checked_transitions(track):
    """Verify zero-based changes against the entire input, including rejected packets."""
    sizes, counts = track["packet_sizes"], track["packet_counts"]
    trace = track["packet_transitions"]
    if not isinstance(trace, dict) or set(trace) != {"events", "omitted"}:
        raise ValueError("invalid packet transition fields")
    events, omitted = trace["events"], trace["omitted"]
    expected = min(64, sizes["changes"])
    if (not isinstance(events, list) or len(events) != expected or type(omitted) is not int
            or omitted != sizes["changes"]-expected):
        raise ValueError("inconsistent packet transition count")
    low, high = sizes["minimum"], sizes["maximum"]
    previous = total = rejected = dropped = accepted = kept = resets = 0
    length = None
    seen = set()
    for event in events:
        if (not isinstance(event, dict) or set(event) != {
                "packet", "before", "after", "offset", "wait_ns", "clock", "marked", "corrected"}):
            raise ValueError("invalid packet transition")
        index, before, after, offset = (event[k] for k in ("packet", "before", "after", "offset"))
        if (any(type(n) is not int for n in (index, before, after, offset))
                or not previous < index < counts["raw"] or not low <= before <= high
                or not low <= after <= high or before == after or length not in (None, before)
                or not -(2**64-1)-before <= offset < 2**64):
            raise ValueError("invalid packet length sequence")
        wait, state = event["wait_ns"], event["clock"]
        marked, corrected = event["marked"], event["corrected"]
        if (wait is not None and (type(wait) is not int or not 0 <= wait < 2**64)
                or corrected is not None and (type(corrected) is not int or abs(corrected) >= 2**64)
                or state not in (None, "continuous", "reset", "rejected")
                or (state is None and (marked is not None or corrected is not None))
                or (state is not None and type(marked) is not bool)
                or state == "continuous" and (marked or corrected is None or abs(corrected) > 96)):
            raise ValueError("invalid packet transition timing")
        if state == "rejected":
            rejected += 1
            dropped += after
        elif state is not None:
            accepted += 1
            kept += after
            resets += int(state == "reset" and corrected is not None)
        total += (index-previous)*before
        previous, length = index, after
        seen.update((before, after))
    if not events:
        return trace
    remaining = counts["raw"]-previous-1
    frames = sizes["raw_frames"]-total-length
    if (remaining < omitted or not remaining*low <= frames <= remaining*high
            or not omitted and (frames != remaining*length or min(seen) != low or max(seen) != high)):
        raise ValueError("raw frames disagree with packet transitions")
    for n, raw in ((counts["rejected"]-rejected, sizes["rejected_frames"]-dropped),
                   (counts["raw"]-counts["rejected"]-accepted, sizes["raw_frames"]-sizes["rejected_frames"]-kept)):
        if n < 0 or not n*low <= raw <= n*high:
            raise ValueError("packet decisions disagree with frame totals")
    if resets > track["resyncs"]:
        raise ValueError("too many packet transition resets")
    return trace


def attach_packets(row, text, name, packets, rejected, host):
    """Keep packet and frame counts together, without exporting raw timing or samples."""
    traced = any(k in text for k in (" size change:", " size changes:", " size clock:"))
    queues = " gap queue:" in text or " gap queues:" in text
    if " returning packets:" in text and not queues:
        raise ValueError("returning packets require gap snapshots")
    snapshots = [line for line in text.splitlines() if line.startswith(f"{name} repeat snapshot")]
    channels = [line for line in text.splitlines() if line.startswith(f"{name} repeat channels:")]
    if channels and not snapshots:
        raise ValueError("repeat channels without snapshots")
    if " packet sizes:" not in text:
        if traced or queues or snapshots or " rejected positions:" in text or " rejected repeat" in text:
            raise ValueError("packet details require packet sizes")
        return
    if host or "coverage" not in row:
        raise ValueError("packet sizes require device clock coverage")
    sizes = packet_sizes(text, name, packets, rejected, row["coverage"]["accepted"])
    row["packet_sizes"] = sizes
    row["packet_counts"] = dict(raw=packets, rejected=rejected)
    if traced:
        row["packet_transitions"] = transitions(text, name)
        checked_transitions(row)
    if queues:
        from probe_adjustments import checked, parse
        row["gap_adjustments"] = parse(text, name, row)
        checked(row)
        if " returning packets:" in text:
            from probe_handoffs import capture
            row["gap_handoffs"] = capture(text, name, row)
    if " rejected positions:" in text:
        row["rejected_positions"] = rejected_positions(text, name, sizes["rejected_frames"])
    if " rejected repeat" in text or snapshots:
        from clock_rejections import parse_snapshots, repeat_summary
        limits = dict(min_frames=sizes["minimum"], max_frames=sizes["maximum"],
                      rejected_frames=sizes["rejected_frames"])
        repeat = repeat_summary(text, name, limits)
        if snapshots:
            if repeat is None:
                raise ValueError("repeat snapshot without summary")
            repeat["snapshots"] = parse_snapshots(snapshots, name)
            if channels:
                repeat["channels"] = parse_channels(channels, name)
        if repeat is not None:
            row["repeated_returns"] = repeat
            checked_repeats(row)
