"""Relative capture diagnostics used by the synthetic recording test."""
import re


def ticks(ns):
    return (ns * 48000 + 500_000_000) // 1_000_000_000


EMPTY_REASONS = ("zero_size", "empty_zero", "empty_sized")
SKIP_REASONS = ("gap", "header_corrupt", "chunk_corrupt", "empty", *EMPTY_REASONS, "no_clock")
GAP_REASONS = ("header", "skipped_header", *SKIP_REASONS, "pause", "route")


def packet_reasons(text, marked):
    """The producer emits each cause once in a fixed order, even after multiple skips."""
    causes = [] if text == "none" else text.split("+")
    if (bool(causes) != marked or causes != [item for item in GAP_REASONS if item in causes]
            or ("skipped_header" in causes and not set(causes).intersection(SKIP_REASONS))
            or ("empty" in causes and set(causes).intersection(EMPTY_REASONS))):
        raise ValueError("inconsistent native discontinuity reasons")
    return causes


def empty_declaration(text, reasons):
    """Decode a skipped buffer declaration relative to the caller's anchor."""
    if "empty" in reasons or ("empty_sized" in reasons) != (text != "none"):
        raise ValueError("empty span disagrees with following packet")
    if text in ("none", "untraced", "layout", "clock", "disjoint", "corrupt"):
        if text == "corrupt" and "chunk_corrupt" not in reasons:
            raise ValueError("missing corrupt chunk marker")
        return dict(status=text)
    match = re.fullmatch(r"([1-9][0-9]{0,9}) chunks ([1-9][0-9]{0,19}) frames at (0|-?[1-9][0-9]{0,19})", text)
    if not match:
        raise ValueError("malformed empty span")
    chunks, frames, offset = map(int, match.groups())
    if chunks >= 2**32 or not chunks <= frames <= chunks * ((2**32 - 1) // 8):
        raise ValueError("impossible empty span")
    return dict(status="positioned", chunks=chunks, frames=frames, offset=offset)


def empty_span(text, reasons, previous, missing):
    """Intersect a declaration with the raw half-open gap, independently of mixer coverage."""
    span = empty_declaration(text, reasons)
    if span["status"] != "positioned":
        return span
    offset = span["offset"]
    end = offset + span["frames"]
    # At least one possible absolute origin must keep both neighboring
    # packet starts and the entire neutral declaration within u64.
    if max(previous, -offset) + max(missing, end) >= 2**64:
        raise ValueError("impossible empty span")
    overlap = max(0, min(end, missing) - max(offset, 0))
    return dict(span, trailing=missing - end, overlap=overlap, uncovered=missing - overlap)


def unsigned(item, key):
    value = item.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid profiler {key}")
    return value


def follower_state(item):
    """A triggered snapshot can still contain the preceding wake time."""
    status = item.get("status")
    if status == "not-triggered":
        return "not_triggered"
    if status not in ("triggered", "finished"):
        return "unknown"
    signal, awake, finish = (unsigned(item, key) for key in ("signal", "awake", "finish"))
    if not signal or not awake:
        return "unknown"
    if awake < signal:
        return "wake_before_signal"
    if finish < awake:
        return "finish_before_wake"
    return "ordered"


def native_poll_timing(line, name, index, elapsed, *, previous_frames=None, label="gap"):
    """Partition only the time from the prior dispatch to the next dequeue."""
    prefix = f"{name} {label} poll: {index} "
    if line == prefix + "unavailable":
        return None
    line, observed, phases = line.partition(", SPA before/wait/after ")
    line, measured, cpu = line.partition(", CPU before callback ")
    line, separator, delay = line.partition(", input after first ")
    match = re.fullmatch(re.escape(prefix) + r"([0-9]{1,20}) intervening, before final poll ([0-9]{1,20}) ns, "
                         r"until dequeue ([0-9]{1,20}) ns(?:, intervening time (unavailable|[0-9]{1,20} ns))?"
                         r"(?:, intervening work (?P<callbacks>[0-9]{1,20}) callbacks "
                         r"(?P<timeouts>[0-9]{1,20}) timeouts (?P<cpu>[0-9]{1,20}) ns CPU"
                         r"(?: \(callback polls (?P<callback_cpu>[0-9]{1,20}) ns, timeout polls (?P<timeout_cpu>[0-9]{1,20}) ns\)"
                         r"(?:, elapsed callback polls (?P<callback_wall>[0-9]{1,20}) ns "
                         r"\(before first (?P<callback_prefix>[0-9]{1,20}) ns\), timeout polls (?P<timeout_wall>[0-9]{1,20}) ns"
                         r"(?:, interrupted (?P<interrupted>[0-9]{1,20}))?"
                         r"(?:, route callbacks(?P<route>(?: [a-z_+]{1,128}){1,8})"
                         r"(?:, last route entry (?P<route_lead>[0-9]{1,10}) ns before final poll"
                         r"(?: at index (?P<route_index>[0-7]))?)?)?"
                         r"(?:, intervening SPA before/wait (?P<spa>(?:[0-9]{1,10}/[0-9]{1,10} ){3})ns)?"
                         r")?)?)?"
                         r"(?:, first callback (?P<entry>unavailable|[0-9]{1,20} ns)"
                         r"(?:, callback relative to cycle (?P<low>-?[0-9]{1,19}) to (?P<high>-?[0-9]{1,19}) ns)?)?", line)
    if not match:
        raise ValueError(f"invalid {name} native poll timing")
    count, before, until = map(int, match.group(1, 2, 3))
    if count >= 2**64 or before + until != elapsed or elapsed >= 2**64:
        raise ValueError(f"inconsistent {name} native poll timing")
    result = dict(intervening_polls=count, before_final_poll_ns=before, until_dequeue_ns=until)
    if (duration := match[4]) is not None:
        result.update(intervening_ns=None, between_polls_ns=None)
        if duration != "unavailable":
            elapsed_polls = int(duration.removesuffix(" ns"))
            if elapsed_polls > before or (not count and elapsed_polls):
                raise ValueError(f"inconsistent {name} intervening poll timing")
            result.update(intervening_ns=elapsed_polls, between_polls_ns=before - elapsed_polls)
        elif not count:
            raise ValueError(f"missing {name} zero poll timing")
    if match["callbacks"] is not None:
        result["intervening_work"] = dict(with_callback=int(match["callbacks"]), timeouts=int(match["timeouts"]),
                                          cpu_ns=int(match["cpu"]))
        if match["callback_cpu"] is not None:
            result["intervening_work"].update(callback_poll_cpu_ns=int(match["callback_cpu"]),
                                              timeout_cpu_ns=int(match["timeout_cpu"]))
        if match["callback_wall"] is not None:
            result["intervening_work"].update(callback_poll_ns=int(match["callback_wall"]),
                                              before_callback_ns=int(match["callback_prefix"]),
                                              timeout_ns=int(match["timeout_wall"]))
        if match["interrupted"] is not None:
            result["intervening_work"]["interrupted"] = int(match["interrupted"])
        if match["route"] is not None:
            result["route_callbacks"] = match["route"].split()
            if match["route_lead"] is not None:
                result["last_route_lead_ns"] = int(match["route_lead"])
                if match["route_index"] is not None:
                    result["last_route_index"] = int(match["route_index"])
        if match["spa"] is not None:
            times = [int(v) for v in match["spa"].replace("/", " ").split()]
            result["intervening_work"].update(zip(POLL_SPA_KEYS, times, strict=True))
    if (entry := match["entry"]) is not None:
        result.update(until_first_process_ns=None, process_to_dequeue_ns=None)
        if entry != "unavailable":
            first = int(entry.removesuffix(" ns"))
            if first > until:
                raise ValueError(f"inconsistent {name} native callback timing")
            result.update(until_first_process_ns=first, process_to_dequeue_ns=until - first)
    if match["low"] is not None:
        low, high = map(int, match.group("low", "high"))
        if entry == "unavailable" or not -(2**63) <= low <= high < 2**63:
            raise ValueError(f"inconsistent {name} callback clock bounds")
        result["callback_cycle_ns"] = [low, high]
    if separator:
        if "callback_cycle_ns" not in result or not re.fullmatch(r"unavailable|[0-9]{1,20} ns", delay):
            raise ValueError(f"invalid {name} input callback timing")
        result.update(input_after_first_ns=None, input_to_dequeue_ns=None)
        if delay != "unavailable":
            offset = int(delay.removesuffix(" ns"))
            if offset > result["process_to_dequeue_ns"]:
                raise ValueError(f"inconsistent {name} input callback timing")
            result.update(input_after_first_ns=offset, input_to_dequeue_ns=result["process_to_dequeue_ns"] - offset)
    if measured:
        if not separator or not re.fullmatch(r"unavailable|[0-9]{1,20} ns", cpu):
            raise ValueError(f"invalid {name} pre-callback CPU time")
        value = None if cpu == "unavailable" else int(cpu.removesuffix(" ns"))
        if value is not None and value > result["until_first_process_ns"]:
            raise ValueError(f"inconsistent {name} pre-callback CPU time")
        result["first_process_cpu_ns"] = value
    if observed:
        triple = r"([0-9]{1,10}/[0-9]{1,10}/[0-9]{1,10}) ns"
        phases, requested, timeout = phases.partition(", poll request ")
        if requested:
            if not re.fullmatch(r"[0-9]{1,10} ms", timeout) or int(timeout[:-3]) >= 2**32:
                raise ValueError(f"invalid {name} poll request")
            result["poll_request_ms"] = int(timeout[:-3])
        parts = re.fullmatch(triple + r", CPU (?:" + triple + r"|wait only (\d{1,10}) ns|unavailable)", phases)
        if not measured or not parts:
            raise ValueError(f"invalid {name} SPA wait phases")
        wall = list(map(int, parts[1].split("/")))
        if max(wall) >= 2**32 or sum(wall) != result["until_first_process_ns"]:
            raise ValueError(f"inconsistent {name} SPA elapsed time")
        costs = [None] * 3
        if parts[2]:
            costs = list(map(int, parts[2].split("/")))
            if sum(costs) != result["first_process_cpu_ns"] or any(c > w for c, w in zip(costs, wall)):
                raise ValueError(f"inconsistent {name} SPA CPU time")
        elif parts[3]:
            wait = int(parts[3])
            total = result["first_process_cpu_ns"]
            if wait > wall[1] or total is not None and wait > total:
                raise ValueError(f"inconsistent {name} wait CPU time")
            costs[1] = wait
        result["spa_phases"] = {key: dict(wall_ns=wall[i], cpu_ns=costs[i])
                                for i, key in enumerate(("before", "wait", "after"))}
    return result


POLL_CPU_FIELDS = {"callback_poll_cpu_ns", "timeout_cpu_ns"}
POLL_SPLIT_FIELDS = POLL_CPU_FIELDS | {"callback_poll_ns", "timeout_ns", "before_callback_ns"}


POLL_SPA_KEYS = tuple(f"{kind}_{phase}_ns" for kind in ("callback", "timeout", "other")
                      for phase in ("before_wait", "wait"))
POLL_SPA_FIELDS = POLL_SPLIT_FIELDS | set(POLL_SPA_KEYS)
POLL_FIELDS = POLL_SPA_FIELDS | {"interrupted"}


CALLBACK_FLAGS = ("inactive", "no_buffer", "header_skip", "zero_size", "empty_zero",
                  "empty_sized", "chunk_corrupt", "no_clock", "before_reset", "multiple")


def validate_route_callbacks(entries, count):
    """One union per callback-bearing iteration, including peer-only iterations."""
    if not isinstance(entries, list) or not 1 <= len(entries) <= 8 or len(entries) != count:
        raise ValueError("inconsistent route callback count")
    for entry in entries:
        if entry in ("peer", "peer_empty", "peer_pcm"):
            continue
        if not isinstance(entry, str) or not 1 <= len(entry) <= 128:
            raise ValueError("invalid route callback")
        parts = entry.removesuffix("+peer_pcm").split("+")
        if parts == ["multiple"] or parts != [key for key in CALLBACK_FLAGS if key in parts]:
            raise ValueError("invalid route callback flags")
        # A skipped planar buffer can report both planes. Inactive, no
        # buffer, header, clock and reset exits are mutually exclusive.
        if len(parts) > 1 and "multiple" not in parts and (
                set(parts) - {"zero_size", "empty_zero", "empty_sized", "chunk_corrupt"}
                or len(set(parts) - {"chunk_corrupt"}) > 2):
            raise ValueError("incompatible route callback flags")


def validate_intervening_work(poll):
    work = poll.get("intervening_work")
    if "last_route_lead_ns" in poll or "last_route_index" in poll:
        lead = poll.get("last_route_lead_ns")
        routes = poll.get("route_callbacks")
        peers = ("peer", "peer_pcm", "peer_empty")
        local = [i for i, entry in enumerate(routes) if entry not in peers] if isinstance(routes, list) else []
        index = poll.get("last_route_index", len(routes) - 1 if local else None)
        if (not local or type(index) is not int or index != local[-1]
                or type(lead) is not int or not 0 <= lead < 2**32
                or lead > poll["before_final_poll_ns"]):
            raise ValueError("invalid last local callback entry")
    required = {"with_callback", "timeouts", "cpu_ns"}
    count, elapsed = poll.get("intervening_polls"), poll.get("intervening_ns")
    if (type(count) is not int or not 0 <= count < 2**64 or type(elapsed) is not int or not 0 <= elapsed < 2**64
            or not isinstance(work, dict) or set(work) not in (
                required, required | POLL_CPU_FIELDS, required | POLL_SPLIT_FIELDS,
                required | POLL_SPA_FIELDS, required | POLL_SPLIT_FIELDS | {"interrupted"}, required | POLL_FIELDS)
            or any(type(v) is not int or not 0 <= v < 2**64 for v in work.values())
            or work["with_callback"] + work["timeouts"] + work.get("interrupted", 0) > count
            or work["cpu_ns"] > elapsed):
        raise ValueError("invalid intervening poll work")
    if "route_callbacks" in poll:
        validate_route_callbacks(poll["route_callbacks"], work["with_callback"])
    if "callback_poll_cpu_ns" in work:
        callback, timeout = work["callback_poll_cpu_ns"], work["timeout_cpu_ns"]
        other = count - work["with_callback"] - work["timeouts"]
        remaining = work["cpu_ns"] - callback - timeout
        if (remaining < 0 or (not other and remaining) or (not work["with_callback"] and callback)
                or (not work["timeouts"] and timeout)):
            raise ValueError("inconsistent intervening CPU split")
        if "callback_poll_ns" in work:
            callbacks_ns, timeouts_ns = work["callback_poll_ns"], work["timeout_ns"]
            other_ns = elapsed - callbacks_ns - timeouts_ns
            if (callback > callbacks_ns or timeout > timeouts_ns or remaining > other_ns
                    or work["before_callback_ns"] > callbacks_ns or not other and other_ns
                    or not work["with_callback"] and callbacks_ns or not work["timeouts"] and timeouts_ns):
                raise ValueError("inconsistent intervening elapsed split")
            if "callback_wait_ns" in work:
                # Callback hook pairs end at first process, other pairs at
                # the post-poll reading. Do not allow time from a later phase.
                if (not count or any(work[k] >= 2**32 - 1 for k in POLL_SPA_KEYS)
                        or work["callback_before_wait_ns"] + work["callback_wait_ns"] > work["before_callback_ns"]
                        or work["timeout_before_wait_ns"] + work["timeout_wait_ns"] > timeouts_ns
                        or work["other_before_wait_ns"] + work["other_wait_ns"] > other_ns):
                    raise ValueError("inconsistent intervening SPA split")


def earlier_polls(poll):
    """Keep an earlier callback poll distinct from a timeout or another return."""
    work = poll.get("intervening_work")
    if work is None:
        return None
    validate_intervening_work(poll)
    if "callback_poll_ns" not in work:
        return None
    counts = dict(callback=work["with_callback"], timeout=work["timeouts"])
    walls = dict(callback=work["callback_poll_ns"], timeout=work["timeout_ns"])
    costs = dict(callback=work["callback_poll_cpu_ns"], timeout=work["timeout_cpu_ns"])
    counts["other"] = poll["intervening_polls"] - sum(counts.values())
    walls["other"] = poll["intervening_ns"] - sum(walls.values())
    costs["other"] = work["cpu_ns"] - sum(costs.values())
    result = {}
    for kind, count in counts.items():
        if not count:
            continue
        row = dict(count=count, wall_ns=walls[kind], cpu_ns=costs[kind])
        if kind == "other":
            # EINTR is a subset of the unclassified returns. The elapsed
            # split is only for the group, not for each individual return.
            row["interrupted"] = work.get("interrupted")
        if "callback_wait_ns" in work:
            before, wait = work[kind + "_before_wait_ns"], work[kind + "_wait_ns"]
            row.update(before_ns=before, wait_ns=wait, after_ns=walls[kind] - before - wait)
        result[kind] = row
    return result


def poll_wall_parts(poll):
    """Split time after dispatch up to the next dequeue, without counting CPU time twice."""
    before, until = poll["before_final_poll_ns"], poll["until_dequeue_ns"]
    parts = {}
    intervening = poll.get("intervening_ns")
    if intervening is None:
        parts["before_final_poll"] = before
    else:
        if not poll["intervening_polls"] and intervening:
            raise ValueError("duration without intervening polls")
        parts.update(intervening=intervening, between_polls=before - intervening)

    first = poll.get("until_first_process_ns")
    delay = poll.get("input_after_first_ns")
    if first is None:
        if delay is not None or "spa_phases" in poll:
            raise ValueError("poll details without first callback")
        parts["final_poll"] = until
    else:
        if "spa_phases" in poll:
            phases = poll["spa_phases"]
            for stage in ("before", "wait", "after"):
                parts[stage] = phases[stage]["wall_ns"]
                cpu = phases[stage]["cpu_ns"]
                if cpu is not None and not 0 <= cpu <= parts[stage]:
                    raise ValueError("invalid phase CPU")
            if parts["before"] + parts["wait"] + parts["after"] != first:
                raise ValueError("poll phases disagree with callback")
        else:
            parts["before_callback"] = first
        if delay is None:
            parts["callback_to_dequeue"] = until - first
        else:
            parts.update(first_to_input=delay, input_to_dequeue=until - first - delay)
    if any(type(x) is not int or x < 0 for x in parts.values()):
        raise ValueError("invalid poll interval")
    return parts


def cycle_reference_ns(cycle):
    """Reproduce the CLI's rounded 48 kHz monotonic reference locally."""
    return (cycle * 1_000_000_000 + 24_000) // 48_000


def first_callback_bounds(end, poll):
    """Monotonic bounds for the first input callback of this iteration."""
    reference = cycle_reference_ns(end)
    low, high = poll["callback_cycle_ns"]
    return reference + low, reference + high


def wait_position(first, last, wait, request):
    # Half-open hook interval. Keep clock uncertainty at both boundaries.
    phase = ("before" if last < 0 else "after" if first >= wait else
             "inside" if 0 <= first and last < wait else "uncertain")
    relation = None
    if request is not None:
        limit = request * 1_000_000
        relation = "before" if last < limit else "at_or_after" if first >= limit else "uncertain"
    return dict(from_wait_start_ns=[first, last], phase=phase, relative_to_request=relation)


def dispatch_scheduler(detail, name):
    return dispatch_with_bounds(detail, name)[0]


def dispatch_with_bounds(detail, name):
    """Return scheduler counters and their bounds relative to the previous return."""
    if detail == "unavailable":
        return None, None
    match = re.fullmatch(
        r"prior producer (\d{1,20}) ns, next return (\d{1,20}) ns, next dispatch (\d{1,20}) ns, (elapsed .*)", detail)
    if not match:
        raise ValueError("invalid delivery scheduler interval")
    prior, returned, dispatched = map(int, match.group(1, 2, 3))
    if not prior <= returned <= dispatched < 2**64:
        raise ValueError("inconsistent delivery scheduler bounds")
    return scheduler_delta(match[4], name, prior, returned, dispatched), (prior, returned, dispatched)


def scheduler_reading(line, name):
    """Parse relative counters without inferring any unobserved dispatch bounds."""
    if line == "unavailable":
        return None
    match = re.fullmatch(
        r"elapsed ([0-9]{1,20}) ns, CPU ([0-9]{1,20}) ns, "
        r"runnable wait ([0-9]{1,20}) ns, timeslices ([0-9]{1,20})", line)
    if not match:
        raise ValueError(f"invalid {name} dispatch timing")
    elapsed, runtime, wait, timeslices = map(int, match.groups())
    # Shared batches have one reading. Accounting can lag the wall clock,
    # so never estimate sleeping time by subtracting the two counters.
    if not elapsed or max(elapsed, runtime, wait, timeslices) >= 2**64:
        raise ValueError(f"inconsistent {name} dispatch timing")
    return dict(elapsed_ns=elapsed, runtime_ns=runtime, runnable_wait_ns=wait, timeslices=timeslices)


def scheduler_delta(line, name, prior_producer, next_return, next_dispatch):
    value = scheduler_reading(line, name)
    if value is not None and (not next_return - prior_producer <= value["elapsed_ns"] <= next_dispatch
                              or next_dispatch == prior_producer):
        raise ValueError(f"inconsistent {name} dispatch timing")
    return value


def gap_successors(output, name, report, trace, buffers):
    """Check one signed edge immediately after each retained forward gap."""
    if not re.search(r"^(system|microphone) gap successor", output, re.M):
        return
    lines = [line for line in output.splitlines() if line.startswith(f"{name} gap successor")]
    if len(lines) != 1 + len(trace) or lines[0] != f"{name} gap successors: {len(trace)} intervals":
        raise ValueError(f"incomplete {name} gap successors")
    sizes = report.get("packet_sizes", dict(minimum=1, maximum=9600))
    for i, line in enumerate(lines[1:]):
        native = buffers[i]["native"]
        prefix = f"{name} gap successor: {i} "
        if native["packet"] + 1 == report["input_packets"]:
            if line != prefix + "unavailable":
                raise ValueError(f"unexpected {name} successor after final packet")
            native["successor"] = None
            continue
        row = re.fullmatch(re.escape(prefix) + r"after ([0-9]{1,20}) frames offset (-?[0-9]{1,20}), "
                           r"cycle (-?[0-9]{1,20}), driver (unknown|[0-9]{1,20})", line)
        if not row:
            raise ValueError(f"invalid {name} gap successor")
        frames, offset, cycle = map(int, row.group(1, 2, 3))
        driver = None if row[4] == "unknown" else int(row[4])
        if (not sizes["minimum"] <= frames <= sizes["maximum"] or abs(offset + frames) >= 2**64
                or not 0 <= trace[i][1] + cycle < 2**64
                or (driver is not None and driver >= 2**64)):
            raise ValueError(f"invalid {name} successor range")
        following = buffers[i+1] if i+1 < len(trace) else None
        if following and following["native"]["packet"] == native["packet"] + 1:
            other = following["native"]
            expected = following["previous_frames"], trace[i+1][2], other["cycle_step"], other["driver_step"]
            if trace[i][1] != trace[i+1][0] or (frames, offset, cycle, driver) != expected:
                raise ValueError(f"conflicting consecutive {name} gaps")
        elif offset > 96 and (following or report["timestamp_gaps"] == len(trace)):
            raise ValueError(f"unreported {name} successor gap")
        native["successor"] = dict(frames=frames, timestamp_offset=offset, cycle_step=cycle,
                                   driver_step=driver, net_timestamp_offset=trace[i][2] + offset)


def post_gap_packets(output, name, buffers):
    """The scheduler pair starts at the first delivery after the missing PCM."""
    if not re.search(r"^(system|microphone) post-gap ", output, re.M):
        return
    lines = [line for line in output.splitlines() if line.startswith(f"{name} post-gap ")]
    if len(lines) != 1 + len(buffers) or lines[0] != f"{name} post-gap packets: {len(buffers)} intervals":
        raise ValueError("incomplete post-gap packet trace")
    decisions = {}
    extended = any(", successor clock " in line for line in lines)
    for i, (line, buffer) in enumerate(zip(lines[1:], buffers, strict=True)):
        native = buffer["native"]
        prefix = f"{name} post-gap packet: {i} packet {native['packet']} clock "
        row = re.fullmatch(re.escape(prefix) + r"(accepted|rejected|unknown), (.*)", line)
        if not row or "successor" not in native:
            raise ValueError("invalid post-gap packet")
        packet, detail = native["packet"], row[2]
        post = native["post_gap"] = dict(clock=row[1])
        if extended:
            edge = re.fullmatch(r"successor clock (accepted|rejected|unknown|unavailable), (.*)", detail)
            if not edge or (edge[1] == "unavailable") != (native["successor"] is None):
                raise ValueError("invalid successor clock")
            if decisions.get(packet, row[1]) != row[1]:
                raise ValueError("conflicting successor clock")
            decisions[packet + 1] = post["successor_clock"] = edge[1]
            detail = edge[2]
        measured = dispatch_scheduler(detail, name)
        if measured is not None and not native["successor"]:
            raise ValueError("post-gap scheduler without successor")
        post["scheduler"] = measured
