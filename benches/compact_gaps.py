"""Check compact gap metadata on isolated 48 kHz recordings without inferring xruns."""
import re

from clock_rejections import rejected, repeat_count
from fixture_admission import _repeat_line, packet_union, verify_mix
from lite_mixer_onsets import mix_origin
from lite_steady_edges import compact_edges
from pipewire_cycles import dispatch_scheduler, scheduler_reading
from recording_xruns import gap_edges, gap_history, mixer_report
from recording_xrun_windows import raw_wait_coverage

INPUTS = ("system", "microphone")
WAITS = {"L": "reached", "S": "below", "U": "unavailable"}


def check_tail(rows, expected):
    counts = {key: dict(gaps=0, frames=0) for key in WAITS.values()}
    for row in rows:
        bucket = counts[WAITS[row["wait_class"]]]
        bucket["gaps"] += 1
        bucket["frames"] += row["frames"]
    if counts != expected:
        raise ValueError("compact waits disagree with whole-take counters")
    return counts


def callback_window(poll, prior):
    """Compare this input's callback to the scheduled cycle, allowing for tick rounding."""
    from full_hd_schedule import ROUNDING_NS

    if poll is None or poll.get("input_after_first_ns") is None:
        return None
    delay = poll["input_after_first_ns"]
    first, last = poll["callback_cycle_ns"]
    lo, hi = first+delay-ROUNDING_NS, last+delay+ROUNDING_NS
    period = prior*10**9
    reached = "reached" if lo*48000 >= period else "below" if hi*48000 < period else "uncertain"
    # This is relative to ClockAnchor.offset's rounded integer reference.
    # Keep the wider period bounds for comparisons without the profiler clock.
    return dict(from_cycle_ns=[lo, hi], from_reference_ns=[first+delay, last+delay],
                after_first_ns=delay, to_dequeue_ns=poll["input_to_dequeue_ns"],
                prior_frames=prior, period=reached)


def tail_poll(raw, gap, prior, elapsed):
    """Use durations from the same delivery as the callback, never a neighbouring poll."""
    match = re.fullmatch(r"(\d{1,20}) (\d{1,20}) (\d{1,20}) spa (unavailable|\d{1,10} \d{1,10} \d{1,10})", raw)
    if not match:
        raise ValueError("invalid tail poll")
    before, first, until = map(int, match.groups()[:3])
    if first+elapsed != until or before+until >= 2**64:
        raise ValueError("invalid tail poll timeline")
    poll = dict(before_final_poll_ns=before, until_first_process_ns=first, until_dequeue_ns=until)
    event = "U"
    if match[4] != "unavailable":
        parts = list(map(int, match[4].split()))
        if max(parts) >= 2**32 or sum(parts) != first:
            raise ValueError("invalid tail SPA phases")
        event = "L" if parts[1]*48000 >= prior*10**9 else "S"
        poll["spa_phases"] = {k: dict(wall_ns=v) for k, v in zip(("before", "wait", "after"), parts, strict=True)}
    if event != gap.get("event_class"):
        raise ValueError("tail SPA wait disagrees with recorded class")
    return poll


def tail_callbacks(text, name, edges, sizes):
    """Bind each optional callback to both its compact gap index and packet number."""
    headers = [s for s in text.splitlines() if s.startswith(f"Private tail callbacks {name}")]
    rows = [s for s in text.splitlines() if s.startswith(f"Private tail callback {name}")]
    if not headers and not rows:
        return None
    header = f"Private tail callbacks {name}: {len(edges)}"
    with_polls = headers == [header+" polls"]
    if (not with_polls and headers != [header]) or len(rows) != len(edges):
        raise ValueError("incomplete tail callback history")
    measured = 0
    for i, (row, gap) in enumerate(zip(rows, edges, strict=True), 64):
        prefix = f"Private tail callback {name}: {i} {gap['packet_index']} "
        if not row.startswith(prefix):
            raise ValueError("tail callback on the wrong delivery")
        timing = row[len(prefix):]
        if timing == "unavailable":
            gap["callback"] = None
            continue
        timing, sep, raw = timing.partition(" poll ")
        if bool(sep) != with_polls:
            raise ValueError("incomplete tail poll history")
        match = re.fullmatch(r"(\d{1,20}) (-?\d{1,20}) (-?\d{1,20}) (\d{1,20}) (\d{1,20})", timing)
        if not match:
            raise ValueError("invalid tail callback")
        prior, low, high, offset, remaining = map(int, match.groups())
        if (not 0 < sizes["min_frames"] <= prior <= sizes["max_frames"] < 2**64
                or not -(2**63) <= low <= high < 2**63 or offset+remaining >= 2**64):
            raise ValueError("invalid tail callback bounds")
        if with_polls:
            gap["return_poll"] = tail_poll(raw, gap, prior, offset+remaining)
        gap["callback"] = callback_window(dict(callback_cycle_ns=[low, high], input_after_first_ns=offset,
                                                input_to_dequeue_ns=remaining), prior)
        measured += 1
    return dict(measured=measured, unavailable=len(rows)-measured)


def read_track(text, name, sizes):
    pairs, omitted = gap_history(text, name, allow_prefix=True)
    prefix = gap_edges(text, name, {}, pairs)
    total = len(prefix)+omitted
    (packets, gaps, widest), = re.findall(
        rf"^{name} input: (\d+) packets, forward gaps (\d+), widest (\d+) frames,", text, re.M)
    source = dict(packets=int(packets), gaps=int(gaps), widest=int(widest))
    if source["packets"] != sizes["packets"] or source["gaps"] != total:
        raise ValueError("inconsistent compact gap header")
    ids = re.findall(rf"^{name} gap native: (\d+) packet (\d+) driver ", text, re.M)
    previous = 0
    for i, (gap, pair, (index, packet)) in enumerate(zip(prefix, pairs, ids, strict=True)):
        packet = int(packet)
        if int(index) != i or not previous < packet < source["packets"]:
            raise ValueError("unordered prefix delivery")
        previous = packet
        gap.update(packet_index=packet, before=int(pair[0]), after=int(pair[1]))
    tail = compact_edges(text, name, source, prefix, omitted)
    if tail is None or tail["omitted"]:
        raise ValueError("need full compact gap coverage")
    rows = prefix + tail["rows"]
    if max((r["frames"] for r in rows), default=0) != source["widest"]:
        raise ValueError("incorrect widest compact gap")
    for a, b in zip(rows, rows[1:]):
        if a["packet_index"]+1 == b["packet_index"] and a["after"] != b["before"]:
            raise ValueError("adjacent returns disagree on graph clock")
    coverage = raw_wait_coverage(text, name, prefix, omitted)
    if total and coverage is None:
        raise ValueError("missing whole-take wait counters")
    stats = dict(detailed=len(prefix), compact=omitted)
    callbacks = tail_callbacks(text, name, tail["rows"], sizes)
    if callbacks is not None:
        stats["tail_callbacks"] = callbacks
        polls = [g["return_poll"] for g in tail["rows"] if "return_poll" in g]
        stats["tail_polls"] = dict(measured=len(polls), spa=sum("spa_phases" in p for p in polls))
    if coverage:
        stats["waits"] = check_tail(tail["rows"], coverage["omitted"])
        if "ready_order" in coverage:
            stats["detailed_ready_order"] = coverage["ready_order"]
    return rows, stats


def partition(ranges, name, rows, prefix):
    """Charge every missing mixer frame once even when a raw timestamp repeats."""
    totals = dict(detailed=0, below=0, reached=0, unavailable=0, ambiguous=0, unmatched=0)
    for part in ranges:
        if name not in part:
            continue
        owners = part[name]["gaps"]
        if not owners:
            key = "unmatched"
        elif len(owners) != 1:
            key = "ambiguous"
        elif owners[0] < prefix:
            key = "detailed"
        else:
            key = WAITS[rows[owners[0]]["wait_class"]]
        totals[key] += part["frames"]
    return totals


def channel_comparisons(text, name, sizes, snapshots):
    """Current compact recordings require one channel row per retained repeat."""
    from probe_packets import checked_channels, parse_channels, rejected_positions

    totals = rejected_positions(text, name, sizes["rejected_frames"])
    lines = [s for s in text.splitlines() if s.startswith(name+" repeat channels:")]
    return checked_channels(parse_channels(lines, name), snapshots, totals)


def alignments(text, name, snapshots):
    """A consumed prefix is fixed by the mix cursor, even across block boundaries."""
    lines = [s for s in text.splitlines() if s.startswith(name+" repeat alignment:")]
    pattern = (rf"{name} repeat alignment: packet (\d{{1,20}}), gap minus corrected end (-?\d{{1,20}}), "
               r"gap minus cursor (unread|-?\d{1,20}), marked return (true|false)")
    result = {}
    for row, line in zip(snapshots, lines, strict=True):
        match = re.fullmatch(pattern, line)
        if not match or int(match[1]) != row["packet"]:
            raise ValueError("misaligned repeat boundary")
        offset = int(match[2])
        lead = None if match[3] == "unread" else int(match[3])
        size = row["frames"]
        passed = -(lead or 0)
        if (abs(offset) >= 2**64 or abs(passed) >= 2**64
                or row["gap"]["passed"] != min(size, max(0, passed))
                or row["returned"]["passed"] != min(size, max(0, passed-size))):
            raise ValueError("mix cursor disagrees with snapshot")
        result[row["packet"]] = dict(offset=offset, lead=lead, marked=match[4] == "true")
    return result


def repeats(text, name, sizes, edges, detailed, ranges, frames, inventory):
    """Verify both sides of each repeat independently of the detailed gap limit."""
    rows, info = inventory
    size = sizes["min_frames"]
    if info["omitted"] or size != sizes["max_frames"]:
        # The tail does not store the previous packet size or acceptance flags.
        return None, None
    returns = {edge["packet_index"]: i for i, edge in enumerate(edges)}
    gaps = [dict(edge, prior_frames=size) for edge in edges]
    report = repeat_count(text, name, sizes, gaps, returns, rows, 0, current=True)
    snapshots = report.get("snapshots", {}).get("rows", [])
    if len(snapshots) != report.get("reported", 0):
        raise ValueError("missing repeat snapshots")
    channels = channel_comparisons(text, name, sizes, snapshots)
    alignment = alignments(text, name, snapshots)
    label = "System audio" if name == "system" else "Microphone"
    prefix = label + " repeat coverage"
    expected = []
    events = {}
    result = dict(rejected=len(rows), pairs=0, compact=0, prior_missing=0, repeated_missing=0)

    def coverage(start):
        left, right = max(start, 0), min(start+size, frames)
        lost = sum(max(0, min(part["start"]+part["frames"], right)-max(part["start"], left))
                   for part in ranges if name in part)
        return dict(positions=max(0, right-left), missing=lost)

    for event in snapshots:
        packet = event["packet"]
        row, cycle = rows[packet]
        index = returns[packet-1]
        gap = edges[index]
        if cycle-row["cycle_step"] != gap["after"]:
            raise ValueError("repeated packet disagrees with return clock")
        prior, repeated = coverage(gap["start"]), coverage(row["start"])
        expected.append(_repeat_line(prefix, packet, prior, repeated))
        # Only the profiler join needs the raw driver tick. Never include
        # it in the public compact summary, including on partial failure.
        events[packet] = dict(gap=index, cycle=cycle, intact=event["intact"], channels=channels[packet],
                              alignment=alignment[packet], prior=prior["missing"], repeated=repeated["missing"])
        result["pairs"] += 1
        result["compact"] += index >= detailed
        result["prior_missing"] += prior["missing"]
        result["repeated_missing"] += repeated["missing"]
    if "first_timing" in report:
        packet = snapshots[0]["packet"]
        timing = report["first_timing"]
        if timing["graph_step"] != rows[packet][0]["cycle_step"]:
            raise ValueError("first repeat graph clock disagrees with rejection")
        events[packet]["first_timing"] = timing
        result["first_timing"] = timing
        if "first_dispatch" in report:
            events[packet]["first_dispatch"] = report["first_dispatch"]
            result["first_dispatch"] = report["first_dispatch"]
    if [s for s in text.splitlines() if s.startswith(prefix)] != expected:
        raise ValueError("repeat coverage differs from compact gaps")
    return result, events


def transfer_sample(part):
    if part == "unavailable":
        return None
    match = re.fullmatch(r"dequeue (\d+) delivery (\d+) hold (\d+) producer (\d+) consumer (\d+) "
                         r"same dispatch (true|false) callback (\d+|unavailable) wait (\d+|unavailable)", part)
    if not match:
        raise ValueError("invalid rejection transfer")
    keys = ("dequeue_ns", "delivery_ns", "hold_ns", "producer_ns", "consumer_ns",
            "callback_to_dequeue_ns", "wait_ns")
    fields = match.groups()[:5]+match.groups()[6:]
    values = [None if s == "unavailable" else int(s) for s in fields]
    if any(n is not None and n >= 2**64 for n in values):
        raise ValueError("invalid transfer duration")
    row = dict(zip(keys, values, strict=True))
    row["same_dispatch"] = match[6] == "true"
    callback = row["callback_to_dequeue_ns"]
    if (callback is not None and callback > row["dequeue_ns"]
            or row["same_dispatch"] and (callback is not None or row["wait_ns"] is not None)):
        raise ValueError("invalid callback or scheduler evidence")
    return row


def rejection_transfers(text, name, rows):
    """Join by delivery index even when successive packet starts are identical."""
    prefix = f"{name} rejection transfers ns: packet "
    lines = [s for s in text.splitlines() if s.startswith(name+" rejection transfers")]
    if not lines and " rejection transfers ns:" not in text:
        return None
    result = {}
    for packet, line in zip(rows, lines, strict=True):
        start = f"{prefix}{packet}, prior "
        if not line.startswith(start):
            raise ValueError("wrong rejection transfer order")
        before, after = map(transfer_sample, line[len(start):].split(", current "))
        if (before and packet < 2) or (after and not packet):
            raise ValueError("transfer before the first packet")
        steps = None
        if before and after:
            # From dequeue to worker dispatch and then on to the mixer.
            delta = (after["dequeue_ns"] + after["hold_ns"] + after["producer_ns"]
                     - before["hold_ns"] - before["producer_ns"])
            if (delta < 0 or after["same_dispatch"] != (delta == 0)
                    or delta + after["consumer_ns"] != after["delivery_ns"] + before["consumer_ns"]):
                raise ValueError("inconsistent rejection transfer timing")
            if (after["callback_to_dequeue_ns"] is not None
                    and after["callback_to_dequeue_ns"] > after["dequeue_ns"]-before["hold_ns"]-before["producer_ns"]):
                raise ValueError("callback precedes prior dispatch")
            # The final poll can have no callback for this input. Never
            # substitute a dequeue time or a callback on the other input.
            a, b = before["callback_to_dequeue_ns"], after["callback_to_dequeue_ns"]
            callback = None if a is None or b is None else after["dequeue_ns"] + a - b
            steps = dict(callback_ns=callback, dequeue_ns=after["dequeue_ns"],
                         dispatch_ns=delta, delivery_ns=after["delivery_ns"])
        if packet-1 in result and before != result[packet-1]["current"]:
            raise ValueError("adjacent rejections disagree on the shared packet")
        result[packet] = dict(prior=before, current=after, steps=steps)
    return result


def rejection_queues(text, name, rows):
    """Check every shared queue sample and signed step by packet number."""
    lines = [s for s in text.splitlines() if s.startswith(name+" rejection queue")]
    if not lines and " rejection queues:" not in text:
        return None
    known, steps, result = {}, {}, {}
    for packet, line in zip(rows, lines, strict=True):
        start = f"{name} rejection queues: packet {packet}, "
        if not line.startswith(start):
            raise ValueError("wrong rejection queue order")
        samples, advances = line[len(start):].split(", steps start/graph/stream ")
        queues = []
        for index, sample in zip(range(packet-2, packet+1), samples.split(", "), strict=True):
            if index < 0 and sample == "unavailable":
                queues.append(None)
                continue
            if index < 0 or not re.fullmatch(r"\d{1,10}/\d{1,10}/\d{1,20}/\d{1,20}", sample):
                raise ValueError("invalid rejection queue")
            values = list(map(int, sample.split("/")))
            if (max(values[:2]) >= 2**32 or max(values[2:]) >= 2**64
                    or known.setdefault(index, values) != values):
                raise ValueError("inconsistent rejection queue")
            queues.append(values)
        window = dict(queues=queues)
        for i, (key, advance) in enumerate(zip(("prior", "current"), advances.split(" "), strict=True)):
            index = packet-1+i
            if index <= 0 and advance == "unavailable":
                window[key] = None
                continue
            match = re.fullmatch(r"(-?\d{1,20})/(-?\d{1,20})/(\d{1,20}|unavailable)", advance)
            if index <= 0 or not match:
                raise ValueError("invalid rejection clock step")
            raw, graph = int(match[1]), int(match[2])
            stream = None if match[3] == "unavailable" else int(match[3])
            if (max(abs(raw), abs(graph), stream or 0) >= 2**64
                    or steps.setdefault(index, advance) != advance):
                raise ValueError("inconsistent rejection clock step")
            if index in rows:
                row = rows[index][0]
                if (raw, graph) != (row["start_step"], row["cycle_step"]):
                    raise ValueError("rejection clocks disagree")
            # Same sign as gap_adjustments.delay. A synthetic shift of the
            # packet start also changes this residual, even at constant delay.
            change = sum(queues[i+1][2:])-sum(queues[i][2:])
            window[key] = dict(start=raw, graph=graph, stream=stream,
                               queue_change=change, residual=raw-graph+change)
        result[packet] = window
    return result


def check_repeat_queues(window, event, edge, detailed, native, queues, size):
    prior, current = window["prior"], window["current"]
    index = event["gap"]
    if (not prior or not current or prior["start"] != 2*size or current["start"]
            or prior["graph"] != edge["after"]-edge["before"]
            or "first_timing" in event and current["stream"] != event["first_timing"]["stream_step"]):
        raise ValueError("repeat clock steps disagree")
    if index < detailed:
        blocks = ["/".join(map(str, q)) for q in window["queues"]]
        driver = "unknown" if prior["stream"] is None else str(prior["stream"])
        if (len(native) != detailed or len(queues) != detailed
                or not native[index].startswith(f"{index} packet {edge['packet_index']} driver {driver}, ")
                or queues[index] != f"{index} prior {blocks[0]}, next {blocks[1]}, successor {blocks[2]}"):
            raise ValueError("repeat differs from detailed queue or driver")
    event["clocks"] = window


def rejection_dispatch(text, name, inventory, edges, detailed, events, sizes):
    """Join scheduler deltas by rejection number, including repeats after the gap trace fills."""
    rows, info = inventory
    prefix = name+" rejection dispatch: "
    lines = [s for s in text.splitlines() if s.startswith(prefix)]
    if len(lines) != len(rows):
        raise ValueError("incomplete rejection dispatch inventory")
    transfers = rejection_transfers(text, name, rows)
    clocks = rejection_queues(text, name, rows)
    if clocks:
        native = re.findall(rf"^{name} gap native: (.*)$", text, re.M)
        queues = re.findall(rf"^{name} gap queue: (.*)$", text, re.M)
    totals = dict(reached=0, below=0, unavailable=0, variable=0, omitted=info["omitted"])
    post = [s for s in text.splitlines() if s.startswith(name+" post-gap packet: ")]
    for packet, line in zip(rows, lines, strict=True):
        start = f"{prefix}packet {packet}, "
        if not line.startswith(start):
            raise ValueError("rejection dispatch order mismatch")
        timing = scheduler_reading(line[len(start):], name)
        if timing is None:
            bucket = "unavailable"
        elif not packet:
            raise ValueError("first rejection has no previous delivery")
        elif sizes["min_frames"] != sizes["max_frames"]:
            bucket = "variable"
        else:
            wait = timing["runnable_wait_ns"]
            bucket = "reached" if wait*48000 >= sizes["min_frames"]*10**9 else "below"
        totals[bucket] += 1
        if transfers is not None:
            current = transfers[packet]["current"]
            if current and current["wait_ns"] != (timing and timing["runnable_wait_ns"]):
                raise ValueError("rejection transfer disagrees with dispatch wait")
        if not events or packet not in events:
            continue
        event = events[packet]
        if transfers is not None:
            event["transfers"] = transfers[packet]
            if "first_timing" in event and (not current or any(
                    current[k] != event["first_timing"][k] for k in ("dequeue_ns", "delivery_ns"))):
                raise ValueError("first repeat intervals disagree with trace")
        if "first_dispatch" in event:
            sample = event["first_dispatch"]
            if (not transfers or not transfers[packet]["current"] or not clocks
                    or transfers[packet]["current"]["same_dispatch"] != sample["same_dispatch"]
                    or clocks[packet]["current"]["queue_change"] != sample["queue_change"]):
                raise ValueError("first repeat dispatch disagrees with trace")
        index = event["gap"]
        if edges[index]["packet_index"]+1 != packet:
            raise ValueError("rejection dispatch follows another return")
        if clocks:
            check_repeat_queues(clocks[packet], event, edges[index], detailed, native, queues, sizes["min_frames"])
        if index < detailed:
            marker = (f"{name} post-gap packet: {index} packet {packet-1} clock accepted, "
                      "successor clock rejected, ")
            if (len(post) != detailed or not post[index].startswith(marker)
                    or dispatch_scheduler(post[index][len(marker):], name) != timing):
                raise ValueError("rejection dispatch differs from detailed successor")
        event["dispatch"] = dict(wait=bucket,
                                 elapsed_ns=timing["elapsed_ns"] if timing else None,
                                 wait_ns=timing["runnable_wait_ns"] if timing else None)
    return totals


def summarize(text, sizes, capture, frames):
    """Return public counters followed by the private profiler inputs."""
    mix_origin(text, INPUTS)
    tracks = {}
    summary = {}
    for name in INPUTS:
        edges, summary[name] = read_track(text, name, sizes[name])
        tracks[name] = dict(gaps=edges)
    total, mix = mixer_report(text, tracks)
    if not mix:
        raise ValueError("missing mixer report for compact gaps")
    if total != frames:
        raise ValueError(f"compact mix length mismatch: {total} frames, expected {frames}")
    if mix["shared"] != capture["both"]:
        raise ValueError(f"compact shared loss mismatch: {mix['shared']} frames, expected {capture['both']}")
    if mix["ranges"] is None:
        raise ValueError("incomplete mixer loss ranges for compact gaps")
    traces = {}
    for name, stats in summary.items():
        edges = tracks[name]["gaps"]
        inventory = rejected(text, name, sizes[name])
        rows, info = inventory
        tracks[name]["rejected"] = set(rows)
        traces[name] = dict(info, rows=[row for row, _ in rows.values()])
        tracks[name]["mix_returns"] = [dict(start=r["start"], end=r["start"]+r["frames"])
                                       for r in mix["ranges"] if name in r]
        stats["mix"] = partition(mix["ranges"], name, edges, stats["detailed"])
        stats["repeats"], tracks[name]["events"] = repeats(
            text, name, sizes[name], edges, stats["detailed"], mix["ranges"], frames, inventory)
        events = tracks[name]["events"]
        stats["repeat_channels"] = None if events is None else {
            key: sum(event["channels"][key] for event in events.values())
            for key in ("equal", "left_only", "right_only", "both", "unavailable")
        }
        stats["rejection_dispatch"] = rejection_dispatch(
            text, name, inventory, edges, stats["detailed"], tracks[name]["events"], sizes[name])
        if sum(stats["mix"].values()) != capture[name]:
            raise ValueError("inconsistent compact mixer loss")
    unions = verify_mix(text, traces, tracks, coverage=packet_union)
    for name, trace in traces.items():
        summary[name]["rejected_mix"] = None if trace["omitted"] else unions.get(name, dict(positions=0, missing=0))
    return summary, tracks, mix["ranges"]
