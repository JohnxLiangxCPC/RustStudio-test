"""Count PipeWire follower increments at and after each timestamp gap exactly once."""
import argparse
from collections import Counter
import json
from pathlib import Path

from capture_slice_report import check_counts, compare, measure, recording_conditions
from full_hd_repeat_report import audit
from full_hd_one_packet_report import worker_coverage


PHASES = ("before", "entry", "worker", "exit", "after")
TRACKS = ("system", "microphone")


def number(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a nonnegative integer")
    return value


def partition(track):
    """Use a driver's cycle indices, not the mix position, to identify a transition."""
    parts = track["xrun_intervals"]
    totals = Counter()
    for phase in PHASES:
        data = parts[phase]
        if number(data["unpaired"]) > number(data["xruns"]):
            raise ValueError("unpaired increments exceed observed increments")
        totals["profile"] += data["xruns"]
        totals["unpaired"] += data["unpaired"]
    if (totals["profile"] != number(track["xruns"])
            or parts["worker"]["xruns"] != number(track["worker_xruns"])):
        raise ValueError("xrun totals disagree")
    totals["worker"] = track["worker_xruns"]
    spans = {}
    for i, gap in enumerate(track["gaps"]):
        if "returning" in gap or "before" in gap:
            left, right = number(gap["before"]), number(gap["returning"])
            if left >= right:
                raise ValueError("invalid driver span")
            spans[i] = left, right

    # A sparse record crossing a missed observation gives no unique edge.
    rises = {}
    last = count = unknown = 0
    for rise in track["rises"]:
        a, b, delta = (number(rise[k]) for k in ("first", "last", "delta"))
        if a < last or b <= a or not delta:
            raise ValueError("overlapping or empty counter change")
        last = b
        count += delta
        if "gaps" not in rise:
            unknown += delta
            continue
        owners = [i for i, (left, right) in spans.items() if left < b <= right]
        if b != a+1 or rise["gaps"] != owners:
            raise ValueError("counter ownership disagrees with gaps")
        rises[b] = delta
    if count != totals["profile"] or unknown != totals["unpaired"]:
        raise ValueError("incomplete counter history")

    used = set()
    for index, gap in enumerate(track["gaps"]):
        window = gap.get("return_window")
        if window is None:
            totals["incomplete"] += 1
            continue
        if index not in spans or not gap["aligned"]:
            raise ValueError("unverified return span")
        left, right = spans[index]
        if gap["xrun_delta"] is not None:
            bounded = sum(r["delta"] for r in track["rises"] if left <= r["first"] and r["last"] <= right)
            if bounded != number(gap["xrun_delta"]):
                raise ValueError("gap counter disagrees with transition history")
        observed = []
        for offset, label in enumerate(("returning", "following")):
            edge = window[label]
            if edge is None:
                continue
            cycle = right + offset
            owners = [i for i, (start, end) in spans.items() if start < cycle <= end]
            if cycle in used or owners != ([] if offset else [index]):
                raise ValueError("ambiguous return transition")
            used.add(cycle)
            delta = number(edge["delta"])
            if (delta != rises.get(cycle, 0) or type(edge["in_worker"]) is not bool
                    or any(r["first"] < cycle <= r["last"] for r in track["rises"] if "gaps" not in r)):
                raise ValueError("unverified counter transition")
            totals[label] += delta
            if edge["in_worker"]:
                totals["worker_"+label] += delta
            observed.append(delta)
        if len(observed) != 2:
            totals["incomplete"] += 1
        else:
            pattern = ("flat", "return_only", "next_only", "both")[(observed[0] > 0) + 2*(observed[1] > 0)]
            totals[pattern] += 1
            if right-left == 2 and gap["frames"] == gap["prior_frames"] == 128:
                totals["one_packet"] += 1
                totals["one_packet_both"] += int(pattern == "both")

    totals["other"] = count - unknown - totals["returning"] - totals["following"]
    totals["worker_other"] = (totals["worker"] - parts["worker"]["unpaired"]
                              - totals["worker_returning"] - totals["worker_following"])
    if not 0 <= totals["worker_other"] <= totals["other"]:
        raise ValueError("return transitions exceed their observation interval")
    totals["worker_unpaired"] = parts["worker"]["unpaired"]
    return {k: totals[k] for k in (
        "profile", "returning", "following", "unpaired", "other", "worker", "worker_returning",
        "worker_following", "worker_unpaired", "worker_other", "flat", "return_only", "next_only",
        "both", "incomplete", "one_packet", "one_packet_both")}


def signal_evidence(take):
    """Compare each runnable charge to the two notifications on its own route."""
    from full_hd_wake import signal_windows

    evidence = {}
    for event in signal_windows(take)["events"]:
        inputs = [event[n] for n in TRACKS]
        intervals = [r.get("input_spacing_ns") for r in inputs]
        inside = [r.get("inputs_inside") for r in inputs]
        differences = [r["wait_minus_input_spacing_ns"] for r in inputs]
        # A runnable charge spans the read, not just the final poll.
        # Report temporal placement independently from its magnitude.
        evidence[event["start"], event["frames"]] = dict(
            driver_ns=inputs[0]["spacing_ns"], input_ns=intervals,
            inside=inside, wait_minus_input_ns=differences,
            both_reached=None if None in differences or None in inside
            else all(inside) and min(differences) >= 0)
    return evidence


def joint_cycles(take):
    """Compare full shared mix gaps only when both clocks and driver edges agree."""
    from full_hd_empty_returns import double_events, waited_period

    tracks = take["cycles"]
    doubles = double_events(tracks)
    if doubles["double_clocks"] != take["double_clocks"]:
        raise ValueError("inconsistent double clock totals")
    double = {(e["start"], e["frames"]): e["clocks"] for e in doubles["events"]}

    def windows(name):
        track = tracks[name]
        count = end = 0
        owners = Counter()
        for loss in track["losses"]:
            size, start = number(loss["frames"]), number(loss["start"])
            if not size or start < end or start+size > 60*48000:
                raise ValueError("invalid mixer coverage")
            end, count = start+size, count+size
            if "gap" in loss:
                i = number(loss["gap"])
                gap = track["gaps"][i]
                if not gap["start"] <= start < end <= gap["start"]+gap["frames"]:
                    raise ValueError("loss outside its input gap")
                owners[i] += size
        if count != take["capture"][name]:
            raise ValueError("incomplete mixer coverage")
        selected = {}
        for i, gap in enumerate(track["gaps"]):
            key = gap["start"], gap["frames"]
            if gap["shared_frames"] != key[1] or (key[1] != 128 and key not in double):
                continue
            if key in selected or gap["prior_frames"] != 128 or owners[i] != key[1]:
                raise ValueError("ambiguous shared packet")
            selected[key] = gap
        return selected

    left, right = map(windows, TRACKS)
    signals = signal_evidence(take)
    singles = dict(matched=0, different=0, unverified=0)
    events = []
    for key in sorted(left.keys() & right.keys()):
        start, size = key
        pair = left[key], right[key]
        if size == 128:
            offsets = [g.get("driver_minus_raw_start") for g in pair]
            verified = all(type(x) is int and g.get("driver_minus_raw_end") == x
                           and g["driver_step"] == 256 for x, g in zip(offsets, pair))
            status = "unverified" if not verified else "matched" if offsets[0] == offsets[1] else "different"
            singles[status] += size
        else:
            status = double[key]
        if status != "matched":
            continue
        spans = [(g.get("before"), g.get("returning")) for g in pair]
        if (not all(g.get("aligned") for g in pair) or spans[0] != spans[1]
                or None in spans[0] or spans[0][1]-spans[0][0] != 1+size//128):
            continue
        wait = [waited_period(g) for g in pair]
        if any(g["dispatch"]["waited_period"] is not w for g, w in zip(pair, wait)):
            raise ValueError("inconsistent runnable wait")
        # Deltas describe the two inputs separately. Only partition() may
        # sum transitions. A missing edge is never a measured zero.
        def deltas(label):
            edges = [(g.get("return_window") or {}).get(label) for g in pair]
            return [e["delta"] if e is not None else None for e in edges]

        gaps = dict(zip(TRACKS, pair, strict=True))
        coverage = {k: worker_coverage(gaps, k) for k in ("returning", "following")}
        events.append(dict(start=start, frames=size, cycle=spans[0][1], waited_period=wait,
                           coverage=coverage,
                           gap=[g.get("xrun_delta") for g in pair],
                           returning=deltas("returning"), following=deltas("following")))
        if size == 128:
            events[-1]["signals"] = signals.get(key)
    if singles != take["packet_clocks"] or sum(singles.values())+sum(take["double_clocks"].values()) > take["capture"]["both"]:
        raise ValueError("inconsistent single clock totals")
    return events


def single_returns(take):
    """Bound a shared one-packet return without selecting a repeated driver timestamp."""
    from full_hd_empty_returns import counter_range

    data = take["discontinuity"]["unaligned"]
    tracks = take["packets"]

    def candidates(name):
        route = tracks[name]
        result = {}
        for i, gap in enumerate(route["gaps"]):
            if (gap["frames"] != 128 or gap["prior_frames"] != 128 or gap["shared_frames"] != 128
                    or gap["driver_step"] != 256):
                continue
            offset = gap.get("driver_minus_raw_start")
            if type(offset) is not int or gap.get("driver_minus_raw_end") != offset:
                continue
            start = number(gap["start"])
            losses = [s for s in route["losses"] if s.get("gap") == i]
            if len(losses) != 1 or (losses[0]["start"], losses[0]["frames"]) != (start, 128):
                continue
            if (start, offset) in result:
                raise ValueError("duplicate shared return")
            result[start, offset] = i
        return result

    def rejection(name, i, start, copies):
        history = take.get("rejections", {}).get(name)
        if history is None or history["omitted"]:
            return None
        rows = history["rows"]
        if (history["omitted_frames"] or
                sum(number(r["frames"]) for r in rows) != take["input_sizes"][name]["rejected_frames"]):
            raise ValueError("incomplete rejection totals")
        roles = {}
        for row in rows:
            for link in row["neighbors"]:
                if link["gap"] == i:
                    role = link["role"]
                    if role not in ("prior", "returning", "following") or role in roles:
                        raise ValueError("invalid rejection neighbor")
                    roles[role] = row
        if set(roles) != {"following"}:
            return False
        row = roles["following"]
        if row["start_step"] != 0 or row["frames"] != 128 or row["reasons"]:
            return False
        if row["start"] != start+128 or row["mix_overlap"]:
            raise ValueError("inconsistent rejected repeat position")
        if row["cycle_step"] != 0:
            return None
        if row["observations"] != copies:
            raise ValueError("inconsistent rejected repeat observations")
        return True

    left, right = map(candidates, TRACKS)
    result = []
    for start, offset in sorted(left.keys() & right.keys()):
        pair = dict(system=left[start, offset], microphone=right[start, offset])
        bounds = {n: data["gap_bounds"][n][i] for n, i in pair.items()}
        ranges = {n: counter_range(b) for n, b in bounds.items()}
        if None in ranges.values():
            continue
        observations = bounds["system"]["observations"]
        if observations != bounds["microphone"]["observations"]:
            raise ValueError("shared packet observation counts disagree")
        if observations not in ([1, 1], [1, 2]):
            continue
        row = dict(start=start, frames=128, observations=observations, gap_bounds=ranges,
                   rejected_followup={n: rejection(n, i, start, observations[1]) for n, i in pair.items()})
        if observations == [1, 2]:
            windows = [w for w in data["repeat_details"]
                       if any(i in w["partial"][n] for n, i in pair.items())]
            if len(windows) != 1:
                continue
            w, = windows
            if (w["unique"] is not True or w["omitted"] or w["span"] != 384 or w["position"] != 384
                    or any(w["partial"][n] != [i] or w["exact"][n] is not None for n, i in pair.items())
                    or [(s["clock"], s["position"], s["duration"]) for s in w["steps"]]
                    != [(256, 256, 128), (0, 0, 128), (128, 128, 128)]
                    or w["steps"][1]["elapsed_ns"] != 0):
                continue
            # The first two readings of the return share a timestamp. Monotonic
            # counters and a unique start identify their difference, not which
            # reading belongs to a particular delivered packet.
            deltas = {}
            for n, (lo, hi) in ranges.items():
                if hi > w["xruns"][n] or data["local"]["windows"][n][pair[n]] is not None:
                    raise ValueError("invalid repeated return bounds")
                deltas[n] = [lo, hi-lo, w["xruns"][n]-hi]
            row["observation_deltas"] = deltas
        result.append(row)
    if sum(row["frames"] for row in result) > take["capture"]["both"]:
        raise ValueError("single returns exceed shared losses")
    return result


def repeated_doubles(take):
    """Match both unique endpoints, never any individual repeated transition."""
    from full_hd_empty_returns import counter_range, double_events
    from full_hd_empty_schedule import repeat_poll

    data = take["discontinuity"]["unaligned"]
    tracks = take["packets"]
    selected = {(e["start"], e["frames"]) for e in double_events(tracks)["events"] if e["clocks"] == "matched"}
    rows = []
    seen = set()
    for window in data["repeat_details"]:
        if not window["unique"] or window["omitted"] or any(window["exact"][n] is None for n in TRACKS):
            continue
        pair = {}
        for n in TRACKS:
            i = number(window["exact"][n])
            gap = tracks[n]["gaps"][i]
            if window["partial"][n] or gap["driver_step"] != window["span"] or window["position"] != window["span"]:
                raise ValueError("ambiguous repeated-clock owner")
            pair[n] = gap
        keys = {(g["start"], g["frames"]) for g in pair.values()}
        if len(keys) != 1 or not keys <= selected:
            continue
        key, = keys
        if key in seen:
            raise ValueError("duplicate repeated double gap")
        seen.add(key)
        period = key[1]//2
        if window["span"] != period*3 or any(step["duration"] != period for step in window["steps"]):
            raise ValueError("unexpected double gap period")
        for n in TRACKS:
            i = window["exact"][n]
            delta = number(window["xruns"][n])
            bound = data["gap_bounds"][n][i]
            if (counter_range(bound) != [delta, delta] or bound["observations"] != [1, 1]
                    or (data.get("local") and data["local"]["windows"][n][i] is not None)):
                raise ValueError("repeated window disagrees with unique endpoint counters")
        rows.append(dict(start=key[0], frames=key[1], xruns=window["xruns"],
                         poll=repeat_poll(pair, window, period)))
    return rows


def cycle_controls(takes, *, player_trial=False):
    """Keep startup and post-start controls distinct. Never pool a failed clock."""
    if not takes:
        raise ValueError("no recordings")
    rows = []
    for i, take in enumerate(takes, 1):
        mode, _, media = recording_conditions(take, player_trial=player_trial)
        if (take.get("slice_cycles_only") is not True or take.get("gap_trace") is not True
                or take.get("profiler") is False or mode not in ("inherited", "native", "short", "100us")
                or {"paired_workers", "one_packet", "aac_cuts", "aac_losses", "driver_deadlines"}.intersection(take)):
            raise ValueError("expected isolated slices with only cycle profiling")
        sample = take["capture_schedule"]
        check_counts(sample)
        if (not 56_000_000_000 <= sample["inner_ns"] <= sample["outer_ns"] <= 58_000_000_000
                or not sample["slices"] or sample["cpu_ns"] > sample["outer_ns"]):
            raise ValueError("invalid capture counter interval")
        row = dict(take=i, mode=mode, missing=media["missing"], shared=media["shared"], schedule=sample)
        if take["stage"] == "profile":
            broken = take["discontinuity"]
            if "cycles" in take or "worker" in take or sample != broken["schedule"]:
                raise ValueError("inconsistent rejected profile")
            row.update(continuous_clock=False, step_ns=broken["clock_step_ns"])
            if "unaligned" in broken:
                # Count increments on the entire interval, never on a repeated edge.
                totals = broken["unaligned"]
                row["interval_xruns"] = {n: number(totals["xruns"][n]) for n in TRACKS}
                row["repeated_edges"] = number(totals["repeated_edges"])
                if "local" in totals and not totals.get("omitted_windows"):
                    row["repeats"] = audit(take)
                    row["double_windows"] = repeated_doubles(take)
                    row["single_returns"] = single_returns(take)
        elif (take["stage"] == "complete" and "discontinuity" not in take
              or take["stage"] == "cycles" and take.get("discontinuity", {}).get("scope") == "input_ticks"):
            worker = take["worker"]
            if (worker["periods"] != [dict(frames=128, cycles=worker["cycles"])]
                    or worker["period_changes"] or not number(worker["cycles"])
                    or worker["slices"] != sample["slices"] or worker["span_us"] != sample["inner_ns"]//1000
                    or any(worker[k+"_us"] != sample[k+"_ns"]//1000 for k in ("cpu", "wait"))):
                raise ValueError("inconsistent profiled worker interval")
            if take["stage"] == "cycles":
                broken = take["discontinuity"]
                delta, step = broken["clock_step_ns"], broken["tick_step"]
                if ("cycles" in take or "packets" not in take or type(broken["offset_ns"]) is not int
                        or type(step) is not int or step > 0 or type(delta) is not int
                        or abs(delta*48000-step*10**9) >= 10**9):
                    raise ValueError("inconsistent rejected driver tick")
                # Inner counters survive. The surrounding profile does not supply
                # a continuous driver timeline for either input.
                row.update(continuous_clock=False, step_ns=delta, tick_step=step,
                           offset_ns=broken["offset_ns"],
                           interval_xruns=dict(zip(TRACKS, map(number, worker["xruns"]), strict=True)))
                rows.append(row)
                continue
            counts = {n: partition(take["cycles"][n]) for n in TRACKS}
            if worker["xruns"] != [counts[n]["worker"] for n in TRACKS]:
                raise ValueError("inconsistent worker xrun counters")
            events = joint_cycles(take)
            row.update(continuous_clock=True, counters=counts, events=events,
                       other_shared=media["shared"]-sum(e["frames"] for e in events))
        else:
            raise ValueError("incomplete profile")
        rows.append(row)
    return rows


def post_start(takes):
    """Compare two externally changed slices. Never assign the first second to the new slice."""
    if len(takes) != 4:
        raise ValueError("expected four post-start recordings")
    rows = cycle_controls(takes)
    modes = [r["mode"] for r in rows]
    if modes != modes[::-1] or set(modes) != {"short", "100us"}:
        raise ValueError("expected balanced post-start controls")
    conditions = {recording_conditions(t)[1] for t in takes}
    if len(conditions) != 1:
        raise ValueError("post-start workloads changed")
    for row in rows:
        s = row["schedule"]
        # Round outwards. The reads straddle the true sampling interval.
        def rates(count, scale):
            value = count*scale*1000
            return [value//s["outer_ns"]/1000, -(-value//s["inner_ns"])/1000]

        row["rates"] = dict(cpu_ms_s=rates(s["cpu_ns"], 1000),
                            wait_ms_s=rates(s["wait_ns"], 1000) if s["wait_ns"] else None,
                            slices_s=rates(s["slices"], 10**9))
        if not row["continuous_clock"]:
            continue
        # For a single packet the skipped tick starts the returning edge.
        # For a double, that edge cannot establish the first tick's coverage.
        single = dict(inside=0, outside=0, unknown=0)
        for event in row["events"]:
            if event["frames"] == 128:
                single[event["coverage"]["returning"]] += 128
        row["single_return_frames"] = single
    return rows


def missing_intervals(losses, start, end):
    """Intersect mixer positions without counting one delivery as a second loss."""
    previous = 0
    intervals = []
    for loss in losses:
        left, size = number(loss["start"]), number(loss["frames"])
        if left < previous or not size:
            raise ValueError("invalid mixer loss order")
        previous = left + size
        first, last = max(start, left), min(end, previous)
        if first < last:
            intervals.append((first, last))
    return intervals


def read_bound(gap_start, unavailable):
    """Latest possible committed prefix in the isolated 1080p30 recorder.

    Each refresh happens between picture fills. A fill pulls entire 480
    frame blocks, including the unused tail. Every position before the
    read cursor is necessarily unavailable. The reverse need not hold.
    """
    if type(gap_start) is not int or type(unavailable) is not int or unavailable < 0:
        raise ValueError("invalid read bound")
    packet, step, block = 128, 1600, 480
    if gap_start < 0 or gap_start+2*packet > 1800*step or unavailable >= packet:
        return None
    # Even if all unavailability in the take were at this one return, the
    # cursor cannot pass its first possible readable sample.
    limit = gap_start+packet+unavailable
    pictures = (limit//block*block)//step
    cursor = (pictures*step+block-1)//block*block
    return dict(max_pictures=pictures, max_read_end=cursor,
                min_unread_gap=min(packet, max(0, gap_start+packet-cursor)))


def repeat_samples(take, name):
    """Recover delivery order separately from clock continuity and aggregate PCM."""
    from full_hd_empty_returns import counter_range, waited_period

    sizes = take["input_sizes"][name]
    history = take["rejections"][name]
    rows = history["rows"]
    if (history["omitted"] or history["omitted_frames"] or sizes["min_frames"] != 128
            or sizes["max_frames"] != 128 or number(sizes["rejected_frames"]) != 128*len(rows)):
        raise ValueError("expected complete fixed-size rejection history")
    continuous = take["stage"] == "complete"
    tracks = take["cycles" if continuous else "packets"]
    track = tracks[name]
    gaps = track["gaps"]
    bounds = take.get("discontinuity", {}).get("unaligned", {}).get("gap_bounds", {}).get(name)
    if bounds is not None and len(bounds) != len(gaps):
        raise ValueError("invalid gap bounds length")
    rejected = set()
    seen = set()
    events = []
    last = -1
    for row in rows:
        packet = number(row["packet"])
        if not last < packet < sizes["packets"] or row["frames"] != 128:
            raise ValueError("invalid rejected delivery order")
        last = packet
        rejected.add(packet)
        following = [number(link["gap"]) for link in row["neighbors"] if link["role"] == "following"]
        if not following:
            continue
        if len(following) != 1 or packet < 2 or following[0] in seen or following[0] >= len(gaps):
            raise ValueError("ambiguous following packet")
        i, = following
        seen.add(i)
        gap = gaps[i]
        end = gap["start"] + gap["frames"]
        if row["start"] - row["start_step"] != end:
            raise ValueError("following packet disagrees with return")
        if (row["start_step"] or row["reasons"] or gap["frames"] != 128 or gap["prior_frames"] != 128
                or packet-1 in rejected or packet-2 in rejected):
            continue
        # The missing packet and the rejected packet occupy adjacent ranges.
        # Use both mix timelines, including losses without a unique gap owner.
        peer = tracks["microphone" if name == "system" else "system"]
        own = missing_intervals(track["losses"], gap["start"], end)
        other = missing_intervals(peer["losses"], gap["start"], end)
        shared = sum(max(0, min(b, d)-max(a, c)) for a, b in own for c, d in other)
        only = sum(b-a for a, b in own) - shared
        overlap = sum(b-a for a, b in missing_intervals(track["losses"], end, end+128))
        if number(row["mix_overlap"]) != overlap:
            raise ValueError("invalid rejected repeat overlap")
        xruns = None
        if continuous and gap.get("aligned") and gap.get("xrun_delta") is not None:
            xruns = [number(gap["xrun_delta"])]*2
        elif bounds is not None:
            xruns = counter_range(bounds[i])
        events.append(dict(packet=packet, gap_start=gap["start"], mix_overlap=overlap,
                           gap_mix=dict(input_only=only, shared=shared),
                           gap_waited_period=waited_period(gap), gap_xruns=xruns))

    # A missing line may be an old recording. Even a complete packet history
    # cannot recover what was still in the mix buffer at rejection time.
    live = history.get("repeated_returns")
    positions = None
    if live is not None:
        if not events or any(number(live[k]) != len(events) for k in ("reported", "located", "upper")):
            raise ValueError("live repeat count disagrees with packet history")
        positions = live.get("positions")
        if positions is not None and (set(positions) != {"equal", "different", "unavailable"}
                                      or sum(map(number, positions.values())) != 128*len(events)):
            raise ValueError("inconsistent repeated sample totals")
    if positions is not None and take["capture"]["frames"] == 1800:
        for event in events:
            event["read_bound"] = read_bound(event["gap_start"], positions["unavailable"])
    result = dict(events=events, positions=positions)
    if live is not None and "windows" in live:
        from clock_rejections import check_windows
        check_windows(live["windows"], positions, len(events), sizes)
        result["windows"] = live["windows"]
    return result


def sample_controls(takes):
    rows = post_start(takes)
    for take, row in zip(takes, rows, strict=True):
        row["repeat_samples"] = {n: repeat_samples(take, n) for n in TRACKS}
    return rows


def individual(takes):
    """Report each original position without aggregating across a broken order."""
    if not takes:
        raise ValueError("no recordings")
    rows = []
    for i, take in enumerate(takes, 1):
        if take["stage"] == "profile":
            mode, _, media = recording_conditions(take)
            if take.get("gap_trace") is not True or take.get("profiler") is False:
                raise ValueError("expected a traced recording")
            detail = audit(take)
        else:
            mode, _, media = measure(take)
            detail = dict(continuous_clock=True, **{name: partition(take["cycles"][name]) for name in TRACKS})
        rows.append(dict(take=i, mode=mode, missing_frames=media["missing"], shared_frames=media["shared"],
                         **detail))
    return rows


def report(takes):
    comparison = compare(takes)
    results = {}
    for take in takes:
        mode = take["capture_slice"]["mode"]
        group = results.setdefault(mode, {name: Counter() for name in TRACKS})
        for name in TRACKS:
            group[name].update(partition(take["cycles"][name]))
    for mode, group in results.items():
        group["missing_frames"] = comparison[mode]["missing"]
        group["shared_frames"] = comparison[mode]["shared"]
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--repeat-samples", action="store_true",
                       help="check per-input rejected samples in balanced post-start controls")
    modes.add_argument("--post-start", action="store_true",
                       help="compare four balanced 100 and 500 us controls with checkpoint coverage")
    modes.add_argument("--cycle-controls", action="store_true",
                       help="check per-take xrun counters without continuous scheduler sampling")
    modes.add_argument("--per-take", action="store_true",
                        help="show separate observations including rejected repeat windows, without pooling")
    args = parser.parse_args()
    try:
        analyze = sample_controls if args.repeat_samples else post_start if args.post_start else (
            cycle_controls if args.cycle_controls else individual if args.per_take else report)
        print(json.dumps(analyze(json.loads(args.report.read_bytes())["takes"]), indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
