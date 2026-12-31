"""Locate post-gap callbacks on the connected Lite worker sampling clock."""
import re

from pipewire_cycles import first_callback_bounds, native_poll_timing


def locate_time(samples, low, high):
    """Both clock bounds must fit inside one half-open schedstat interval."""
    for j, (left, right) in enumerate(zip(samples, samples[1:])):
        if left[1] <= low and high < right[0]:
            return j
    return None


def mix_margin(index, position, read, late):
    """The target belongs to the video slot fetching this 480-frame block."""
    packet = r"(accepted|rejected) \[\d+, \d+, \d+\]"
    status = re.fullmatch(rf"{index} packet \d+ (?:unavailable|prior {packet}, next {packet}, "
                          r"dispatch interval -?\d+ ns)", late)
    if not status:
        raise ValueError("invalid post-gap acceptance")
    result = dict(accepted=None if status[2] is None else status[2] == "accepted")
    if read == f"{index} unobserved":
        return result
    match = re.fullmatch(rf"{index} block (-?\d+) due (-?\d+) ns, read (\d+) ns from delivery", read)
    if not match:
        raise ValueError("invalid post-gap mix timing")
    first, due, observed = map(int, match.groups())
    if first < 0 or first % 480 or not first <= position < first+480:
        raise ValueError("wrong post-gap mixer block")
    return dict(result, block=first, due_ns=due, read_ns=observed)


def gap_callbacks(part, samples, name, spans, *, route=None, interrupted=True):
    """Keep raw input gaps separate from what was missing at the mixer."""
    if interrupted:
        _, report = part.split("Interrupted deliveries: ")
    else:
        if "Interrupted deliveries: " in part:
            raise ValueError("unexpected interrupted delivery report")
        report = part

    def rows(label):
        return re.findall(rf"^{name} gap {label}: (.*)$", report, re.M)

    header, = rows("trace")
    match = re.fullmatch(r"(\d+) intervals, (\d+) omitted", header)
    if not match:
        raise ValueError("invalid raw gap header")
    count, omitted = map(int, match.groups())
    if count != min(64, count + omitted):
        raise ValueError("invalid raw gap coverage")
    columns = [rows(k) for k in ("cycles", "position", "buffer", "handoff", "poll")]
    if any(len(c) != count for c in columns):
        raise ValueError("incomplete raw gap trace")
    reads, late = rows("mix"), rows("late")
    if reads and (len(reads) != count or len(late) != count):
        raise ValueError("incomplete post-gap timing")
    result = []
    for i, (cycles, position, buffer, handoff, poll) in enumerate(zip(*columns)):
        cycle = re.fullmatch(r"(\d+) to (\d+), missing (\d+) input frames", cycles)
        pos = re.fullmatch(rf"{i} starts (-?\d+) for (\d+) frames", position)
        hold = re.fullmatch(rf"{i} prior (\d+) frames held \d+ ns, next dequeue (\d+) ns after return", buffer)
        transfer = re.fullmatch(rf"{i} prior producer (\d+) ns consumer \d+ ns, "
                                r"next held (\d+) ns producer (\d+) ns consumer (\d+) ns", handoff)
        if not (cycle and pos and hold and transfer and cycle[3] == pos[2] and int(pos[2]) > 96):
            raise ValueError("inconsistent raw gap pair")
        start, length = map(int, pos.groups())
        prior, held, producer, consumer = map(int, transfer.groups())
        timing = native_poll_timing(f"{name} gap poll: {poll}", name, i, int(hold[2])-prior,
                                    previous_frames=int(hold[1]))
        stop = start + length
        overlap = sum(max(0, min(b, stop)-max(a, start)) for a, b in spans)
        item = dict(start=start, frames=length, overlap=overlap, callback=None, delivery=None)
        if route is not None:
            item["route"] = route.gap(name, int(cycle[1]), int(cycle[2]))
        if reads:
            item["mix"] = mix_margin(i, stop, reads[i], late[i])
        result.append(item)
        if not timing or timing.get("input_after_first_ns") is None:
            continue
        # The first process in a native poll may have served the other input.
        bounds = first_callback_bounds(int(cycle[2]), timing)
        low, high = (t + timing["input_after_first_ns"] for t in bounds)
        lag = timing["input_to_dequeue_ns"] + held + producer + consumer
        item.update(callback=locate_time(samples, low, high),
                    delivery=locate_time(samples, low+lag, high+lag),
                    callback_ns=[low-samples[0][1], high-samples[0][1]], delivery_lag_ns=lag)
    return dict(omitted=omitted, gaps=result)
