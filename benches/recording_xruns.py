"""Join a short saved Linux dual-input trace and a pw-profiler -J capture offline."""
import argparse
import json
from pathlib import Path
import re

from audio_gaps import mix_losses, shared_gap, shared_trace
from mix_buckets import RATE, loss_buckets, loss_windows, per_second_rows
from pipewire_cycles import follower_state, ticks
from probe_drivers import unsigned
from probe_pressure import counter_timeline
from stall_profile import local_edges
from pulse_pairs import MAX_TRACE_SECONDS, pulse_excursion, pulse_report, pulse_trace, pulse_windows
from worker_trace_pair import NODES


def profile_cycles(records, *, nodes=NODES):
    """Parse the profiler stream once, ending a cycle at each info or clock."""
    identity = {}
    current = None
    ended = False
    for item in records:
        if ended:
            raise ValueError("unexpected records after profiler terminator")
        if item == {}:
            ended = True
            continue
        if not isinstance(item, dict) or "type" not in item:
            raise ValueError("invalid profiler record")
        kind = item["type"]
        if kind in ("info", "clock") and current is not None:
            yield clock, current
            current = None
        if kind == "clock":
            clock = unsigned(item, "id")
            current = dict(stamp=unsigned(item, "nsec"), duration=unsigned(item, "duration"),
                           rate=item.get("rate"), inputs={}, followers={}, driver=None)
        elif kind == "driver":
            if current is None or current["driver"] is not None:
                raise ValueError("missing clock or duplicate driver")
            current["driver"] = unsigned(item, "id")
            signal = item.get("signal")
            if (current["driver"] == clock and item.get("status") == "finished"
                    and type(signal) is int and 0 < signal < 2**64):
                current["driver_signal"] = signal
                awake, finish = item.get("awake"), item.get("finish")
                if type(awake) is int and type(finish) is int and signal <= awake <= finish < 2**64:
                    current["driver_awake"] = awake
        elif kind == "follower" and item.get("name") in nodes:
            node = item["name"]
            if current is None or node in current["inputs"]:
                raise ValueError("missing clock or duplicate capture stream")
            key = (clock, unsigned(item, "id"))
            if identity.setdefault(node, key) != key:
                raise ValueError("capture stream or driver changed")
            current["inputs"][node] = unsigned(item, "xrun_count")
            current["followers"][node] = item
    if current is not None:
        yield clock, current
    if len({entry[1] for entry in identity.values()}) != len(nodes):
        raise ValueError("expected distinct profiler nodes")


class DriverTickBreak(ValueError):
    """Adjacent observed driver timestamps fail the 48 kHz ordering check."""

    def __init__(self, before, after):
        super().__init__("repeated or reversed driver clock")
        self.before = before
        self.after = after
        self.tick_step = ticks(after) - ticks(before)


def profiles(records):
    """Keep the two named capture streams, allowing independent audio clocks."""
    if not isinstance(records, list):
        raise ValueError("expected a profiler array")
    clocks = {}
    sources = {}
    for clock, cycle in profile_cycles(records):
        clocks.setdefault(clock, []).append(cycle)
        for node in cycle["inputs"]:
            sources[node] = clock
    result = {}
    for node, clock in sources.items():
        rows = clocks[clock]
        visible = [i for i, c in enumerate(rows) if node in c["inputs"]]
        if len(visible) < 2:
            raise ValueError("insufficient capture samples")
        selected = rows[visible[0]:visible[-1]+1]
        if any(c["driver"] != clock or not c["duration"] or c["rate"] != "1/48000" for c in selected):
            raise ValueError("missing driver or unsupported audio clock")
        for a, b in zip(selected, selected[1:]):
            if ticks(b["stamp"]) <= ticks(a["stamp"]):
                raise DriverTickBreak(a["stamp"], b["stamp"])
        result[node] = selected
    return result


def follower_observation(cycle, prior, node, previous):
    item = cycle["followers"].get(node)
    status = item.get("status") if item else None
    timed = status in ("triggered", "finished")
    signal = unsigned(item, "signal") if timed else 0
    state = follower_state(item) if item else "absent"
    sample = dict(state=state, finished=status == "finished" if timed else None,
                  signal_ns=None, signal_state="unknown", signal_in_cycle_ns=None,
                  wake_ns=None, work_ns=None)
    if not signal or not cycle["stamp"]:
        return sample
    offset = sample["signal_ns"] = signal - cycle["stamp"]
    if signal <= previous:
        sample["signal_state"] = "repeated" if signal == previous else "reversed"
        return sample
    if offset < 0:
        # The profiler can publish a follower from the previous cycle.
        # Require both observed bounds and the previous actual quantum.
        # Never move the counter change to the signal's cycle.
        sample["signal_state"] = "early"
        if prior is None:
            return sample
        offset = signal - prior["stamp"]
        if (node not in prior["followers"] or not prior["stamp"] or offset < 0
                or ticks(cycle["stamp"]) - ticks(prior["stamp"]) != prior["duration"]
                or offset * 48000 >= prior["duration"] * 1_000_000_000):
            return sample
        sample["signal_state"] = "previous"
    elif offset * 48000 >= cycle["duration"] * 1_000_000_000:
        sample["signal_state"] = "late"
        return sample
    else:
        sample["signal_state"] = "current"
    sample["signal_in_cycle_ns"] = offset
    if state in ("ordered", "finish_before_wake"):
        sample["wake_ns"] = item["awake"] - signal
    if state == "ordered" and status == "finished":
        sample["work_ns"] = item["finish"] - item["awake"]
    return sample


def wake_stats(observations, wakes):
    """Nearest-rank percentiles over qualified wakes only, including measured zeros."""
    wakes.sort()
    n = len(wakes)
    return dict(observations=observations, measured=n,
                p50_ns=wakes[(n-1)//2] if n else None,
                p95_ns=wakes[(95*n-1)//100] if n else None,
                peak_ns=wakes[-1] if n else None)


def observe_wake(cycle, prior, node, latest):
    """Qualify one observation without resetting history at a summary boundary."""
    sample = follower_observation(cycle, prior, node, latest)
    # A late signal may recur as an apparently current one in the next row.
    if sample["signal_ns"] is not None:
        latest = max(latest, cycle["stamp"] + sample["signal_ns"])
    group = "unpaired"
    if prior:
        a, b = prior["inputs"].get(node), cycle["inputs"].get(node)
        if (a is not None and b is not None
                and ticks(cycle["stamp"]) - ticks(prior["stamp"]) == prior["duration"]):
            group = "rise" if b > a else "flat"
    return sample, group, latest


def follower_report(cycles, node, changes):
    """Summarize every cycle but retain individual samples only around counter rises."""
    selected = {i for c in changes for i in (c["start"]-1, c["start"], c["end"], c["end"]+1)}
    samples = []
    counts = dict(flat=0, rise=0, unpaired=0)
    wakes = {key: [] for key in counts}
    latest = 0
    for i, cycle in enumerate(cycles):
        sample, group, latest = observe_wake(cycle, cycles[i-1] if i else None, node, latest)
        if i in selected:
            sample["cycle"] = i
            samples.append(sample)
        counts[group] += 1
        if sample["wake_ns"] is not None:
            wakes[group].append(sample["wake_ns"])
    return samples, {key: wake_stats(count, wakes[key]) for key, count in counts.items()}


def pulse_loss_report(text, total, inputs, losses, both, peak):
    """Use the original pulse verifier before summarizing any marker offsets."""
    prefixes = [key for key in ("Pulse second", "Rejected pulse second")
                if re.search(rf"^{key}", text, re.M)]
    paired = re.search(r"^(Input pulses|Pulse pair|Pulse mix age)", text, re.M)
    if not prefixes and not paired:
        return None
    seconds = (total + RATE - 1) // RATE
    if len(prefixes) != 1 or seconds > MAX_TRACE_SECONDS:
        raise ValueError("missing, mixed or oversized pulse traces")
    rejected = prefixes[0] == "Rejected pulse second"
    result = dict(requested_seconds=seconds, mixed_frames=total, both_missing=both, longest_shared_gap=peak)
    checked = {}
    for name, track in inputs.items():
        result[name] = dict(track, mix_losses=losses[name])
        checked[name] = losses[name]["complete"]
    summary = dict(trace="rejected" if rejected else "regular", seconds=seconds, positions_checked=checked)
    if paired:
        if rejected:
            raise ValueError("rejected calibration cannot contain paired markers")
        result["pulses"] = pulse_report(text, seconds, total)
        verified = pulse_trace(text, result)
        buckets = verified["missing_by_second"]
        summary["calibration"] = result["pulses"]
        summary["excursion"] = pulse_excursion(result["pulses"], verified)
        summary["windows"] = pulse_windows(verified, total)
    else:
        rows, shared = per_second_rows(text, prefixes[0], seconds, markers=rejected)
        if rejected:
            rows = [(left, right) for left, _, right, _ in rows]
        buckets = loss_buckets(result, rows, shared)
        summary["windows"] = list(loss_windows(buckets, total))
    checked["both"] = "both" in buckets[0] and all(checked.values())
    return summary


def mixer_report(text, tracks):
    """Join only mixer-confirmed losses to raw jumps. Work per boundary, never per frame."""
    names = ("system", "microphone")
    if not re.search(r"^(system|microphone) mix (?:loss|range)", text, re.M):
        return None, None
    inputs = {}
    total = None
    for name in names:
        rows = re.findall(rf"^{name}: (\d+)/(\d+) aligned frames, missing (\d+)(?:,|$)", text, re.M)
        if len(rows) != 1:
            raise ValueError(f"expected one {name} mix report")
        received, size, missing = map(int, rows[0])
        if not size or received + missing != size or total not in (None, size):
            raise ValueError("inconsistent mix length")
        total = size
        inputs[name] = dict(missing=missing)
    totals = re.findall(r"^Both inputs missing: (\d+) stereo frames$", text, re.M)
    if len(totals) != 1:
        raise ValueError("expected shared mix total")
    both = int(totals[0])
    left, right = (inputs[name]["missing"] for name in names)
    if both > min(left, right) or left + right - both > total:
        raise ValueError("impossible mix intersection")
    peak = shared_gap(text, both, total)
    common = shared_trace(text, both, total, peak)
    losses = mix_losses(text, inputs, both, total, check_longest=False, shared=peak, allow_unclassified=True)
    summary = dict(system_only=left-both, microphone_only=right-both, shared=both, ranges=None)
    if pulse := pulse_loss_report(text, total, inputs, losses, both, peak):
        summary["pulse_loss"] = pulse
    if not all(losses[name]["complete"] for name in names):
        return total, summary

    # Cut at changes in actual coverage, packet visibility or possible gap owners.
    # Independent drivers have different cycle origins. Use mixer positions only.
    cuts = set()
    pending = {}
    for name in names:
        spans = losses[name]["spans"]
        pending[name] = iter(spans)
        # A later clock reset could put an omitted jump anywhere on the
        # mix timeline, invalidating even apparently unique earlier matches.
        jumps = [] if tracks[name].get("omitted_gaps") else tracks[name]["gaps"]
        for part in spans + jumps:
            cuts.update((part["start"], part["start"] + part["frames"]))
    current = {name: next(pending[name], None) for name in names}
    ranges = []
    shared = []
    bounds = sorted(cuts)
    for start, end in zip(bounds, bounds[1:]):
        part = {}
        for name in names:
            span = current[name]
            if span and start >= span["start"] + span["frames"]:
                span = current[name] = next(pending[name], None)
            if not span or start < span["start"]:
                continue
            if tracks[name].get("omitted_gaps"):
                part[name] = dict(packet=span["status"], gaps=None)
                continue
            owners = [i for i, gap in enumerate(tracks[name]["gaps"])
                      if gap["start"] <= start < gap["start"] + gap["frames"]]
            part[name] = dict(packet=span["status"], gaps=owners)
        if part:
            ranges.append(dict(start=start, frames=end-start, **part))
        if len(part) == 2:
            if shared and shared[-1]["start"] + shared[-1]["frames"] == start:
                shared[-1]["frames"] += end-start
            else:
                shared.append(dict(start=start, frames=end-start))
    if common:
        n = len(common["intervals"])
        if shared[:n] != common["intervals"] or len(shared)-n != common["omitted"]:
            raise ValueError("shared loss positions disagree")
    summary["ranges"] = ranges
    return total, summary


def gap_history(text, name, *, allow_prefix=False):
    headers = re.findall(rf"^{name} gap trace: (.*)$", text, re.M)
    if len(headers) != 1 or not (m := re.fullmatch(r"(\d{1,2}) intervals, (\d{1,20}) omitted", headers[0])):
        raise ValueError("expected one gap trace for each input")
    size, omitted = map(int, m.groups())
    if size > 64 or (omitted and (not allow_prefix or size != 64)):
        raise ValueError("invalid or incomplete gap trace")
    totals = re.findall(rf"^{name} input: (.*)$", text, re.M)
    if totals or omitted:
        if len(totals) != 1 or not (t := re.match(r"(\d+) packets, forward gaps (\d+),", totals[0])):
            raise ValueError("expected one independent gap total")
        if int(t[2]) != size + omitted or int(t[2]) > int(t[1]):
            raise ValueError("inconsistent gap total")
    positions = re.findall(rf"^{name} gap positions: (.*)$", text, re.M)
    if (positions or omitted) and positions != [f"{size} from mix start"]:
        raise ValueError("inconsistent gap position count")
    pairs = re.findall(rf"^{name} gap cycles: (\d+) to (\d+), missing \d+ input frames$", text, re.M)
    if len(pairs) != size:
        raise ValueError("invalid trace length")
    return pairs, omitted


def gap_edges(text, name, counts, pairs):
    # Timestamp gaps are independent of mixer coverage. Never materialize a
    # per-frame set or infer missing mix frames from a timestamp jump.
    edges, _ = local_edges(text, name, len(pairs), counts, set(), limit=0)
    for edge, (before, after) in zip(edges, pairs, strict=True):
        del edge["shared"]
        a, b = int(before), int(after)
        edge["window"] = "matched" if a < b and a in counts and b in counts else "unmatched"
    return edges


def adjacent_delta(cycles, node, i):
    """Only a consecutive pair of visible follower samples can isolate one increment."""
    if i <= 0:
        return None
    # The windowed reader retains a sparse mapping of return neighbourhoods.
    try:
        old, new = cycles[i-1], cycles[i]
    except (IndexError, KeyError):
        return None
    if (node not in old["inputs"] or node not in new["inputs"]
            or ticks(new["stamp"]) - ticks(old["stamp"]) != old["duration"]):
        return None
    return new["inputs"][node] - old["inputs"][node]


def return_cycles(cycles, node, pairs, spans):
    """Read two edges per raw gap, keeping missing evidence distinct from zero."""
    bounds = [(int(a), int(b)) for a, b in pairs]

    def edge(i, expected):
        delta = adjacent_delta(cycles, node, i)
        if delta is None:
            return None
        # A second gap with an unobserved endpoint can still own this edge.
        stamp = ticks(cycles[i]["stamp"])
        owners = [k for k, (left, right) in enumerate(bounds) if left < stamp <= right]
        return delta if owners == expected else None

    rows = []
    for index, span in enumerate(spans):
        if span is None:
            rows.append(None)
            continue
        right = span[1]
        rows.append(dict(cycle=right, returning=edge(right, [index]), following=edge(right+1, [])))
    return rows


def report(text, records, *, allow_prefix=False):
    result = {}
    observed = profiles(records)
    for name, node in zip(("system", "microphone"), NODES, strict=True):
        cycles = observed[node]
        counts = {ticks(c["stamp"]): c["inputs"].get(node) for c in cycles}
        total = cycles[-1]["inputs"][node] - cycles[0]["inputs"][node]
        pairs, omitted = gap_history(text, name, allow_prefix=allow_prefix)
        edges = gap_edges(text, name, counts, pairs)
        timeline = counter_timeline(cycles, node, pairs, edges, total)
        samples, stats = follower_report(cycles, node, timeline["changes"])
        result[name] = dict(cycles=len(cycles), xruns=total, gaps=edges, counter_timeline=timeline,
                            return_cycles=None if omitted else return_cycles(cycles, node, pairs, timeline["spans"]),
                            follower_samples=samples, wake_stats=stats)
        if omitted:
            result[name]["omitted_gaps"] = omitted
    _, result["mix_loss"] = mixer_report(text, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("profiler", type=Path)
    args = parser.parse_args()
    try:
        if args.trace.stat().st_size > 8 << 20 or args.profiler.stat().st_size > 64 << 20:
            parser.error("use a shorter capture (8 MiB trace and 64 MiB profiler limits)")
        result = report(args.trace.read_text(encoding="utf-8"),
                        json.loads(args.profiler.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        parser.error("cannot read the trace or profiler JSON")
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
