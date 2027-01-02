"""Validate the mix clock independently of native capture or audio codecs."""

import re

# Mirrors the bounded audio index in studio-core recording progress.
MAX_AUDIO_SEGMENTS = 32768


def incomplete_gap(output, total, missing, shared=None, *, longest=()):
    """Validate the earliest longest run with at least one input missing."""
    prefix = "Longest gap on one or both inputs"
    rows = [line for line in output.splitlines() if line.startswith(prefix)]
    if not rows:
        return None  # Older reports did not measure this interval.
    left, right, both = (missing[key] for key in ("system", "microphone", "both"))
    affected = left + right - both
    if not 0 <= both <= min(left, right) or affected > total:
        raise ValueError("impossible input loss totals")
    if not affected and rows == [prefix + ": none"]:
        return None
    pattern = prefix + r": ([0-9]+) stereo frames from ([0-9]+) at 48000 Hz"
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("invalid incomplete mix report")
    frames, start = map(int, match.groups())
    end = start + frames
    # Every affected interval needs at least one complete frame of separation.
    if (not max((1, *longest)) <= frames <= affected or end > total
            or affected > (total - affected + 1) * frames):
        raise ValueError("invalid incomplete mix interval")
    if shared:
        begin, length = shared["start"], shared["frames"]
        # Any shared run touching this interval must be entirely inside it.
        if begin <= end and begin + length >= start:
            if begin < start or begin + length > end:
                raise ValueError("shared gap crosses incomplete mix boundary")
        elif length > frames or (length == frames and begin < start) or length + frames > affected:
            raise ValueError("shared gap contradicts longest incomplete mix interval")
    return dict(start=start, frames=frames)


def shared_gap(output, both, total):
    """Return the mix-relative interval, allowing reports predating this row."""
    rows = [row for row in output.splitlines() if row.startswith("Longest shared gap:")]
    details = [row for row in output.splitlines() if row.startswith("Shared gap ")]
    if details and (not rows or not both):
        raise ValueError("orphaned shared gap breakdown")
    if not rows:
        return None
    if not both and rows == ["Longest shared gap: none"]:
        return None
    pattern = r"Longest shared gap: ([0-9]+) stereo frames from ([0-9]+) at 48000 Hz"
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("invalid longest shared gap report")
    frames, start = map(int, match.groups())
    if not 1 <= frames <= both or start + frames > total:
        raise ValueError("invalid longest shared gap range")
    gap = dict(start=start, frames=frames)
    if details:
        pattern = r"Shared gap (system|microphone): expired ([0-9]+), holes ([0-9]+), underrun ([0-9]+)"
        counts = {}
        for line in details:
            row = re.fullmatch(pattern, line)
            if not row or row[1] in counts:
                raise ValueError("malformed or duplicate shared gap breakdown")
            expired, holes, underrun = map(int, row.groups()[1:])
            if expired + holes + underrun != frames:
                raise ValueError("shared gap breakdown does not match interval")
            counts[row[1]] = dict(expired=expired, holes=holes, underrun=underrun)
        if len(counts) != 2:
            raise ValueError("missing shared gap breakdown")
        gap["breakdown"] = counts
    if " widest graph gap:" in output:
        gap["widest_inputs"] = {name: widest_overlap(output, name, start, frames)
                                for name in ("system", "microphone")}
    return gap


def _fits_around_peak(end, total, peak, count, missing):
    """Can the omitted gaps fit on either side of their first longest gap?"""
    length = peak["frames"]
    # Reserve one good frame after the prefix. Each remaining gap needs
    # another separator towards the peak and at least one missing frame.
    left = peak["start"] - end - 1
    right = total - peak["start"] - length
    others = count - 1
    needed = missing - length
    low = max(0, others - right // 2)
    high = min(others, left // 2)
    if low > high or needed < others:
        return False

    def capacity(before):
        after = others - before
        # Ties are allowed only after the first longest gap.
        return (min(left - before, before * (length - 1))
                + min(right - after, after * length))

    # Capacity is piecewise linear. Check each end and the integers
    # flanking each slope change, independent of the reported count.
    a = left // length
    b = others - right // (length + 1)
    return any(capacity(n) >= needed for n in (low, high, a, a + 1, b - 1, b) if low <= n <= high)


def shared_trace(output, both, total, longest):
    """Check a bounded prefix against totals and the earliest longest run."""
    lines = [line for line in output.splitlines() if line.startswith("Shared mix ")]
    if not lines:
        return None
    header = re.fullmatch(r"Shared mix trace: ([0-9]{1,2}) intervals, ([0-9]{1,20}) omitted", lines[0])
    if not header:
        raise ValueError("missing shared mix trace header")
    count, omitted = map(int, header.groups())
    if count != len(lines) - 1 or count > 64 or (omitted and count != 64):
        raise ValueError("invalid shared mix trace count")
    gaps = []
    end = -1
    for index, line in enumerate(lines[1:]):
        match = re.fullmatch(rf"Shared mix gap: {index} starts ([0-9]{{1,20}}) for ([0-9]{{1,20}}) frames", line)
        if not match:
            raise ValueError("invalid shared mix trace row")
        start, frames = map(int, match.groups())
        if not frames or start <= end or start + frames > total:
            raise ValueError("shared mix ranges overlap, touch or exceed recording")
        gaps.append(dict(start=start, frames=frames))
        end = start + frames
    remaining = both - sum(gap["frames"] for gap in gaps)
    peak = max(gaps, key=lambda gap: gap["frames"], default=None)
    if bool(both) != bool(peak) or bool(peak) != bool(longest):
        raise ValueError("missing shared mix trace or peak")
    if not omitted and remaining != 0:
        raise ValueError("shared mix trace disagrees with missing frames")
    if omitted and not omitted <= remaining <= min(total - end - omitted, omitted * longest["frames"]):
        raise ValueError("impossible omitted shared mix ranges")
    if peak and (peak["start"], peak["frames"]) != (longest["start"], longest["frames"]):
        # A later run can replace the retained peak only if strictly longer.
        if (not omitted or longest["frames"] <= peak["frames"]
                or not _fits_around_peak(end, total, longest, omitted, remaining)):
            raise ValueError("shared mix trace contradicts first longest run")
    return dict(intervals=gaps, omitted=omitted, omitted_frames=remaining)


def shared_loss_totals(output, both, gap, *, missing=None):
    """Return counts by system then microphone state, preserving older logs."""
    rows = [line for line in output.splitlines() if line.startswith("Shared loss totals")]
    if not rows:
        return None
    if not both or not gap or "breakdown" not in gap:
        raise ValueError("shared loss totals require a classified longest gap")
    kinds = ("expired", "holes", "underrun")
    pattern = (r"Shared loss totals \(system (expired|holes|underrun)\): "
               r"microphone expired (\d+), holes (\d+), underrun (\d+)")
    pairs = {}
    for line in rows:
        match = re.fullmatch(pattern, line)
        if not match or match[1] in pairs:
            raise ValueError("invalid or repeated shared loss row")
        pairs[match[1]] = dict(zip(kinds, map(int, match.groups()[1:])))
    if len(pairs) != 3 or sum(sum(row.values()) for row in pairs.values()) != both:
        raise ValueError("incomplete or inconsistent shared loss totals")

    # The longest run has per-source counts only. Its positions must fit
    # inside the joint counts. For each subset of system rows, each column
    # can supply at most its count in that run or the available pairs.
    longest = gap["breakdown"]
    for mask in range(1, 8):
        subset = [kind for i, kind in enumerate(kinds) if mask & (1 << i)]
        required = sum(longest["system"][kind] for kind in subset)
        available = sum(min(longest["microphone"][col], sum(pairs[row][col] for row in subset))
                        for col in kinds)
        if required > available:
            raise ValueError("longest gap cannot fit shared loss totals")

    # Windows recording summaries give only endpoint totals. Other
    # recordings and probes can additionally bound each state separately.
    lines = output.splitlines()
    for name in ("system", "microphone"):
        device = f"{name} missing frames:"
        host = "playback mix:" if name == "system" else "microphone mix:"
        rows = [line for line in lines if line.startswith((device, host))]
        if not rows:
            continue
        fields = r"expired (\d+), holes (\d+), underrun (\d+)"
        is_host = rows[0].startswith(host)
        pattern = (rf"{host} (\d+) missing frames \({fields}\), .*" if is_host
                   else rf"{device} {fields}")
        if len(rows) != 1 or not (detail := re.fullmatch(pattern, rows[0])):
            raise ValueError(f"invalid {name} category counts")
        limits = tuple(map(int, detail.groups()[-3:]))
        counts = ([sum(pairs[row].values()) for row in kinds] if name == "system" else
                  [sum(row[col] for row in pairs.values()) for col in kinds])
        if any(n > limit for n, limit in zip(counts, limits)):
            raise ValueError(f"shared loss exceeds {name} category counts")
        if ((is_host and sum(limits) != int(detail[1]))
                or (missing is not None and sum(limits) != missing[name])):
            raise ValueError(f"inconsistent {name} category counts")
    return pairs


def widest_overlap(output, name, start, frames):
    """Compare only mix-relative positions, never the unrelated clock origins."""
    def row(label, pattern):
        prefix = f"{name} {label}: "
        rows = [line[len(prefix):] for line in output.splitlines() if line.startswith(prefix)]
        if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
            raise ValueError(f"invalid {name} {label} for shared gap")
        return match.groups()

    offset, = row("gap offsets", r"widest input (none|-?\d+), longest missing (?:none|\d+) frames from mix start")
    jumps, width = map(int, row("input", r"\d+ packets, forward gaps (\d+), widest (\d+) frames, .*"))
    length, driver, cycle, timestamp = row(
        "widest graph gap", r"(?:none|length (\d+) driver (unknown|\d+) cycle (-?\d+) timestamp (\d+))")
    if not jumps and not width and offset == "none" and length is None:
        return None
    if not jumps or offset == "none" or length is None or width <= 96:
        raise ValueError(f"inconsistent {name} widest gap")
    offset, length, cycle, timestamp = map(int, (offset, length, cycle, timestamp))
    if not 1 <= length <= 9600 or timestamp - length != width:
        raise ValueError(f"inconsistent {name} widest graph step")
    driver = None if driver == "unknown" else int(driver)
    overlap = min(start + frames, offset + width) - max(start, offset)
    # Use the same two-millisecond tolerance as the native gap counters.
    driver_match = None if driver is None else driver - length > 96 and abs(driver - timestamp) <= 96
    return dict(start=offset, frames=width, overlap_frames=max(0, overlap),
                previous_frames=length, driver_step=driver, cycle_step=cycle,
                timestamp_step=timestamp, driver_match=driver_match,
                cycle_match=abs(cycle - timestamp) <= 96)


def file_ranges(lengths, start, frames):
    """Split a half-open interval at independently measured local track ends."""
    end = start + frames
    base = 0
    files = []
    for index, length in enumerate(lengths, 1):
        limit = base + length
        left, right = max(start, base), min(end, limit)
        if left < right:
            files.append(dict(file=f"{index:05}.mp4", start=left - base, frames=right - left))
        if end <= limit:
            return files
        base = limit
    raise ValueError("Reported gap exceeds published audio")


def gap_publication(rows, length, label="Longest input gap", location="Published gap range"):
    """Read only typed counters and numbered file positions from one failed take."""
    match = re.fullmatch(
        re.escape(label) + r" \(stereo frames\): ([0-9]{1,10}) in published MP4s, ([0-9]{1,10}) outside", rows[0])
    if not match or len(rows) > 2:
        raise ValueError("invalid or duplicate input gap publication")
    saved, outside = map(int, match.groups())
    if saved + outside != length:
        raise ValueError("published input gap disagrees with mixed duration")
    result = dict(published_frames=saved, outside_published_frames=outside)
    if len(rows) == 2:
        match = re.fullmatch(
            re.escape(location) + r": ([0-9]{5})\.mp4 frame ([0-9]{1,20}) to "
            r"([0-9]{5})\.mp4 frame ([0-9]{1,20}) \(end excluded\)", rows[1])
        if not saved or not match:
            raise ValueError("invalid published gap range")
        first, start, last, end = map(int, match.groups())
        if (not 1 <= first <= last <= MAX_AUDIO_SEGMENTS or not 0 < end <= 2**64 - 1 or start > 2**64 - 1
                or (first == last and end - start != saved) or (first != last and end >= saved)):
            raise ValueError("inconsistent published gap range")
        result["range"] = dict(first=first, start=start, last=last, end=end)
    return result


def ending_frames(rows, totals, mix):
    """Check the last consecutive loss on each input against the whole failed mix."""
    count = r"([0-9]{1,20}) (frames?) \(([0-9]{1,20}) ms\)"
    pattern = rf"Missing through end of mix  ·  System audio {count}, microphone {count}"
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("expected one trailing input loss report")
    result = {}
    for i, name in ((1, "System"), (4, "Microphone")):
        frames = int(match[i])
        if (match[i + 1] != ("frame" if frames == 1 else "frames")
                or int(match[i + 2]) != (frames + 47) // 48 or frames > totals.get(name, 0)):
            raise ValueError("inconsistent trailing input loss")
        result[name.lower()] = frames
    system, mic = result["system"], result["microphone"]
    longest = mix["longest_incomplete_gap"]
    # Two inputs can swap during a continuous gap. The longer tail
    # equals the final union only when a single input accounts for it.
    last = max(system, mic)
    end = longest["start"] + longest["frames"]
    if (not 0 < last <= longest["frames"] or min(system, mic) > totals.get("Both inputs", 0)
            or mix["mixed_frames"] - last <= end < mix["mixed_frames"]
            or (end < mix["mixed_frames"] and last + longest["frames"] > mix["incomplete_frames"])
            or (end == mix["mixed_frames"] and last != longest["frames"]
                and max(totals.values()) == mix["incomplete_frames"])):
        raise ValueError("invalid trailing input overlap")
    return result


def interrupted_coverage(report, *, require_classes=False):
    """Extract just before-gain frame counts, never the surrounding error text."""
    marker = "Interrupted mix (48 kHz, before volume). May include unsaved audio."
    lines = report.splitlines()
    loss_rows = [line for line in lines if line.startswith((
        "System loss in frames", "Microphone loss in frames", "Both inputs loss in frames"))]
    total_prefixes = ("System missing ", "Microphone missing ", "Both inputs missing ")
    total_rows = [line for line in lines if line.startswith(total_prefixes)]
    ranges = [line for line in lines if line.startswith("Interrupted input coverage")]
    published = [line for line in lines if line.startswith(("Longest input gap", "Published gap range"))]
    ending = [line for line in lines if line.startswith("Missing through end of mix")]
    locations = [line for line in lines if line.startswith(("System ending ", "Microphone ending "))]
    if ending and not ranges:
        raise ValueError("trailing input loss requires exact coverage")
    if locations and not ending:
        raise ValueError("ending publication requires trailing counts")
    if published and not ranges:
        raise ValueError("input gap publication requires exact coverage")
    if "Interrupted mix (" not in report and not loss_rows and not total_rows and not ranges:
        return None
    if report.count("Interrupted mix (") != 1 or marker not in lines:
        raise ValueError("expected one interrupted mix report per affected attempt")
    start = lines.index(marker) + 1
    totals = {}
    peaks = {}
    for line in lines[start:]:
        match = re.fullmatch(
            r"(System|Microphone|Both inputs) missing (\d+) (frames?) \((\d+) ms\), "
            r"longest (\d+) ms at (\d+):([0-5]\d):([0-5]\d)\.(\d{3})", line)
        if not match:
            if line.startswith(total_prefixes):
                raise ValueError("malformed interrupted mix timing")
            break
        name, frames, unit, ms, longest, *_ = match.groups()
        frames = int(frames)
        if (name in totals or frames == 0 or unit != ("frame" if frames == 1 else "frames")
                or int(ms) != (frames + 47) // 48 or not 0 < int(longest) <= int(ms)):
            raise ValueError("invalid interrupted mix counts")
        totals[name] = frames
        h, m, sec, millis = map(int, match.groups()[5:])
        peaks[name] = ((h * 3600 + m * 60 + sec) * 1000 + millis, int(longest))
    if len(totals) != len(total_rows):
        raise ValueError("misplaced interrupted loss totals")
    if not totals or totals.get("Both inputs", 0) > min(
            totals.get("System", 0), totals.get("Microphone", 0)):
        raise ValueError("invalid interrupted mix overlap")
    details = {}
    if require_classes or loss_rows:
        position = start + len(totals)
        if loss_rows != lines[position:position + len(loss_rows)]:
            raise ValueError("misplaced interrupted loss counters")
        for row in loss_rows:
            match = re.fullmatch(
                r"(System|Microphone) loss in frames: expired (\d+), holes (\d+), "
                r"underrun (\d+) \((\d+) arrived late\)", row)
            if not match:
                raise ValueError("malformed interrupted loss counters")
            name = match[1]
            expired, holes, underrun, late = map(int, match.groups()[1:])
            if (name in details or expired + holes + underrun != totals.get(name)
                    or late > underrun):
                raise ValueError("invalid interrupted loss counts")
            details[name] = dict(expired=expired, holes=holes, underrun=underrun, late=late)
        if details.keys() != totals.keys() - {"Both inputs"}:
            raise ValueError("incomplete interrupted loss counters")
    result = dict(missing=totals, breakdown=details)
    if inputs := input_publications(lines, totals):
        result["input_publication"] = inputs
    if shared := shared_publication(lines, totals.get("Both inputs", 0)):
        result["shared_publication"] = shared
    if not ranges:
        return result
    position = start + len(totals) + len(loss_rows)
    number = r"([0-9]{1,20})"
    match = re.fullmatch(
        rf"Interrupted input coverage: {number} mixed, {number} preroll, {number} incomplete, "
        rf"longest {number} from {number} at 48000 Hz", ranges[0])
    if len(ranges) != 1 or ranges != lines[position:position + 1] or not match:
        raise ValueError("malformed interrupted input coverage")
    mixed, preroll, affected, length, offset = map(int, match.groups())
    both = totals.get("Both inputs", 0)
    if (mixed % 480 or not 0 <= preroll < mixed <= 2**64 - 1
            or affected != totals.get("System", 0) + totals.get("Microphone", 0) - both
            or not 1 <= length <= affected <= mixed or offset + length > mixed
            or max(length, offset) > 0xffffffff or affected > (mixed - affected + 1) * length):
        raise ValueError("inconsistent interrupted input coverage")
    for name, (at, duration) in peaks.items():
        # Starts are rounded down and lengths up. An input covering the
        # whole union has exactly the same earliest longest run.
        if (at * 48 + (duration - 1) * 48 + 1 > mixed or duration > (length + 47) // 48
                or (totals[name] == affected and (at, duration) != (offset // 48, (length + 47) // 48))):
            raise ValueError("interrupted input timing contradicts mix coverage")
    if published:
        if lines[position + 1:position + 1 + len(published)] != published:
            raise ValueError("misplaced input gap publication")
        result["publication"] = gap_publication(published, length)
    result["coverage"] = dict(mixed_frames=mixed, preroll_frames=preroll, incomplete_frames=affected,
                              longest_incomplete_gap=dict(start=offset, frames=length))
    if ending:
        position += 1 + len(published)
        if lines[position:position + 1] != ending:
            raise ValueError("misplaced trailing input loss")
        counts = ending_frames(ending, totals, result["coverage"])
        result["ending_frames"] = counts
        if published or locations:
            if not published or lines[position + 2:position + 2 + len(locations)] != locations:
                raise ValueError("misplaced ending publication")
            result["ending_publication"] = {}
            for name, frames in counts.items():
                if not frames:
                    continue
                label = name.title() + " ending"
                if not locations:
                    raise ValueError("missing ending publication")
                n = 2 if len(locations) > 1 and locations[1].startswith(label + " range") else 1
                result["ending_publication"][name] = gap_publication(
                    locations[:n], frames, label + " gap", label + " range")
                locations = locations[n:]
            if locations:
                raise ValueError("unexpected ending publication")
    return result


# The reduced recording fixture reports positions without packet history.
# Each of the 256 packet ranges can split a missing run at both ends.
MIX_LIMIT = 512
MIX_SPAN_LIMIT = MIX_LIMIT + 2*256


def mix_losses(output, inputs, both, total, *, check_longest=True, shared=None, allow_unclassified=False):
    """Read optional Linux loss traces and check the actual intersection of both sources."""
    names = ("system", "microphone")
    lines = [line for line in output.splitlines() if line.startswith(("system mix loss", "microphone mix loss"))]
    # Only opt-in readers can distinguish positional coverage from packet evidence.
    ranges = ([line for line in output.splitlines() if line.startswith(("system mix range", "microphone mix range"))]
              if allow_unclassified else [])
    if not lines and not ranges:
        return None
    traces = {}
    runs = {}
    for name in names:
        rows = [line for line in lines if line.startswith(name + " ")]
        fallback = [line for line in ranges if line.startswith(name + " ")]
        if fallback:
            if rows != [f"{name} mix losses: unavailable"] or len(fallback) > MIX_LIMIT+1:
                raise ValueError(f"conflicting {name} mix ranges")
            rows = fallback
        elif rows == [f"{name} mix losses: unavailable"]:
            traces[name] = dict(complete=False)
            continue
        label = "ranges" if fallback else "losses"
        if not rows or rows[0] != f"{name} mix {label}: {len(rows) - 1} spans" or len(rows) > MIX_SPAN_LIMIT+1:
            raise ValueError(f"incomplete {name} mix loss trace")
        intervals = []
        spans = []
        counts = dict(observed=0, unseen=0, unchecked=0)
        if fallback:
            counts["unknown"] = 0
            pattern = rf"{name} mix range: (\d+) for (\d+) frames"
        else:
            pattern = rf"{name} mix loss: (\d+) for (\d+) frames, (observed|unseen|unchecked)"
        for line in rows[1:]:
            match = re.fullmatch(pattern, line)
            if not match:
                raise ValueError(f"invalid {name} mix loss")
            start, frames = int(match[1]), int(match[2])
            status = "unknown" if fallback else match[3]
            end = start + frames
            if not frames or end > total or (intervals and start < intervals[-1][1]):
                raise ValueError(f"invalid {name} mix loss bounds")
            if intervals and start == intervals[-1][1]:
                if spans[-1]["status"] == status:
                    raise ValueError(f"unmerged {name} mix losses")
                intervals[-1] = intervals[-1][0], end
            else:
                intervals.append((start, end))
            counts[status] += frames
            spans.append(dict(start=start, frames=frames, status=status))
        track = inputs[name]
        longest = max(intervals, key=lambda item: item[1] - item[0], default=(None, None))
        width = longest[1] - longest[0] if intervals else 0
        if (len(intervals) > MIX_LIMIT or sum(counts.values()) != track["missing"]
                or (check_longest and width != track["longest_gap"])
                or track.get("missing_runs", len(intervals)) != len(intervals)
                or track.get("longest_gap_start", longest[0]) != longest[0]):
            raise ValueError(f"inconsistent {name} mix losses")
        runs[name] = intervals
        traces[name] = dict(complete=True, spans=spans, **counts)
    if len(runs) == 2:
        # Each input's adjacent observed and unseen spans were merged above.
        # Intersections are in mix order, so max keeps the earliest equal peak.
        common = [(max(a, c), min(b, d)) for a, b in runs["system"] for c, d in runs["microphone"]
                  if a < d and c < b]
        if sum(end - start for start, end in common) != both:
            raise ValueError("inconsistent shared mix losses")
        if shared is not None:
            peak = max(common, key=lambda pair: pair[1] - pair[0], default=None)
            if peak != (shared["start"], shared["start"] + shared["frames"]):
                raise ValueError("longest shared gap differs from mixer loss trace")
    return traces


def check_gap_publication(publication, frames, files):
    """Derive confirmed overlap and local positions independently of recorder counters."""
    saved = sum(f["frames"] for f in files)
    expected = dict(published_frames=saved, outside_published_frames=frames - saved)
    if files:
        first, last = files[0], files[-1]
        if int(last["file"][:-4]) <= MAX_AUDIO_SEGMENTS:
            expected["range"] = dict(first=int(first["file"][:-4]), start=first["start"],
                                     last=int(last["file"][:-4]), end=last["start"] + last["frames"])
    if publication != expected:
        raise ValueError("reported input gap disagrees with published audio tracks")


def shared_publication(lines, total):
    """Both inputs absent at the same mix position, counted once."""
    return _publication(lines, total, "Simultaneous")


def input_publications(lines, missing):
    """Only affected inputs with a retained publication range emit a row."""
    results = {}
    for name in ("System", "Microphone"):
        if bounds := _publication(lines, missing.get(name, 0), name):
            results[name.lower()] = bounds
    return results


def _publication(lines, total, label):
    rows = [line for line in lines if line.startswith(f"{label} input loss")]
    if not rows:
        return None
    count = r"([0-9]+)(?: to ([0-9]+))?"
    match = re.fullmatch(rf"{label} input loss \(stereo frames\): {count} in published MP4s, "
                         rf"{count} outside( \(bounds\))?", rows[0])
    if len(rows) != 1 or not match or not total:
        raise ValueError(f"malformed {label.lower()} loss")
    low, high = int(match[1]), int(match[2] or match[1])
    outside = int(match[3]), int(match[4] or match[3])
    if (not 0 <= low <= high <= total or outside != (total - high, total - low)
            or any(bool(match[i]) != (low != high) for i in (2, 4, 5))):
        raise ValueError(f"inconsistent {label.lower()} loss bounds")
    return dict(minimum=low, maximum=high)


def traced_ending_frames(trace, mixed):
    """Join adjacent observed and unseen spans back from the final mixed frame."""
    if not trace["complete"]:
        return None
    start = mixed
    for span in reversed(trace["spans"]):
        if span["start"] + span["frames"] != start:
            break
        start = span["start"]
    return mixed - start
