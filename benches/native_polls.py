"""Connect each capture worker interval to the poll which delivered the next packet."""
from native_capture import count
from pipewire_cycles import earlier_polls, native_poll_timing, poll_wall_parts


def collect_polls(text, name, edges, buffers, handoffs, *, include_earlier):
    lines = [line for line in text.splitlines() if line.startswith(f"{name} gap poll:")]
    results = []
    for i, (edge, buf, send, line) in enumerate(zip(edges, buffers, handoffs, lines, strict=True)):
        if (buf is None or send is None or buf["frames"] != edge["prior_frames"]
                or max(*buf.values(), *send.values()) >= 2**64):
            raise ValueError("inconsistent poll boundaries")
        # In a batch the worker can dequeue both packets before publishing either.
        elapsed = buf["after"] - send["producer"]
        poll = native_poll_timing(line, name, i, elapsed, previous_frames=buf["frames"])
        if poll is None:
            results.append((None, None))
            continue
        work = poll.get("intervening_work")
        sample = {k: poll.get(k) for k in ("intervening_polls", "intervening_ns", "before_final_poll_ns",
                                          "until_dequeue_ns", "until_first_process_ns", "input_after_first_ns")}
        sample.update(after_return_ns=buf["after"], producer_ns=send["producer"],
                      counts=None if work is None else {k: work[k] for k in ("with_callback", "timeouts", "interrupted")})
        if "callback_cycle_ns" in poll:
            sample["callback_cycle_ns"] = poll["callback_cycle_ns"]
        if "spa_phases" in poll:
            sample["spa_phases"] = poll["spa_phases"]
        # Preserve the archive format of the dispatch-only captures.
        earlier = earlier_polls(poll) if include_earlier else None
        if earlier and "callback" in earlier:
            earlier["callback"]["before_first_ns"] = work["before_callback_ns"]
            # One entry per callback-bearing iteration, including peer-only
            # work. Missing route observations cannot identify a local skip.
            if "route_callbacks" in poll:
                earlier["callback"]["routes"] = poll["route_callbacks"]
                if "last_route_index" in poll:
                    earlier["callback"]["last_route"] = dict(index=poll["last_route_index"],
                                                              lead_ns=poll["last_route_lead_ns"])
        results.append((sample, earlier))
    return results


def valid(value):
    return count(value) and value < 2**64


def partition(poll):
    """Validate archived intervals independently of the live text parser."""
    if poll is None:
        return None
    main = ("after_return_ns", "producer_ns", "intervening_polls", "before_final_poll_ns", "until_dequeue_ns")
    optional = ("intervening_ns", "until_first_process_ns", "input_after_first_ns")
    if type(poll) is not dict or set(poll) - {"spa_phases", "callback_cycle_ns"} != {*main, *optional, "counts"}:
        raise ValueError("incomplete poll data")
    if any(not valid(poll[k]) for k in main) or any(poll[k] is not None and not valid(poll[k]) for k in optional):
        raise ValueError("invalid poll timing")
    if "callback_cycle_ns" in poll:
        bounds = poll["callback_cycle_ns"]
        if (poll["until_first_process_ns"] is None or type(bounds) is not list or len(bounds) != 2
                or any(type(x) is not int for x in bounds) or not -(2**63) <= bounds[0] <= bounds[1] < 2**63):
            raise ValueError("invalid callback reference")
    n, counts = poll["intervening_polls"], poll["counts"]
    if counts is not None and (poll["intervening_ns"] is None or type(counts) is not dict
                               or set(counts) != {"with_callback", "timeouts", "interrupted"}
                               or not all(map(valid, counts.values())) or sum(counts.values()) > n):
        raise ValueError("invalid intervening poll counts")
    if "spa_phases" in poll:
        spa = poll["spa_phases"]
        if (type(spa) is not dict or set(spa) != {"before", "wait", "after"}
                or any(type(pair) is not dict or set(pair) != {"wall_ns", "cpu_ns"}
                       or not valid(pair["wall_ns"]) or pair["wall_ns"] >= 2**32
                       or pair["cpu_ns"] is not None and not valid(pair["cpu_ns"]) for pair in spa.values())):
            raise ValueError("invalid poll phases")
    parts = poll_wall_parts(poll)
    if sum(parts.values()) != poll["after_return_ns"] - poll["producer_ns"] or (not n and poll["intervening_ns"] != 0):
        raise ValueError("inconsistent poll duration")
    return parts
