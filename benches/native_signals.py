"""Compare adjacent PipeWire signals to a packet's final event wait."""
from native_capture import count, period_for
from native_polls import partition
from pipewire_cycles import cycle_reference_ns, ticks, wait_position


def adjacent(cycles, samples, spans, affected):
    """Only store offsets from the same rounded reference used by the CLI."""
    def one(left, reference):
        right = left + 1
        if left < 0 or right >= len(samples) or samples[right][1] == "unpaired":
            return None
        # The next snapshot may describe the preceding cycle. Keep the
        # observation index, and never choose between two distinct signals.
        a, b = cycles[left]["stamp"], cycles[right]["stamp"]
        candidates = []
        for i, state in ((left, "current"), (right, "previous")):
            sample = samples[i][0]
            if sample["signal_state"] != state:
                continue
            signal = cycles[i]["stamp"] + sample["signal_ns"]
            if a <= signal < b:
                candidates.append(dict(observed=i, start_ns=a-reference, end_ns=b-reference,
                                       signal_ns=signal-reference, wake_ns=sample["wake_ns"]))
        return candidates[0] if len(candidates) == 1 else None

    result = []
    for gap in sorted(affected):
        _, end = spans[gap]
        reference = cycle_reference_ns(ticks(cycles[end]["stamp"]))
        result.append(dict(gap=gap, returned=end, preceding=one(end-1, reference),
                           returning=one(end, reference)))
    return result


def compare(signal, cycle, returned, period, poll):
    if signal is None:
        return None
    if type(signal) is not dict or set(signal) != {"observed", "start_ns", "end_ns", "signal_ns", "wake_ns"}:
        raise ValueError("invalid signal fields")
    i, wake = signal["observed"], signal["wake_ns"]
    a, b, at = (signal[k] for k in ("start_ns", "end_ns", "signal_ns"))
    # Each rounded 48 kHz stamp can differ by half a tick, plus 0.5 ns
    # when converting the returned packet's tick back to nanoseconds.
    if (not count(i) or i not in (cycle, cycle+1)
            or not all(type(v) is int for v in (a, b, at)) or not a <= at < b
            or any(abs(v*48000 - (j-returned)*period*10**9) > 500_024_000
                   for v, j in ((a, cycle), (b, cycle+1)))
            or (at-a)*48000 >= period*10**9
            or wake is not None and (not count(wake) or wake >= 2**64)):
        raise ValueError("invalid signal interval")
    result = dict(cycle=cycle, observed=i, phase=None, exit_minus_signal_ns=None, wake_ns=wake)
    if poll is None or "spa_phases" not in poll or "callback_cycle_ns" not in poll:
        return result
    phases = poll["spa_phases"]
    wait, after = (phases[k]["wall_ns"] for k in ("wait", "after"))
    low, high = [bound - after - at for bound in poll["callback_cycle_ns"]]
    phase = wait_position(wait-high, wait-low, wait, None)["phase"]
    result.update(phase=phase, exit_minus_signal_ns=[low, high])
    return result


def signal_summary(row, name):
    track = row["cycles"][name]
    gaps = sorted({r["index"] for r in row["capture"][name] if r["status"] == "unique" and r["aligned"] is True})
    results = []
    for gap, pair in zip(gaps, track["signals"], strict=True):
        if (type(pair) is not dict or set(pair) != {"gap", "returned", "preceding", "returning"}
                or not count(pair["gap"]) or gap != pair["gap"] or gap >= len(row["dispatch"][name])):
            raise ValueError("inconsistent signal gap")
        end = pair["returned"]
        if not count(end) or not 0 < end < track["cycles"]:
            raise ValueError("invalid return index")
        poll = row["dispatch"][name][gap]["poll"]
        partition(poll)
        result = dict(gap=gap, returned=end)
        for label, cycle in (("preceding", end-1), ("returning", end)):
            item = result[label] = compare(pair[label], cycle, end, period_for(row, name), poll)
            if item is not None and cycle+1 >= track["cycles"]:
                raise ValueError("missing closing cycle")
        if (pair["preceding"] and pair["returning"]
                and (pair["preceding"]["end_ns"] != pair["returning"]["start_ns"]
                     or pair["preceding"]["observed"] >= pair["returning"]["observed"])):
            raise ValueError("inconsistent adjacent snapshots")
        for event in track["events"]:
            if event.get("gap") != gap:
                continue
            i = event["end"]
            if (event["relation"] == "following" and i != end+1 or event["relation"] == "inside" and i > end):
                raise ValueError("xrun outside signal span")
            for key in ("preceding", "returning"):
                item = result[key]
                if item is not None and item["observed"] == i:
                    state = "current" if item["cycle"] == i else "previous"
                    if event["signal"] != state or event["wake_ns"] != item["wake_ns"]:
                        raise ValueError("xrun and signal observations disagree")
        results.append(result)
    return results
