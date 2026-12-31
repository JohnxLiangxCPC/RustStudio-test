"""Relative timing of PipeWire 1.4 Dummy-Driver graph recovery submissions."""

FOLLOWERS = ("pw-play", "test-output", "tone-mic", "ruststudio-system", "ruststudio-mic")
STATES = ("not-triggered", "triggered", "awake", "finished", "inactive", "unknown")


def relative(row, key, target):
    value = row[key]
    if type(value) is not int or value < 0:
        raise ValueError("invalid profiler timestamp")
    if value and abs(value-target) <= 10**9:
        return value-target
    return None


def snapshot(records, index, graph, target):
    """Only export known graph identities and fields current for that state."""
    result = {}
    for i in range(index+2, len(records)):
        row = records[i]
        if row.get("type") == "followerClock":
            continue
        if row.get("type") != "follower":
            break
        name = row["name"]
        if name not in FOLLOWERS:
            continue
        status = row["status"]
        if (name in result or status not in STATES or type(row["id"]) is not int
                or name not in graph or row["id"] != graph[name][0]):
            raise ValueError("invalid recovery follower")
        fields = result[name] = dict(status=status)
        # Pending nodes may still carry wake/finish values from a prior run.
        if status in ("triggered", "awake", "finished"):
            fields["signal_ns"] = relative(row, "signal", target)
        if status in ("awake", "finished"):
            fields["awake_ns"] = relative(row, "awake", target)
        if status == "finished":
            fields["finish_ns"] = relative(row, "finish", target)
    return result


def timeline(records, graph, timers, lower, upper, limit):
    """Use validated clock/driver blocks in profiler order, including singleton stamps."""
    following = dict(zip(timers, list(timers)[1:]))
    result = []
    prior = None
    for i, clock in enumerate(records):
        # pw-profiler -J terminates its array with an empty object.
        if clock.get("type") != "clock" or not lower <= clock["nsec"] <= upper:
            continue
        target, cycle = clock["nsec"], clock["cycle"]
        driver = records[i+1]
        if clock["flags"] & 2:
            if len(result) == limit:
                break
            event = dict(offset_ns=target-lower, status=driver["status"])
            result.append(event)
            if driver["status"] == "finished":
                # During forced completion process_node receives node_ready's
                # entry time as awake, and the old driver_start as signal.
                start, ready, finish = (relative(driver, key, target) for key in ("signal", "awake", "finish"))
                if None not in (start, ready, finish) and start <= ready <= finish:
                    event.update(start_ns=start, ready_ns=ready, finish_ns=finish)
                    if target in timers:
                        event["log_minus_start_ns"] = timers[target]-target-start
                    if target in following:
                        event["next_log_minus_finish_ns"] = timers[following[target]]-target-finish
                if prior is not None:
                    last = records[prior]
                    if (last["nsec"] == target and last["cycle"] == cycle and not last["flags"] & 2
                            and records[prior+1]["status"] == "triggered"):
                        event["before"] = snapshot(records, prior, graph, target)
        prior = i
    return result
