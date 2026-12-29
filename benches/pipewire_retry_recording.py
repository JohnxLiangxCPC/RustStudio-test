"""Record a test pattern and two tones across a real Linux CLI input retry."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess as sp
import signal
import shutil
import struct
import tempfile
import time
import wave

from recording_content import check_boundaries, check_timeline, decode_stereo_frames, joined_aac, probe
from probe_drivers import verify
from probe_relink import ROUTES, trace_intervals
from worker_trace_pair import NODES, PORTS, REMOTE, sample, stop, wait_for

HERE = Path(__file__).resolve().parent
VIDEO = HERE.parent / "backends/studio-platform/tests/fixtures/test-pattern.conf"
SECONDS = 5
FOLLOWER = dict(zip(("system", "microphone"), NODES, strict=True))


def inventory(folder, interrupted):
    names = {p.name for p in folder.iterdir() if p.is_file()}
    count = len(names) - int(interrupted)
    paths = [folder / f"{i:05d}.mp4" for i in range(1, count+1)]
    expected = {p.name for p in paths}
    if interrupted:
        expected.add(f"{count+1:05d}.partial.mp4")
    if not paths or expected != names or set(folder.iterdir()) != {folder / name for name in expected}:
        raise ValueError("unexpected interrupted or completed file inventory")
    return paths


def snapshot(folder):
    return {p.name: hashlib.sha256(p.read_bytes()).digest() for p in folder.iterdir()}


def capture_task(objects, graph):
    """Use the daemon's peer PID for the retry capture client only."""
    clients = {v["id"]: v["info"]["props"].get("pipewire.sec.pid")
               for v in objects if v["type"] == "PipeWire:Interface:Client"}
    owners = {}
    for v in objects:
        if v["type"] != "PipeWire:Interface:Node":
            continue
        props = v["info"]["props"]
        name = props["node.name"]
        if name in NODES:
            if (v["id"], props["object.serial"]) != graph[name]:
                raise ValueError("capture node changed during retry")
            owners[name] = clients[props["client.id"]]
    pid, = {owners[name] for name in NODES}
    if type(pid) is not int or pid <= 0:
        raise ValueError("missing recording PID")
    task, = [t for t in Path(f"/proc/{pid}/task").iterdir()
             if (t / "comm").read_bytes().strip() == b"pipewire-audio"]
    return task / "schedstat"


def worker_intervals(points):
    phases = []
    for (a, b, x), (c, d, y) in zip(points, points[1:]):
        delta = [j-i for i, j in zip(x, y, strict=True)]
        if not a <= b < c <= d or len(delta) != 3 or min(delta) < 0:
            raise ValueError("invalid worker interval")
        phases.append([c-b, *delta])
    return phases


def retry_phases(points, split):
    """Partition the same worker counters. Keep the two sample read durations separate."""
    if len(split) != 2:
        raise ValueError("need two intermediate worker samples")
    samples = [points[1], *split, points[2]]
    labels = ("disconnect", "hold", "restore")
    phases = worker_intervals(samples)
    reads = [b-a for a, b, _ in split]
    if sum(x[0] for x in phases) + sum(reads) != points[2][0] - points[1][1]:
        raise ValueError("inconsistent worker measurement")
    bounds = {k: (a[1], b[0]) for k, a, b in zip(labels, samples[:-1], samples[1:], strict=True)}
    return bounds, dict(worker=dict(zip(labels, phases, strict=True)), read_ns=reads)


def phase_counters(ticks, node, bounds):
    """Assign a counter change only when both observations fit a single phase."""
    result = {}
    for phase, (start, end) in bounds.items():
        inside = [t for t in ticks if start <= t["stamp"] <= end]
        counts = [t["inputs"][node] for t in inside if node in t["inputs"]]
        result[phase] = dict(visible=len(counts), absent=len(inside)-len(counts),
                             xruns=counts[-1]-counts[0] if len(counts) >= 2 else None)
    total = ticks[-1]["inputs"][node] - ticks[0]["inputs"][node]
    result["unassigned_xruns"] = total - sum(p["xruns"] or 0 for p in result.values())
    return result


def route_window(records, graph, ticks, source, first_ns, active):
    """Compare the later ACTIVE receipt to the first packet on the exact shared driver."""
    from pipewire_cycles import follower_state, ticks as frame, unsigned

    offset = max(active[side]["from_cycles_ns"]["first"] for side in ("FL", "FR"))
    receipt = first_ns + offset
    # Include the clock just before receipt for context. If the packet
    # preceded receipt, retain only its cycle and make that order explicit.
    anchor, = [i for i, tick in enumerate(ticks) if tick["stamp"] == first_ns]
    left = anchor
    while left and ticks[left]["stamp"] >= receipt:
        left -= 1
    if offset <= 0 and ticks[left]["stamp"] >= receipt:
        raise ValueError("missing cycle before active receipt")
    window = ticks[left:anchor+1]
    if left != anchor:
        match_cycles(ticks, frame(window[0]["stamp"]), frame(first_ns), source)
    nodes = {"capture": FOLLOWER[source]}
    if source == "system":
        nodes.update(player="pw-play", monitor="test-output")
    else:
        nodes.update(mic="tone-mic")
    expected = {t["stamp"]: t for t in window}
    observed = {}
    current = None
    for item in records:
        kind = item.get("type")
        if kind == "info":
            current = None
        elif kind == "clock":
            stamp = item["nsec"]
            current = None
            if stamp in expected and item["id"] == expected[stamp]["clock"]:
                if stamp in observed:
                    raise ValueError("duplicate route clock")
                current = observed[stamp] = {}
        elif current is not None and kind == "follower" and item["name"] in nodes.values():
            name = item["name"]
            if name in current or unsigned(item, "id") != graph[name][0]:
                raise ValueError("ambiguous route follower")
            state = follower_state(item)
            wait = item["awake"]-item["signal"] if state == "ordered" else None
            current[name] = (state, wait, unsigned(item, "xrun_count"))
    if observed.keys() != expected.keys():
        raise ValueError("incomplete route clock trace")
    report = dict(relative_ns=[stamp-receipt for stamp in expected],
                  period_frames=[t["duration"] for t in window])
    for role, name in nodes.items():
        values = [observed[stamp].get(name, ("absent", None, None)) for stamp in expected]
        states, waits, counts = zip(*values)
        deltas = [None if a is None or b is None else b-a for a, b in zip(counts, counts[1:])]
        if any(d is not None and d < 0 for d in deltas):
            raise ValueError("route counter reset")
        if role == "capture" and any(t["inputs"].get(name) != n
                                     for t, n in zip(window, counts, strict=True)):
            raise ValueError("capture disagrees with route trace")
        report[role] = dict(states=list(states), wait_ns=list(waits), xrun_steps=deltas)
    return report


def continuous_audio(text, take, cycles):
    """Join mixer loss to captured timestamps on a single recording timeline."""
    from lite_shutdown import refresh_report
    from probe_pressure import joint_loss, pressure_edges, trace_limits
    from stall_profile import shared_frames

    if trace_limits(text, take["mix_frames"]):
        raise ValueError("incomplete continuous recording trace")
    mixed = shared_frames(text, take["mix_frames"])
    if len(mixed) != take["both"] or take["system"] + take["microphone"] - len(mixed) > take["mix_frames"]:
        raise ValueError("continuous recording loss disagrees with mix duration")
    totals, outcomes = refresh_report(text)
    links, result = {}, {}
    # A video slot fetches either three or four blocks at 30 fps, one or
    # two at 60 fps. The previous slot may still have a buffered suffix.
    bound = 1920 if take["fps"] == 30 else 960
    for name in ROUTES:
        jumps, = re.findall(rf"^{name} input: \d+ packets, forward gaps (\d+),", text, re.M)
        header, = re.findall(rf"^{name} gap trace: (.*)$", text, re.M)
        if header != f"{jumps} intervals, 0 omitted" or int(jumps) > 64:
            raise ValueError("incomplete recording input trace")
        counts, = re.findall(rf"^{name} missing frames: expired (\d+), holes (\d+), underrun (\d+)$",
                             text, re.M)
        if sum(map(int, counts)) != take[name] or len(mixed) > take[name]:
            raise ValueError("continuous recording loss disagrees with input totals")
        track = result[name] = dict(zip(("expired", "holes", "underrun"), map(int, counts)))
        track["jumps"] = int(jumps)
        track["edges"], track["shared"] = pressure_edges(text, name, track, cycles[name], mixed, links=links)
        if refresh := totals.get(name):
            if (name not in outcomes or refresh["attempts"] > take["retry_frames"]
                    or refresh["pending"] > take["mix_frames"]
                    or refresh["covered"] > bound * refresh["extended"]
                    or refresh["pending"] - refresh["covered"] > take[name]
                    or any(q["pending"] > bound*q["attempts"] for q in outcomes[name].values())):
                raise ValueError("refresh exceeds video slot or input loss")
            track["refresh"] = dict(**refresh, outcomes=outcomes[name])
    result["shared_scheduling"] = joint_loss(mixed, links)
    return result


def check_recording_waits(text, shared, exclusive, edges):
    """Verify the CLI's interval summary independently, one missing frame at a time."""
    from collections import Counter
    from probe_pressure import locate_gap

    lines = [line for line in text.splitlines() if "capture wait overlap" in line]
    expected = []
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        for kind, positions in (("single-input", exclusive[name]), ("shared", shared)):
            if not positions:
                continue
            counts = Counter()
            for pos in positions:
                match = locate_gap(edges[name], pos)
                key = match["status"]
                if key == "unique":
                    key = match["waited_period"] if match["prior_frames"] else None
                counts[key] += 1
            expected.append(f"{label} capture wait overlap for {len(positions)} {kind} missing frames. "
                            f"At least one packet period {counts[True]}, shorter {counts[False]}, "
                            f"unmeasured {counts[None]}, ambiguous timestamp gap {counts['ambiguous']}, "
                            f"no timestamp gap {counts['unmatched']}.")
    if lines != expected:
        raise ValueError("incorrect recording wait overlap summary")
    return len(lines)


def unilateral_losses(text, take, shared, edges, *, check_waits=False):
    """Separate either input's actual mixer misses from coincident raw timestamp jumps."""
    from audio_gaps import mix_losses
    from probe_pressure import locate_gap
    from recording_content import SHORT

    length = take["mix_frames"]
    totals = {name: dict(missing=take[name]) for name in ROUTES}
    traces = mix_losses(text, totals, take["both"], length, check_longest=False)
    if not traces or not all(traces[name]["complete"] for name in ROUTES):
        raise ValueError("need complete per-input mix loss traces")
    missing = {name: {pos for span in traces[name]["spans"]
                      for pos in range(span["start"], span["start"] + span["frames"])}
               for name in ROUTES}
    if (missing["system"] & missing["microphone"] != shared or len(shared) != take["both"]
            or any(len(missing[name]) != take[name] for name in ROUTES)):
        raise ValueError("shared and per-input mix loss positions disagree")

    exclusive = {name: positions - shared for name, positions in missing.items()}
    windows = []
    for w in take["standalone"]["weak_positions"]:
        start = w["start"]
        block = range(start, start + SHORT)
        if w["shared_frames"] != len(shared.intersection(block)):
            raise ValueError("weak window disagrees with shared mix loss")
        overlap = {name: len(positions.intersection(block)) for name, positions in exclusive.items()}
        if any(overlap.values()) or not w["shared_frames"]:
            windows.append(dict(start=start, shared=w["shared_frames"], **overlap,
                                independent=w["independent"], continuous=w["continuous"]))

    result = dict(windows=windows)
    if check_waits:
        result["wait_reports"] = check_recording_waits(text, shared, exclusive, edges)
    for name, positions in exclusive.items():
        # Clocks can restart. Split even a continuous loss at every raw edge
        # so a partial or overlapping jump never claims the entire interval.
        raw = edges[name]
        cuts = {p for edge in raw for p in (edge["start"], edge["start"] + edge["frames"])}
        runs = []
        for pos in sorted(positions):
            if runs and pos not in cuts and pos == runs[-1]["start"] + runs[-1]["frames"]:
                runs[-1]["frames"] += 1
                continue
            match = locate_gap(raw, pos)
            if match["status"] == "unique":
                edge = raw[match["index"]]
                match.update(window=edge["window"], aligned=edge.get("aligned"))
            runs.append(dict(start=pos, frames=1, gap=match))
        result[name] = runs
    return result


def recording_window(text, result, records, graph, points, start, end, shared, *, take=None):
    """Expand the driver window while keeping schedstat limited to its actual samples."""
    from probe_pressure import extended_pressure

    if not start <= points[0][0] < points[-1][1] <= end:
        raise ValueError("driver window does not contain recording samples")
    inner = result["continuous"]
    edges = {}
    outer = extended_pressure(text, inner, records, start, end, graph, shared, edge_output=edges)
    if take is not None:
        outer["unilateral"] = unilateral_losses(text, take, shared, edges, check_waits=True)
    for name in ROUTES:
        profile = outer["profiles"][name]
        if profile["xruns"] < sum(result[name]["xruns"]) or profile["cycles"] < result[name]["cycles"]:
            raise ValueError("missing recording cycles or xrun increments")
    if outer["shared_scheduling"]["paired"] < inner["shared_scheduling"]["paired"]:
        raise ValueError("lost previously paired recording gaps")
    return outer


def capture_priority(task, nice, *, apply=False):
    """Change only the identified worker on this trial's disposable PipeWire server."""
    tid = int(task.parent.name)
    if (nice not in (0, 19) or tid == int(task.parents[2].name)
            or (task.parent / "comm").read_bytes().strip() != b"pipewire-audio"
            or os.sched_getscheduler(tid) != os.SCHED_OTHER):
        raise ValueError("unexpected capture worker")
    if apply:
        if os.getpriority(os.PRIO_PROCESS, tid) != 0:
            raise ValueError("unexpected initial capture priority")
        if nice:
            os.setpriority(os.PRIO_PROCESS, tid, nice)
    if os.getpriority(os.PRIO_PROCESS, tid) != nice:
        raise ValueError("unexpected recording priority")


def recording_pressure(attempt):
    """Use the same two blocks as the pulse probe, without changing the recorder's driver."""
    from probe_pressure import cases
    trials = cases()
    if not 1 <= attempt <= len(trials):
        raise ValueError("invalid recording pressure trial")
    return {k: trials[attempt-1][k] for k in ("attempt", "mode", "worker_nice")}


def pressure_placement(task, load, *, apply=False):
    """Pin only the verified audio worker. Leave the recorder's own encoder unrestricted."""
    (capture, external), progress, encoder = load
    tid = int(task.parent.name)
    allowed = os.sched_getaffinity(0)
    if (not {capture, external} <= allowed or os.sched_getaffinity(int(task.parents[2].name)) != allowed
            or tid == int(task.parents[2].name) or (task.parent / "comm").read_bytes().strip() != b"pipewire-audio"):
        raise ValueError("unexpected recording CPU set or worker")
    if apply:
        if os.sched_getaffinity(tid) != allowed:
            raise ValueError("capture already pinned")
        os.sched_setaffinity(tid, {capture})
    if os.sched_getaffinity(tid) != {capture}:
        raise ValueError("capture placement changed")
    if encoder is None:
        if progress is not None:
            raise ValueError("unexpected encoder progress")
        return
    threads = list((Path("/proc") / str(encoder.pid) / "task").iterdir())
    if (encoder.poll() is not None or not threads or
            any(os.sched_getaffinity(int(t.name)) != {external} for t in threads)):
        raise ValueError("external encoder placement changed")


def schedule(records, graph, points, relink, *, traced=None, cut="microphone", clients=None, split=None,
             link_events=None, continuous=None, single_take=None):
    """Use observed counter edges bracketing the commands, including absent cycles."""
    if len(points) != 4:
        raise ValueError("need four worker samples")
    phases = worker_intervals(points)
    lower, upper = points[0][1], points[-1][0]
    begin, end = points[1][1], points[2][0]
    options = dict(separate="shared")
    if relink:
        options["switch"] = True  # The disconnected follower may leave the graph.
    cycles = verify(records, lower, upper, graph, options)
    result = dict(worker=phases)
    if split is not None:
        bounds, result["phases"] = retry_phases(points, split)
    for key, name in FOLLOWER.items():
        ticks = cycles[key]
        observed = [i for i, tick in enumerate(ticks) if name in tick["inputs"]]
        before = max(i for i in observed if ticks[i]["stamp"] <= begin)
        after = min(i for i in observed if ticks[i]["stamp"] >= end)
        if observed[0] != 0 or observed[-1] != len(ticks)-1:
            raise ValueError("incomplete observation endpoints")
        absent = [i for i, tick in enumerate(ticks) if name not in tick["inputs"]]
        if absent and (not relink or cut not in (key, "both") or
                       any(not before < i < after for i in absent)):
            raise ValueError("unexpected follower absence")
        counts = [ticks[i]["inputs"][name] for i in (0, before, after, -1)]
        result[key] = dict(xruns=[b-a for a, b in zip(counts, counts[1:])],
                           cycles=len(ticks), absent=len(absent),
                           absent_frames=sum(ticks[i]["duration"] for i in absent),
                           bracket_ns=ticks[after]["stamp"]-ticks[before]["stamp"],
                           quanta=options["drivers"][key]["quanta"],
                           irregular=options["drivers"][key]["other_steps"])
        if split is not None:
            result["phases"][key] = phase_counters(ticks[before:after+1], name, bounds)
    if continuous is not None:
        if relink or traced is not None:
            raise ValueError("continuous recording cannot include a route cut")
        result["continuous"] = continuous_audio(*continuous, cycles)
    if traced is not None:
        text, raw = traced
        if cut == "both":
            result["pairs"] = {k: packet_pair(text, raw[k], cycles[k], records, k,
                                               clients=clients[k] if clients else None) for k in ROUTES}
        else:
            result["pair"] = packet_pair(text, raw, cycles[cut], records, cut,
                                         clients=clients[cut] if clients else None)
    if single_take is not None:
        if not relink or traced is None or cut not in ROUTES:
            raise ValueError("expected one traced input interruption")
        from stall_profile import shared_frames
        text, _ = traced
        tracks = continuous_audio(text, single_take, cycles)
        edges = {name: tracks[name]["edges"] for name in ROUTES}
        shared = shared_frames(text, single_take["mix_frames"])
        result["unilateral"] = unilateral_losses(text, single_take, shared, edges, check_waits=True)
        # Only a single jump makes the widest gap the sole possible match.
        if len(edges[cut]) == 1 and sum(map(len, edges.values())) == 1:
            result["channel_advice"] = check_channel_advice(text, cut, result["pair"]["payload"])
            result["prior_advice"] = check_channel_advice(text, cut, result["pair"]["prior"], before=True)
    if link_events is not None:
        log, initial, final, before_cut = link_events
        pairs = result["pairs"]
        result["active"] = active_offsets(log, initial, final, clients, pairs, before_cut)
        for name, pair in pairs.items():
            offsets = pair["ports"]["offsets_ns"]
            first, = {clients[name][side][0]-offsets[side][0] for side in ("FL", "FR")}
            pair["route"] = route_window(records, graph, cycles[name], name, first, result["active"][name])
    return result


def input_gap(text, gap, source="microphone"):
    """Compare the widest raw gap and longest mix gap on this take only."""
    offset, = re.findall(rf"^{source} gap offsets: widest input (-?\d+),", text, re.M)
    values, = re.findall(rf"^{source} widest graph gap: length (\d+) driver (unknown|\d+) "
                         r"cycle (-?\d+) timestamp (\d+)$", text, re.M)
    prior, driver, cycle, stamp = values
    count, = re.findall(rf"^{source} input: \d+ packets, forward gaps (\d+), widest (\d+) frames,", text, re.M)
    start = int(offset)
    frames = int(stamp) - int(prior)
    if not int(prior) or frames <= 0 or not int(count[0]) or frames != int(count[1]):
        raise ValueError(f"inconsistent raw {source} gap")
    overlap = max(0, min(start + frames, gap["start"] + gap["length"]) - max(start, gap["start"]))
    return dict(start=start, frames=frames, overlap=overlap, prior=int(prior), count=int(count[0]),
                driver=None if driver == "unknown" else int(driver), cycle=int(cycle), timestamp=int(stamp))


def match_cycles(ticks, before, after, source="microphone"):
    """Keep only relative positions, including visible cycles without a delivered packet."""
    stamps = [(t["stamp"] * 48000 + 500_000_000) // 1_000_000_000 for t in ticks]
    if len(set(stamps)) != len(stamps) or before >= after or before not in stamps or after not in stamps:
        raise ValueError("missing or ambiguous packet clock")
    left, right = stamps.index(before), stamps.index(after)
    if (left >= right or any(stamps[i+1]-stamps[i] != ticks[i]["duration"] or ticks[i]["duration"] <= 0
                             for i in range(left, right))):
        raise ValueError("incomplete packet clock interval")
    node = FOLLOWER[source]
    visible = [node in t["inputs"] for t in ticks]
    outside = sum(not on and not left < i < right for i, on in enumerate(visible))
    a, b = (ticks[i]["inputs"].get(node) for i in (left, right))
    return dict(interior=right-left-1, visible=[i-left for i in range(left+1, right) if visible[i]],
                absent_frames=sum(ticks[i]["duration"] for i in range(left+1, right) if not visible[i]),
                outside=outside, endpoints=[visible[left], visible[right]],
                xruns=None if a is None or b is None else b-a)


def native_span(text, index, raw, source="microphone"):
    """Only declarations on the first packet after the gap describe skipped audio."""
    from pipewire_cycles import empty_span, packet_reasons

    line, = re.findall(rf"^{source} gap native: {index} packet (\d+) driver (unknown|\d+), "
                       r"available (\d+) to (\d+), discontinuity (true|false) to (true|false), "
                       r"reasons ([a-z_+]+) to ([a-z_+]+), empty ([a-z0-9 -]+)$", text, re.M)
    packet, step, left, right, marked_a, marked_b, a, b, neutral = line
    if int(packet) == 0 or (None if step == "unknown" else int(step)) != raw["driver"]:
        raise ValueError(f"incorrect native {source} boundary")
    reasons = [packet_reasons(a, marked_a == "true"), packet_reasons(b, marked_b == "true")]
    return dict(available=[int(left), int(right)], reasons=reasons,
                empty=empty_span(neutral, reasons[1], raw["prior"], raw["frames"]))


def one_sided_run(rows, first, total, ticks, source):
    """Follow the same silent channel up to the next two-sided raw delivery."""
    from pipewire_cycles import ticks as frame

    observed = {frame(t["stamp"]) for t in ticks}
    mask = rows[first]["mask"]
    start = rows[first]["start"]
    end = start
    first_cycle = rows[first]["cycle"]
    sequence = first
    previous = None
    while sequence in rows:
        current = rows[sequence]
        cycle = current["cycle"]
        if cycle not in observed:
            raise ValueError("missing one-sided packet cycle")
        if current["mask"] != mask or mask not in (1, 2) or current["start"] != end:
            raise ValueError("changed silent channel or discontinuous return")
        if previous is not None and current["previous"] != f"{previous} offset 0":
            raise ValueError("wrong preceding return cycle")
        following = re.fullmatch(r"(\d+) offset 0", current["next"])
        if not following or sequence+1 >= total:
            raise ValueError("no contiguous successor for silent channel")
        successor = int(following[1])
        if successor <= cycle or (sequence+1 in rows and rows[sequence+1]["cycle"] != successor):
            raise ValueError("wrong following return cycle")
        end += current["frames"]
        previous = cycle
        sequence += 1
    # Full retention and a recorded successor establish that the next
    # delivery had no all-zero side. Its tone level is measured separately.
    interval = match_cycles(ticks, first_cycle, successor, source)
    return dict(packets=sequence-first, frames=end-start, cycle_frames=successor-first_cycle,
                last_cycle_frames=previous-first_cycle,
                xruns=interval["xruns"], absent_frames=interval["absent_frames"])


def pre_gain_span(text, source, packet, frames):
    """Join by delivery number. A shorter accepted prefix cannot explain the full raw interval."""
    rows = re.findall(rf"^{source} zero read: packet {packet} (.*)$", text, re.M)
    if not rows:
        return None
    line, = rows
    counts = re.fullmatch(r"pre-gain zeros neither (\d+), left (\d+), right (\d+), both (\d+), "
                          r"missing (\d+), unchecked (\d+)", line)
    if not counts:
        raise ValueError("invalid pre-gain observation")
    result = dict(zip(("neither", "left", "right", "both", "missing", "unchecked"),
                      map(int, counts.groups()), strict=True))
    total = sum(result.values())
    if total > frames or total == 0:
        raise ValueError("invalid pre-gain observation length")
    return result if total == frames else None


def zero_packets(text, source):
    """Require complete delivery order before inferring a nonzero channel."""
    retained, = re.findall(rf"^{source} zero packets: (\d+) retained, 0 omitted$", text, re.M)
    positions = re.findall(rf"^{source} zero packet: (.*)$", text, re.M)
    cycles = re.findall(rf"^{source} zero cycles: (.*)$", text, re.M)
    if len(positions) != int(retained) or len(cycles) != len(positions):
        raise ValueError("incomplete zero-channel trace")
    rows = {}
    previous = -1
    for i, (position, clock) in enumerate(zip(positions, cycles, strict=True)):
        row = re.fullmatch(rf"{i} starts (-?\d+) for ([1-9]\d*) frames, channels ([123])"
                           r"(?:, clock (accepted|rejected))?", position)
        cycle = re.fullmatch(rf"{i} packet (\d+) cycle (\d+), previous (none|\d+ offset -?\d+), "
                             r"next (none|\d+ offset -?\d+)", clock)
        if not row or not cycle or int(cycle[1]) <= previous:
            raise ValueError("invalid zero-channel packet order")
        previous = int(cycle[1])
        rows[previous] = dict(start=int(row[1]), frames=int(row[2]), mask=int(row[3]), clock=row[4],
                              cycle=int(cycle[2]), previous=cycle[3], next=cycle[4])
    return rows


def first_read(text, source, losses):
    """Compare the actual first mix with accepted raw arrivals, before later clock changes."""
    from recording_content import SHORT

    values, = re.findall(rf"^{source} first read: starts 0, pre-gain zeros neither (\d+), left (\d+), "
                         r"right (\d+), both (\d+), missing (\d+), first nonzero offsets "
                         r"(\d+|none) and (\d+|none)$", text, re.M)
    neither, left, right, both, missing = map(int, values[:5])
    if (neither+left+right+both+missing != SHORT or missing != len(losses)
            or any(not 0 <= i < SHORT for i in losses)):
        raise ValueError("first read disagrees with mix coverage")
    onsets = []
    for value, count in zip(values[5:], (neither+right, neither+left), strict=True):
        onset = None if value == "none" else int(value)
        if (onset is None) != (count == 0) or (onset is not None and (
                onset in losses or count > sum(i not in losses for i in range(onset, SHORT)))):
            raise ValueError("invalid first signal position")
        onsets.append(onset)

    retained, = re.findall(rf"^{source} startup accepted: (\d+) retained, 0 omitted$", text, re.M)
    rows = re.findall(rf"^{source} startup packet: (\d+) starts (-?\d+) for ([1-9]\d*) frames, "
                      r"zero channels ([0-3])$", text, re.M)
    if len(rows) != int(retained) or len(rows) > 16:
        raise ValueError("incomplete startup packet list")
    zeros = zero_packets(text, source)
    last = -1
    packets = []
    masks = [[] for _ in range(SHORT)]
    for row in rows:
        seq, start, frames, mask = map(int, row)
        zero = zeros.get(seq)
        if (seq <= last or bool(mask) != bool(zero) or (zero and (
                zero["clock"] == "rejected" or (zero["start"], zero["frames"], zero["mask"]) !=
                (start, frames, mask)))):
            raise ValueError("startup delivery disagrees with zero trace")
        last = seq
        packets.append([seq, start, frames, mask])
        for i in range(max(start, 0), min(start+frames, SHORT)):
            masks[i].append(mask)
    # A timestamp can refer to more than one delivery. Never assign its
    # samples to a packet when those raw positions overlap or are absent.
    raw = [0]*4
    for bucket in masks:
        if len(bucket) == 1:
            raw[bucket[0]] += 1
    return dict(packets=packets, raw=raw, absent=masks.count([]),
                ambiguous=sum(len(m) > 1 for m in masks), onsets=onsets,
                zeros=[neither, left, right, both], missing=missing)


def startup_cycles(text, source, packets, ticks):
    """Match only exact driver cycles. A wait belongs to the preceding raw delivery pair."""
    from pipewire_cycles import ticks as frame
    from recording_content import SHORT

    positions = {frame(t["stamp"]): i for i, t in enumerate(ticks)}
    if len(positions) != len(ticks):
        raise ValueError("ambiguous startup driver cycle")
    lines = re.findall(rf"^{source} startup timing: (.*)$", text, re.M)
    node = FOLLOWER[source]
    result = []
    last_cycle = None
    for (seq, start, frames, mask), line in zip(packets, lines, strict=True):
        timing = re.fullmatch(rf"packet {seq} cycle (\d+), (?:unavailable|elapsed ([1-9]\d*) ns, "
                              r"CPU (\d+) ns, runnable wait (\d+) ns, timeslices (\d+))", line)
        if not timing or (seq == 0 and timing[2] is not None):
            raise ValueError("invalid startup dispatch timing")
        cycle = int(timing[1])
        index = positions.get(cycle)
        previous = result[-1] if result else None
        if previous and seq <= previous["seq"]:
            raise ValueError("unordered startup deliveries")
        overlap = max(0, min(SHORT, start+frames) - max(0, start))
        count = ticks[index]["inputs"].get(node) if index is not None else None
        entry = dict(seq=seq, mask=mask, overlap=overlap, index=index, counter=count,
                     xruns=None, timing=None)
        # A rejected delivery can precede this one. Its timing must not
        # be attributed to the previous accepted packet.
        if previous and seq == previous["seq"]+1:
            if timing[2] is not None:
                entry["timing"] = list(map(int, timing.groups()[1:]))
            if previous["counter"] is not None and count is not None and cycle > last_cycle:
                left = previous["index"]
                if count < previous["counter"] or left >= index:
                    raise ValueError("nonmonotonic startup counters")
                if all(frame(ticks[j+1]["stamp"])-frame(ticks[j]["stamp"]) == ticks[j]["duration"]
                       and node in ticks[j]["inputs"] for j in range(left, index)):
                    entry["xruns"] = count - previous["counter"]
        result.append(entry)
        last_cycle = cycle
    return result


def timed_video_link(links, gap_ms, connect):
    """Request a minimum interval from completion of both mic link commands."""
    if set(links) != {"FL", "FR"} or any(a >= b for a, b in links.values()) or gap_ms < 0:
        raise ValueError("invalid microphone command intervals")
    origin = max(b for _, b in links.values())
    due = origin + gap_ms*1_000_000
    remaining = due - time.monotonic_ns()
    if remaining > 0:
        time.sleep(remaining/1_000_000_000)
    start = time.monotonic_ns()
    if start < due:
        raise ValueError("video link requested too early")
    connect()
    end = time.monotonic_ns()
    if end <= start:
        raise ValueError("invalid video link duration")
    return dict(gap_ns=start-origin, duration_ns=end-start, late_ns=start-due)


def startup_video_offsets(video, offsets, packets, ticks):
    """Compare command times to the first accepted cycle and each cycle covering the first read."""
    if offsets is None:
        return None
    first = ticks[packets[0]["index"]]["stamp"]
    start = max(b for _, b in offsets.values()) + video["gap_ns"]
    end = start + video["duration_ns"]
    overlaps = []
    for packet in packets:
        if packet["overlap"]:
            index = packet["index"]
            delta = None if index is None else ticks[index]["stamp"]-first-end
            overlaps.append([packet["seq"], packet["overlap"], delta])
    return dict(command_ns=[start, end], after_video=overlaps)


def startup_schedule(text, row, records, graph, points, links):
    """Sample the same capture worker before linking and through initial playout."""
    worker = worker_intervals(points)
    lower, upper = points[0][1], points[-1][0]
    if not all(lower <= a < b <= points[1][0] for a, b in links.values()):
        raise ValueError("startup worker samples do not bracket both link commands")
    options = dict(separate="shared", switch=True)
    cycles = verify(records, lower, upper, graph, options)
    overlap = min(b for _, b in links.values()) - max(a for a, _ in links.values())
    if (overlap > 0) != row["startup_parallel"]:
        raise ValueError("unexpected startup link overlap")
    result = dict(worker=worker, overlap_ns=overlap)
    video = row.get("startup_video")
    if video is not None:
        start = max(b for _, b in links.values()) + video["gap_ns"]
        if not points[1][1] <= start < start + video["duration_ns"] <= upper:
            raise ValueError("video link outside startup samples")
    for name in ROUTES:
        ticks = cycles[name]
        packets = row["startup"][name]["packets"]
        entries = startup_cycles(text, name, packets, ticks)
        offsets = None
        if entries and entries[0]["index"] is not None:
            stamp = ticks[entries[0]["index"]]["stamp"]
            offsets = {port: [a-stamp, b-stamp] for port, (a, b) in links.items()}
        result[name] = dict(packets=entries, link_offsets_ns=offsets,
                            xruns=options["drivers"][name]["xruns"])
        if video is not None:
            result[name]["video"] = startup_video_offsets(video, offsets, entries, ticks)
    return result


def check_delayed_start(row, mic):
    """The delayed private microphone port must be silent throughout the first read."""
    from recording_content import SHORT

    late = 1 if row["startup_mic_first"] == "FL" else 0
    mask = 1 << late
    if (row["startup_delay_ns"] < row["startup_delay_ms"]*1_000_000
            or mic["raw"][mask] != SHORT or mic["missing"]
            or mic["zeros"][mask] + mic["zeros"][3] != SHORT
            or mic["onsets"][late] is not None or mic["onsets"][1-late] is None):
        raise ValueError("delayed port disagrees with initial microphone delivery")
    for mode in ("independent", "continuous"):
        first = row["standalone"]["first_tones"][mode]
        levels = first["microphone"]
        if not levels[late] < .02 <= levels[1-late] or min(first["system"]) < .02:
            raise ValueError(f"{mode} decoding did not isolate the delayed microphone port")


def check_startup_advice(text, tracks):
    """Derive the expected prefix frame by frame, independently of CLI interval clipping."""
    from recording_content import SHORT

    lines = [line for line in text.splitlines() if " started with zeros on the " in line]
    expected = []
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        track = tracks[name]
        if track["missing"] or track["ambiguous"] or track["absent"]:
            continue
        order = [0] * SHORT
        masks = [0] * SHORT
        seen = set()
        for seq, start, frames, mask in track["packets"]:
            for i in range(max(start, 0), min(SHORT, start+frames)):
                if i in seen:
                    raise ValueError("ambiguous startup advice reference")
                seen.add(i)
                masks[i], order[i] = mask, seq
        if len(seen) != SHORT or order != sorted(order) or masks[0] not in (1, 2):
            continue
        length = next((i for i, mask in enumerate(masks) if mask != masks[0]), SHORT)
        quiet = masks[0]-1
        muted, peer = track["onsets"][quiet], track["onsets"][1-quiet]
        if peer is None or peer >= length or (muted is not None and muted < length):
            continue
        side = ("left", "right")[quiet]
        expected.append(
            f"{label} started with zeros on the {side} channel for the first {length} frames of the initial "
            "480-frame block. Accepted packet positions and pre-gain readings agree. "
            "If you expected stereo, check both input links before recording.")
    if lines != expected:
        raise ValueError("incorrect startup channel advice")
    return len(lines)


def startup_report(text, row):
    from audio_gaps import mix_losses
    from recording_content import SHORT

    tracks = mix_losses(text, {name: dict(missing=row[name]) for name in ROUTES},
                        row["both"], row["mix_frames"], check_longest=False)
    take = row["standalone"]
    result = {}
    for name in ROUTES:
        if not tracks or not tracks[name]["complete"]:
            raise ValueError("incomplete start coverage")
        losses = {i for s in tracks[name]["spans"]
                  for i in range(s["start"], min(SHORT, s["start"]+s["frames"]))}
        result[name] = first_read(text, name, losses)
    for mode, levels in take["first_tones"].items():
        weak = [f"{name}_{side}" for name in ROUTES
                for side, level in zip(("left", "right"), levels[name], strict=True) if level < .02]
        reported = [s for w in take["weak_positions"] if w["start"] == 0 for s in w[mode]]
        if reported != weak:
            raise ValueError("first tone levels disagree with decoded windows")
    if row.get("startup_delay_ms"):
        check_delayed_start(row, result["microphone"])
    return result


def gap_decisions(text, source, index, packet):
    """Older traces report both clock decisions only on the gap pair."""
    pairs = re.findall(rf"^{source} gap late: {index} (.*)$", text, re.M)
    if pairs:
        pair, = pairs
        if pair != f"packet {packet} unavailable":
            counts = r"(accepted|rejected) \[(\d+), (\d+), (\d+)\]"
            match = re.fullmatch(rf"packet {packet} prior {counts}, next {counts}, "
                                 r"dispatch interval -?\d+ ns", pair)
            if not match:
                raise ValueError("unexpected first packet in late trace")
            for group in (1, 5):
                bins = [int(match[group+i]) for i in range(1, 4)]
                if match[group] == "rejected" and any(bins):
                    raise ValueError("late frames attributed to a rejected packet")
            return match[1], match[5], bins
    return None


def before_payload(text, source, index, before, after, raw, rows, ticks):
    """Walk back from the last delivery before the timestamp jump."""
    packet, = re.findall(rf"^{source} gap native: {index} packet (\d+) driver ", text, re.M)
    last = int(packet) - 1
    if last < 0:
        raise ValueError("expected a preceding packet")
    result = dict(zero_channels=0, frames=raw["prior"])
    if last not in rows:
        return result
    edge = rows[last]
    if (edge["cycle"] != before or edge["frames"] != raw["prior"]
            or edge["start"] + edge["frames"] != raw["start"]
            or edge["next"] != f"{after} offset {raw['frames']}"):
        raise ValueError("zero-channel packet disagrees with interruption boundary")
    state = edge["clock"]
    if decisions := gap_decisions(text, source, index, packet):
        if state not in (None, decisions[0]):
            raise ValueError("conflicting clock decisions for prior packet")
        state = decisions[0]
    result.update(zero_channels=edge["mask"], clock=state)
    if state != "accepted":
        return result
    first = last
    while first - 1 in rows:
        prev, current = rows[first-1], rows[first]
        if (prev["clock"] == "rejected" or prev["mask"] != edge["mask"]
                or prev["start"] + prev["frames"] != current["start"]):
            break
        if (current["previous"] != f"{prev['cycle']} offset 0"
                or prev["next"] != f"{current['cycle']} offset 0" or prev["cycle"] >= current["cycle"]):
            raise ValueError("wrong preceding interruption cycle")
        first -= 1
    frames = raw["start"] - rows[first]["start"]
    read = pre_gain_span(text, source, first, frames)
    # A full accepted run also establishes earlier clock decisions when
    # individual packet masks lack them. Never infer from a partial read.
    if read is None and any(rows[n]["clock"] is None for n in range(first, last)):
        return result
    result["run"] = dict(packets=last-first+1, frames=frames)
    if first != last:
        interval = match_cycles(ticks, rows[first]["cycle"], before, source)
        result["run"].update(xruns=interval["xruns"], absent_frames=interval["absent_frames"])
    if read is not None:
        result["pre_gain"] = read
    return result


def return_payload(text, source, index, before, after, raw, *, ticks=None, rows=None):
    """Match zero-channel PCM by packet sequence, never by a nearby timestamp."""
    packet, = re.findall(rf"^{source} gap native: {index} packet (\d+) driver ", text, re.M)
    if rows is None:
        rows = zero_packets(text, source)
    found = dict(zero_channels=0)
    if int(packet) in rows:
        edge = rows[int(packet)]
        if (edge["start"] != raw["start"] + raw["frames"] or edge["cycle"] != after
                or edge["previous"] != f"{before} offset {raw['frames']}"):
            raise ValueError("zero-channel packet disagrees with return boundary")
        found = dict(zero_channels=edge["mask"], frames=edge["frames"], clock=edge["clock"])
    if decisions := gap_decisions(text, source, index, packet):
        _, state, bins = decisions
        if found.get("clock") not in (None, state):
            raise ValueError("conflicting clock decisions for first packet")
        found.update(clock=state, late_bins=bins)
    if ticks is not None and found["zero_channels"] in (1, 2):
        total, = re.findall(rf"^{source} input: (\d+) packets,", text, re.M)
        found["run"] = one_sided_run(rows, int(packet), int(total), ticks, source)
        read = pre_gain_span(text, source, packet, found["run"]["frames"])
        if read is not None:
            if found.get("clock") == "rejected":
                raise ValueError("rejected return cannot have an accepted pre-gain span")
            found["pre_gain"] = read
    return found


def follower_edges(records, ticks, before, after, source="microphone"):
    """Identify scheduled followers relative to the bordering packets, never by nearest time."""
    from pipewire_cycles import follower_state, ticks as frame

    selected = {t["stamp"]: t for t in ticks if before <= frame(t["stamp"]) <= after}
    node = FOLLOWER[source]
    expected = {ns: v["inputs"][node] for ns, v in selected.items() if node in v["inputs"]}
    current = None
    result = []
    for item in records:
        kind = item.get("type")
        if kind == "info":
            current = None
        elif kind == "clock":
            current = item["nsec"] if item["nsec"] in selected else None
        elif current is not None and kind == "follower" and item["name"] == node:
            if expected.pop(current, None) != item["xrun_count"]:
                raise ValueError(f"inconsistent {source} observation")
            state = follower_state(item)
            timing = None
            if state == "ordered":
                timing = [item["signal"]-current, item["awake"]-item["signal"], item["finish"]-item["awake"]]
            result.append([frame(current)-before, state, timing])
    if expected:
        raise ValueError(f"missing {source} observation")
    return result


def return_timing(clients, cycles, after, source):
    """Locate command intervals relative to the exact post-gap driver cycle."""
    from pipewire_cycles import ticks

    anchor, = [c for c in cycles if ticks(c["stamp"]) == after]
    return dict(command_timing(clients, anchor["stamp"]), follower=FOLLOWER[source] in anchor["inputs"])


def channel_boundaries(clients, cycles, records, start, run, source):
    """Time both link calls against observed driver cycles, including the last silent side."""
    last, end = run["last_cycle_frames"], run["cycle_frames"]
    if not 0 <= last < end or (last == 0) != (run["packets"] == 1):
        raise ValueError("inconsistent one-sided packet span")
    edges = follower_edges(records, cycles, start, start+end, source)
    by_offset = {offset: (state, timing) for offset, state, timing in edges}
    result = {}
    for label, offset in (("first", 0), ("last", last), ("stereo", end)):
        observation = return_timing(clients, cycles, start+offset, source)
        state, timing = by_offset.get(offset, ("absent", None))
        if observation["follower"] != (state != "absent"):
            raise ValueError("inconsistent follower at channel boundary")
        result[label] = dict(offsets_ns=observation["offsets_ns"], state=state, timing_ns=timing)
    return result


def command_timing(clients, origin):
    if set(clients) != {"FL", "FR"} or any(start >= end for start, end in clients.values()):
        raise ValueError("invalid link command intervals")
    intervals = {k: [a-origin, b-origin] for k, (a, b) in clients.items()}
    left, right = intervals["FL"], intervals["FR"]
    overlap = max(0, min(left[1], right[1]) - max(left[0], right[0]))
    def earlier(index):
        if left[index] == right[index]:
            return "tie"
        return "FL" if left[index] < right[index] else "FR"

    return dict(offsets_ns=intervals, overlap_ns=overlap, start_skew_ns=right[0]-left[0],
                first_started=earlier(0), first_finished=earlier(1))


def retry_commands(clients, routes, row):
    """Use the first command as origin when no packet timestamps are available."""
    order = routes[::-1] if row.get("mic_first") else routes
    if tuple(clients) != order:
        raise ValueError("wrong input return order")
    origin = min(start for start, _ in clients[order[0]].values())
    result = {}
    previous = 0
    for name in order:
        timing = command_timing(clients[name], origin)
        if bool(timing["overlap_ns"]) != row["parallel_channels"]:
            raise ValueError("wrong channel concurrency")
        spans = timing["offsets_ns"].values()
        if min(a for a, _ in spans) < previous:
            raise ValueError("interleaved input returns")
        previous = max(b for _, b in spans)
        result[name] = timing
    return result


def gap_coverage(ticks, before, after, raw, source, empty):
    """Partition the raw gap only on a confirmed one-to-one driver timeline."""
    from pipewire_cycles import ticks as frame

    if (empty["status"] != "positioned" or raw["driver"] != raw["timestamp"]
            or after-before != raw["timestamp"]):
        return None
    # match_cycles already checked the contiguous clock steps. The first
    # packet must consume its whole step to align the first missing frame.
    start = before + raw["prior"]
    first, = [t for t in ticks if frame(t["stamp"]) == before]
    if first["duration"] != raw["prior"]:
        return None
    low = start + empty["offset"]
    high = low + empty["frames"]
    counts = dict(absent=0, absent_empty=0, visible_empty=0, visible=0)
    for tick in ticks:
        left = frame(tick["stamp"])
        if not start <= left < after:
            continue
        right = left + tick["duration"]
        overlap = max(0, min(right, high) - max(left, low))
        key = "visible" if FOLLOWER[source] in tick["inputs"] else "absent"
        counts[key+"_empty"] += overlap
        counts[key] += right-left-overlap
    if (sum(counts.values()) != raw["frames"]
            or counts["absent_empty"] + counts["visible_empty"] != empty["overlap"]):
        raise ValueError("incomplete driver coverage of raw input gap")
    return counts


def packet_pair(text, raw, ticks, records, source="microphone", *, clients=None):
    total, = re.findall(rf"^{source} gap trace: (\d+) intervals, 0 omitted$", text, re.M)
    positions = re.findall(rf"^{source} gap position: (\d+) starts (-?\d+) for (\d+) frames$", text, re.M)
    clocks = re.findall(rf"^{source} gap cycles: (\d+) to (\d+), missing (\d+) input frames$", text, re.M)
    if not int(total) == raw["count"] == len(positions) == len(clocks):
        raise ValueError(f"incomplete {source} packet trace")
    _, spans = trace_intervals(text, source, len(positions))
    index = max(range(len(positions)), key=lambda i: int(positions[i][2]))
    before, after, lost = map(int, clocks[index])
    prior, dequeue, delivery = spans[index]
    if (tuple(map(int, positions[index])) != (index, raw["start"], raw["frames"])
            or prior != raw["prior"] or lost != raw["frames"] or after-before != raw["cycle"]):
        raise ValueError("widest gap disagrees with packet pair")
    result = match_cycles(ticks, before, after, source)
    if clients is not None:
        result["ports"] = return_timing(clients, ticks, after, source)
    rows = zero_packets(text, source)
    result["prior"] = before_payload(text, source, index, before, after, raw, rows, ticks)
    result.update(dequeue_ns=dequeue, delivery_ns=delivery,
                  payload=return_payload(text, source, index, before, after, raw, ticks=ticks, rows=rows),
                  native=native_span(text, index, raw, source),
                  followers=follower_edges(records, ticks, before, after, source))
    coverage = gap_coverage(ticks, before, after, raw, source, result["native"]["empty"])
    if coverage is not None:
        result["coverage"] = coverage
    if clients is not None and "run" in result["payload"]:
        result["boundaries"] = channel_boundaries(clients, ticks, records, after,
                                                   result["payload"]["run"], source)
    return result


def dropout(text, report, source="microphone"):
    """Find the longest buffered or deadline loss on the replacement take."""
    after = text.rpartition("Retry after ")[2]
    length, = re.findall(rf"^{source}: .* longest (\d+) frames$", after, re.M)
    start, = re.findall(rf"^{source} gap offsets: .* longest missing (\d+) frames from mix start$", after, re.M)
    expired, holes, underrun = map(int, re.findall(
        rf"^{source} missing frames: expired (\d+), holes (\d+), underrun (\d+)$", after, re.M)[0])
    late, = re.findall(rf"^{source} late after underrun: (\d+) frames,", after, re.M)
    start, length, late = map(int, (start, length, late))
    total = report.get("mix_frames", report["remaining"]*48000)
    if (expired+holes+underrun != report[source] or late > underrun
            or not 4800 <= length <= report[source]
            or start < 4800 or start+length > total-4800):
        raise ValueError(f"invalid {source} outage or insufficient surrounding audio")
    return dict(start=start, length=length, expired=expired, holes=holes, underrun=underrun, late=late)


def combined_gap(text, row, gaps, traced):
    """Require one loss interval per route in this controlled overlapping cut."""
    from audio_gaps import incomplete_gap, shared_gap, shared_loss_totals, shared_trace

    total = row.get("mix_frames", row["remaining"]*48000)
    if any(gaps[k]["length"] != row[k] for k in ROUTES):
        raise ValueError("additional loss outside the controlled cut")
    left = [gaps[k]["start"] for k in ROUTES]
    right = [gaps[k]["start"] + row[k] for k in ROUTES]
    start, end = max(left), min(right)
    if end <= start or end-start != row["both"]:
        raise ValueError("incorrect simultaneous loss")
    shared = shared_gap(text, row["both"], total)
    if not shared or (shared["start"], shared["frames"]) != (start, end-start):
        raise ValueError("shared gap does not match the two inputs")
    combined = incomplete_gap(text, total, row, shared, longest=(row["system"], row["microphone"]))
    if combined != dict(start=min(left), frames=max(right)-min(left)):
        raise ValueError("incorrect combined gap")
    trace = shared_trace(text, row["both"], total, shared)
    if traced != (trace is not None) or (trace and (trace["omitted"] or len(trace["intervals"]) != 1)):
        raise ValueError("incorrect shared interval trace")
    counts = shared_loss_totals(text, row["both"], shared, missing=row)
    return dict(start=start, length=end-start, union=combined, states=counts)


def align(audio, gap, cut="microphone"):
    """Use only full 10 ms windows and compare each decoder and speaker separately."""
    first = (gap["start"] + 479) // 480
    end = gap["start"] + gap["length"]
    inside = set(range(first, end // 480))
    resume = (end + 479) // 480
    if len(inside) < 8 or resume+5 > audio["windows"]:
        raise ValueError("too few complete windows")
    result = dict(inside=len(inside), crosses_cut=gap["start"] < 48000-1600 < end)
    for mode in ("independent", "continuous"):
        checks = {}
        absent = set()
        for name, label in (("system", "system"), ("microphone", "mic")):
            disconnected = cut in (name, "both")
            counts = []
            for side in ("left", "right"):
                weak = set(audio[mode][name][side])
                absent.update(weak)
                counts.append(len(inside & weak if disconnected else inside - weak))
            if min(counts) < len(inside)-1:
                raise ValueError(f"decoded {name} tone disagrees with the input gap")
            checks[label + ("_weak" if disconnected else "_strong")] = counts
        recovered = next((i for i in range(resume, audio["windows"]-4)
                          if absent.isdisjoint(range(i, i+5))), None)
        if recovered is None:
            raise ValueError("no 50 ms of stereo recovery")
        result[mode] = dict(checks, recovered_after=recovered*480-end)
    return result


def retry_budget(row, fps):
    """Count source pictures only, excluding each take's black lead and the unfinished MP4."""
    published = row["initial"]["pictures"]
    recovered = row["retry"]["pictures"]
    unpublished = row["submitted"] - published
    rounding = (SECONDS - row["remaining"]) * fps - row["submitted"]
    unused = row["remaining"] * fps - recovered
    if (published != row["saved"] or published <= 0 or unpublished < 0 or not 0 <= rounding < fps
            or recovered <= 0 or unused < 0 or bool(unused) != row.get("stop_on_retry", False)
            or recovered != row.get("retry_frames", recovered)):
        raise ValueError("inconsistent retry picture budget")
    budget = dict(unpublished=unpublished, rounding=rounding, playable=published+recovered)
    if unused:
        budget["stopped_early"] = unused
    return budget


def weak_positions(audio, segments, shared, *, edits=None):
    """Compare the same presented 10 ms positions across both AAC decoders."""
    from audio_gaps import file_ranges
    from recording_content import LEAD_IN, SHORT

    length = audio["windows"] * SHORT
    sizes = [segment["audio_packets"] * 1024 for segment in segments]
    if (not sizes or min(sizes) <= 0 or not 0 <= sum(sizes) - LEAD_IN - length < 1024
            or any(not 0 <= pos < length for pos in shared)):
        raise ValueError("invalid continuous AAC range")
    if edits is not None:
        if len(edits) != len(sizes):
            raise ValueError("incomplete AAC edit map")
        end = 0
        previous_padding = 0
        for i, part in enumerate(edits):
            history = 3072 if i else 0
            if (part["start"] != end or part["leading"] != history - previous_padding
                    or not 0 <= part["padding"] < 1024 or part["frames"] <= 0
                    or part["leading"] + part["frames"] + part["padding"] != history + sizes[i]):
                raise ValueError("inconsistent AAC edit map")
            end += part["frames"]
            previous_padding = part["padding"]
        if end != length + LEAD_IN:
            raise ValueError("incomplete AAC edit presentation")
        sizes = [part["frames"] for part in edits]
    bins = {}
    for mode in ("independent", "continuous"):
        for name in ROUTES:
            for side in ("left", "right"):
                indices = audio[mode][name][side]
                if indices != sorted(set(indices)) or any(not 0 <= i < audio["windows"] for i in indices):
                    raise ValueError("invalid weak window positions")
                for i in indices:
                    labels = bins.setdefault(i, dict(independent=[], continuous=[]))
                    labels[mode].append(f"{name}_{side}")
    positions = []
    for i, labels in sorted(bins.items()):
        start = i * SHORT
        files = file_ranges(sizes, LEAD_IN + start, SHORT)
        # file_ranges uses the presentation clock. In an edited file the
        # decoder starts earlier than the first sample the player presents.
        restart = 0
        for part in files:
            index = int(part["file"].split(".")[0]) - 1
            offset = part["start"]
            if edits is not None:
                offset += edits[index]["leading"]
                part["media_start"] = offset
            if index:
                restart += max(0, min(part["frames"], 1024 - offset))
        positions.append(dict(start=start, files=files, restart_frames=restart,
                              shared_frames=sum(pos in shared for pos in range(start, start+SHORT)), **labels))
    return positions


def retry_tail(audio, segments):
    """Keep each weak 10 ms window in the final 100 ms, relative to the end of presentation."""
    from recording_content import LEAD_IN, SHORT, decoder_start_windows

    count = audio["windows"]
    end = count * SHORT
    sizes = [s["audio_packets"] for s in segments]
    if (count < 10 or not sizes or min(sizes) <= 0
            or sum(sizes) != (end+LEAD_IN+1023)//1024):
        raise ValueError("invalid retry tail duration")
    cuts = decoder_start_windows(segments)
    windows = []
    for i in range(count-10, count):
        def weak(mode):
            return [f"{src}_{side}" for src in ROUTES for side in ("left", "right")
                    if i in audio[mode][src][side]]
        separate, joined = weak("independent"), weak("continuous")
        if separate or joined:
            windows.append(dict(before_end_ms=10*(count-i), restart=i in cuts,
                                independent=separate, continuous=joined))
    return dict(last_packets=sizes[-1], last_frames=end+LEAD_IN-sum(sizes[:-1])*1024,
                padding=sum(sizes)*1024-end-LEAD_IN, weak=windows)


def tail_error(reference, decoded, padding):
    """Compare both speakers on the presented portion of the final segment."""
    if (len(reference) != len(decoded) or not 0 <= padding < 1024
            or not reference or len(reference) % 2048):
        raise ValueError("invalid decoded tail length")
    end = len(reference) - padding*2
    errors = [abs(a-b) for a, b in zip(reference[:end], decoded[:end], strict=True)]
    if not all(map(math.isfinite, errors)):
        raise ValueError("nonfinite decoded audio")
    return dict(first_peak=max(errors[:2048]), rest_peak=max(errors[2048:], default=None),
                rms=math.sqrt(sum(v*v for v in errors)/len(errors)))


def decode_packets(stream, offsets, start, end):
    """Decode [start, end) in a fresh decoder, with an explicit end-of-stream offset."""
    from array import array
    import sys

    if not 0 <= start < end < len(offsets):
        raise ValueError("invalid AAC packet interval")
    stream.seek(offsets[start])
    size = offsets[end] - offsets[start]
    if size <= 0 or len(encoded := stream.read(size)) != size:
        raise ValueError("incomplete AAC packet interval")
    pcm = array("f", sp.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-f", "aac", "-i", "pipe:0",
         "-ac", "2", "-f", "f32le", "pipe:1"], input=encoded, timeout=15))
    if sys.byteorder != "little":
        pcm.byteswap()
    if len(pcm) != (end-start)*2048:
        raise ValueError("wrong AAC interval length")
    return pcm


def replay_cuts(counts, frames, history, reference, decode):
    """Trim history before joining the restarted files on the original sample grid."""
    from recording_content import LEAD_IN

    padding = sum(counts)*1024 - LEAD_IN - frames
    if (len(counts) < 2 or min(counts) <= 0 or counts[0] < history or history < 0
            or not 0 <= padding < 1024 or len(reference) != sum(counts)*2048):
        raise ValueError("invalid continuous AAC history")
    start = counts[0]
    joined = reference[:start*2048]
    cuts = []
    for index, count in enumerate(counts[1:], 2):
        end = start + count
        samples = decode(start-history, end)
        if len(samples) != (history+count)*2048:
            raise ValueError("incomplete restarted AAC file")
        presented = samples[history*2048:]
        trim = padding if index == len(counts) else 0
        error = tail_error(reference[start*2048:end*2048], presented, trim)
        cuts.append(dict(file=index, start=start*1024-LEAD_IN, frames=count*1024-trim, **error))
        joined.extend(presented)
        start = end
    return joined, cuts


def continuous_history(folder, segments, audio, shared, *, edited=False):
    """Use identical AAC units for all starts. Preserve cross-file analysis windows."""
    from aac_adts import packet_offsets
    from recording_content import SHORT, weak_stereo_windows

    counts = [s["audio_packets"] for s in segments]
    frames = audio["windows"] * SHORT
    result = {}
    with joined_aac(folder, segments, edited=edited) as stream:
        offsets = list(packet_offsets(stream, sum(counts)))
        offsets.append(stream.tell())

        def decode(start, end):
            return decode_packets(stream, offsets, start, end)

        reference = decode(0, sum(counts))
        if weak_stereo_windows(reference, frames) != audio["continuous"]:
            raise ValueError("continuous AAC reference changed")
        for n in (0, 1, 2, 3):
            pcm, cuts = replay_cuts(counts, frames, n, reference, decode)
            weak = weak_stereo_windows(pcm, frames)
            if n == 0 and not edited and weak != audio["independent"]:
                raise ValueError("fresh AAC restart disagrees with independent MP4 windows")
            windows = weak_positions(dict(audio, independent=weak), segments, shared)
            result[n] = dict(cuts=cuts, weak_positions=windows)
    return result


def tail_history(folder, segments, audio, tail):
    """Decode exactly the same final AAC packets with zero, one or three packets of history."""
    from aac_adts import packet_offsets
    from recording_content import SHORT, weak_stereo_windows

    total = sum(s["audio_packets"] for s in segments)
    boundary = total - tail["last_packets"]
    if boundary < 3 or tail["last_frames"] <= 0:
        raise ValueError("insufficient audio history")
    with joined_aac(folder, segments) as stream:
        offsets = list(packet_offsets(stream, total))
        offsets.append(stream.tell())
        reference = decode_packets(stream, offsets, 0, total)
        cut = boundary*2048
        result = {}
        for history in (0, 1, 3):
            suffix = decode_packets(stream, offsets, boundary-history, total)[history*2048:]
            report = tail_error(reference[cut:], suffix, tail["padding"])
            # Keep the preceding samples fixed for windows straddling the cut.
            weak = weak_stereo_windows(reference[:cut]+suffix, audio["windows"]*SHORT)
            report["weak"] = retry_tail(dict(audio, independent=weak), segments)["weak"]
            result[history] = report
        return result


def stereo_bookends(audio, gaps):
    """Find 50 ms of both tones on both sides before the cut and near the end."""
    before = min(g["start"] for g in gaps.values()) // 480
    after = max((g["start"] + g["length"] + 479) // 480 for g in gaps.values())
    count = audio["windows"]
    result = {}
    for mode in ("independent", "continuous"):
        weak = set().union(*(audio[mode][src][side] for src in ROUTES for side in ("left", "right")))
        first = next((i for i in range(min(51, before-4)) if weak.isdisjoint(range(i, i+5))), None)
        tail = next((i for i in range(min(11, count-after-4))
                     if weak.isdisjoint(range(count-i-5, count-i))), None)
        if first is None or tail is None:
            raise ValueError(f"{mode} decoding lacks stereo at retry start or end")
        result[mode] = dict(first_ms=10*first, tail_ms=10*tail)
    return result


def failed_mix(text, fps, submitted, published, *, edited=False, cut=None):
    """Use only decoded, published pictures to locate a failed attempt on its mix clock."""
    from audio_gaps import interrupted_coverage
    from segment_tools import check_mixed_tail, interrupted_audio, published_mix_range

    step = 48000 // fps
    video = [s["video_packets"] for s in published]
    frames = sum(video)
    profile = f"720p{fps}"
    media = dict(profile=profile, frames=frames, segments=len(video), video_frames_by_file=video,
                 audio_packets_by_file=[s["audio_packets"] for s in published])
    measured = interrupted_coverage(text, require_classes=True)
    interval = published_mix_range(text, media, "Linux", submitted=submitted,
                                   coverage=measured.get("coverage") if measured else None)
    if not interval or not interval["end"]:
        raise ValueError("missing Linux mix publication")
    result = dict(saved=interval["end"], mixed=interval["mixed_frames"], tail=interval["tail_frames"])
    if measured is None and cut is None:
        return result
    if not measured or "publication" not in measured or "coverage" not in measured:
        raise ValueError("missing published input gap")
    if edited:
        media["aac_leading_frames"] = 0
    evidence = interrupted_audio(text, media, "Linux")
    check_mixed_tail(evidence, frames - fps//30, submitted, profile)
    coverage = evidence["reported_interrupted_mix"]
    gap = coverage["longest_incomplete_gap"]
    if cut is not None:
        if (measured["missing"] != {cut.title(): gap["frames"]} or gap["frames"] < 4800
                or gap["start"] < 4800 or gap["start"] + gap["frames"] > submitted * step - 4800):
            raise ValueError("expected one isolated interruption on the selected input")
    result["gap"] = gap
    if "ending_gaps" in coverage:
        result["ending"] = coverage["ending_gaps"]
    return result


def inspect(folder, fps, submitted, *, interrupted=False, gap=None, cut="microphone", gaps=None,
            retry=False, history=False, edited=False, shared=None, failure=None):
    paths = inventory(folder, interrupted)
    step = 48000 // fps
    segments = []
    previous = None
    if edited:
        import retry_edits
    for index, path in enumerate(paths):
        if edited:
            previous, segment = retry_edits.segment(path, fps, previous)
        else:
            data = probe(path, "-show_packets", "-show_entries",
                         "packet=stream_index,pts,dts,duration,flags:stream=time_base,codec_name")
            if ([s["codec_name"] for s in data["streams"]] != ["h264", "aac"]
                    or "K" not in next(p["flags"] for p in data["packets"] if p["stream_index"] == 0)):
                raise ValueError("expected independent AVC and AAC segments")
            counts = [sum(p["stream_index"] == i for p in data["packets"]) for i in (0, 1)]
            segment = dict(video_packets=counts[0], audio_packets=counts[1])
            check_timeline(data, segment, video_step=step)
        segments.append(segment)
        video = sp.check_output(["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-i", path,
                                 "-map", "0:v:0", "-vf", "scale=16:9:flags=area,format=gray",
                                 "-fps_mode", "passthrough", "-f", "rawvideo", "-"], timeout=20)
        if len(video) != segment["video_packets"] * 144:
            raise ValueError("decoded video length")
        for j in range(segment["video_packets"]):
            image = video[144*j:144*(j+1)]
            lead = index == 0 and j < fps//30
            if (lead and max(image) > 32) or (not lead and max(image)-min(image) < 64):
                raise ValueError("invalid black lead or missing video pattern")
    check_boundaries(segments, video_step=step)
    pictures = sum(s["video_packets"] for s in segments) - fps//30
    if pictures <= 0 or pictures > submitted or (not interrupted and pictures != submitted):
        raise ValueError("picture count disagrees with CLI")
    if any(s["video_packets"] != fps for s in (segments if interrupted else segments[:-1])):
        raise ValueError("unexpected one-second rotation")
    if failure is not None:
        text, source = failure
        # In the retry directory only the first file is confirmed. The
        # synced partial is decoded from a copy solely as a negative control.
        published = segments if interrupted else segments[:1]
        publication = failed_mix(text, fps, submitted, published, edited=edited, cut=source)
        if source is not None:
            loss = publication["gap"]
            gap = dict(start=loss["start"], length=loss["frames"])
            cut = source
    starts = ends = None
    if gap is not None:
        sources = gaps if cut == "both" else {cut: gap}
        if cut == "both" and (not sources or set(sources) != ROUTES.keys()):
            raise ValueError("both input recovery references required")
        starts = {key: g["start"] for key, g in sources.items()}
        ends = {key: g["start"] + g["length"] for key, g in sources.items()}
    if edited:
        audio = retry_edits.decode(folder, pictures * step, segments, step, ends, starts=starts, startup=shared is not None)
    else:
        audio = decode_stereo_frames(folder, pictures * step, segments, recovery_ends=ends,
                                     recovery_starts=starts, startup=shared is not None)
    weak = {}
    for mode in ("independent", "continuous"):
        weak[mode] = [[len(audio[mode][src][side]) for side in ("left", "right")]
                      for src in ("system", "microphone")]
    for pair in audio["continuous"].values():
        for indices in pair.values():
            if sum(n < 50 for n in indices) >= 25 or (not interrupted and len(indices)*2 >= audio["windows"]):
                raise ValueError(f"expected both tones on each speaker, weak windows {weak}")
    result = dict(segments=len(paths), pictures=pictures, windows=audio["windows"], weak=weak)
    if failure is not None:
        result["publication"] = publication
    if shared is not None:
        if interrupted:
            raise ValueError("expected a complete continuous take")
        result["first_tones"] = audio["first_tones"]
        result["weak_positions"] = weak_positions(audio, segments, shared, edits=audio.get("edits"))
        if gap is None:
            result["history"] = continuous_history(folder, segments, audio, shared, edited=edited)
    if edited:
        result["edits"] = audio["edits"]
    if gap is not None:
        result["relink"] = align(audio, gap, cut)
        result["edges"] = audio["edges"]
        if retry and cut == "both":
            result["stereo"] = stereo_bookends(audio, gaps)
            if not edited:
                result["tail"] = retry_tail(audio, segments)
            if history:
                result["history"] = tail_history(folder, segments, audio, result["tail"])
    return result


def retry_attempts(text, fps):
    if any(f"{name} gap trace:" in text for name in ROUTES):
        raise ValueError("unexpected tracing during retry scenario")
    before, marker, after = text.partition("Retry after ")
    if (not marker or "Retry after " in after
            or "Retry requires the original PipeWire microphone." not in before
            or "PipeWire microphone stopped delivering audio" not in before
            or before.count("Software preflight:") != 1 or after.count("Software preflight:") != 1):
        raise ValueError("wrong retry cause, consent or attempt count")
    match = re.match(r"(\d+) submitted frames, up to (\d+) s\.", after)
    if not match:
        raise ValueError("missing retry budget")
    submitted, remaining = map(int, match.groups())
    if (submitted < fps-fps//30 or remaining <= 0
            or remaining != SECONDS-(submitted+fps-1)//fps):
        raise ValueError("incorrect retry duration")

    budget, = re.findall(
        r"^Linux retry budget at (\d+) fps: (\d+) saved, (\d+) unconfirmed, "
        r"(\d+) unused by whole-second rounding, up to (\d+) new frames\.$", before, re.M)
    rate, saved, unconfirmed, rounding, new = map(int, budget)
    if ("Linux retry budget" in after or rate != fps or saved + unconfirmed != submitted
            or new != remaining * fps or submitted + rounding + new != SECONDS * fps):
        raise ValueError("inconsistent CLI retry budget")
    if "Stop to final MP4" in before:
        raise ValueError("unexpected stop on the interrupted attempt")
    return before, after, submitted, remaining, saved


def retry_report(text, fps, *, early=False):
    """Check the new take against its own duration, not the first partial take."""
    _, after, submitted, remaining, saved = retry_attempts(text, fps)
    if "Recovery completed separately." not in after:
        raise ValueError("missing recovery confirmation")
    return dict(take_report(after, fps, remaining, submitted, early=early), saved=saved)


def retry_exit(text, status, error=None):
    """Only disclose known diagnostics from the replacement, never paths or the original stall."""
    _, marker, attempt = text.rpartition("Retry after ")
    signals = {
        "queue": "encoder queue full at playout deadline",
        "playout": "Linux playout crossed the deadline",
        "submission": "Linux playout fell behind the audio clock",
        "input": "stopped delivering",
        "publication": "failed while publishing",
        "incomplete": "incomplete while",
        "cancelled": "Recording recovery cancelled.",
        "completed": "Recovery completed separately.",
    }
    result = dict(status=status, retry=bool(marker),
                  signals=[name for name, label in signals.items() if marker and label in attempt])
    if isinstance(error, sp.CalledProcessError):
        args = error.cmd if isinstance(error.cmd, (list, tuple)) else ()
        tool = args[0] if args and args[0] in ("pw-link", "pw-dump", "pw-cli") else "other"
        result["command"] = dict(tool=tool, status=error.returncode)
        if tool == "pw-link" and "-d" in args:
            result["command"]["action"] = "disconnect"
    return result


def send_retry_command(proc, command):
    # Bypass Python's buffered writer so cleanup cannot flush the failed
    # write again and obscure the exit status.
    if proc.poll() is not None:
        raise BrokenPipeError("recorder exited before command")
    if os.write(proc.stdin.fileno(), command) != len(command):
        raise BrokenPipeError("short recorder command")


def check_cancelled_mix(publication):
    """The controlled microphone timeout runs through the end of the original mix."""
    gap = publication.get("gap")
    mic = publication.get("ending", {}).get("microphone")
    if (not gap or not mic or (mic["start"], mic["frames"]) != (gap["start"], gap["frames"])
            or gap["start"] + gap["frames"] != publication["mixed"]
            or gap["outside_published_frames"] != publication["tail"]
            or not gap["files"] or sum(f["frames"] for f in gap["files"]) != gap["frames"] - publication["tail"]):
        raise ValueError("expected a terminal input gap spanning the last published picture")


def cancel_report(text, fps):
    before, after, submitted, remaining, saved = retry_attempts(text, fps)
    pending = "Second picker pending."
    cancelled = "Recording recovery cancelled. No replacement recording created."
    if (after.count(pending) != 1 or after.count(cancelled) != 1
            or after.index(pending) > after.index(cancelled) or "Recovery completed" in text
            or any(label in after for label in ("Source pictures:", "Stop to final MP4",
                                                 "Playout start:", "Linux AAC edits:", "Published mix",
                                                 "Published video", "Published MP4", "Interrupted mix",
                                                 "Interrupted input coverage", "Video frames  ·"))):
        raise ValueError("expected cancellation without a replacement recording")
    return before, dict(submitted=submitted, remaining=remaining, saved=saved)


def collision_report(text, fps, folder):
    before, after, submitted, remaining, saved = retry_attempts(text, fps)
    message = ("MP4 segment 2 failed while publishing 00002.mp4. "
               "00002.partial.mp4 was finalized and synced.")
    if (after.count(message) != 1 or "may be unplayable" in after or "Recovery completed" in text
            or "Stop to final MP4" in after or f"Recording directory: {folder}" not in after
            or re.findall(r"^Published MP4.*$", after, re.M) != ["Published MP4: 00001.mp4"]
            or re.findall(r"^Published video .*$", after, re.M) !=
            [f"Published video 720p{fps} segments=1 duration_ms=1000"]):
        raise ValueError("incorrect final publication failure")
    count, = re.findall(r"^Source pictures: (\d+) submitted, repeats ", after, re.M)
    frames = int(count)
    if not fps < frames < remaining*fps or frames % 3:
        raise ValueError("collision outside early stop boundary")
    return before, after, dict(submitted=submitted, remaining=remaining, saved=saved, retry_frames=frames)


def inspect_collision(text, folder, fps, row, first_digest, edited):
    """Decode copies of the synced files without renaming or counting the unpublished one."""
    before, after, report = collision_report(text, fps, folder)
    row.update(report)
    files = snapshot(folder)
    if (set(files) != {"00001.mp4", "00002.mp4", "00002.partial.mp4"}
            or any(p.is_symlink() for p in folder.iterdir()) or files["00001.mp4"] != first_digest
            or (folder / "00002.mp4").read_bytes() != b"existing"):
        raise ValueError("unexpected files after collision")
    original = folder.with_name("first")
    row["initial"] = inspect(original, fps, row["submitted"], interrupted=True, edited=edited,
                             failure=(before, None))
    if row["initial"]["pictures"] != row["saved"]:
        raise ValueError("incorrect initial picture count")
    copies = folder.with_name("verification")
    copies.mkdir()
    shutil.copyfile(folder / "00001.mp4", copies / "00001.mp4")
    shutil.copyfile(folder / "00002.partial.mp4", copies / "00002.mp4")
    decoded = inspect(copies, fps, row["retry_frames"], edited=edited, failure=(after, row.get("cut")))
    if decoded["segments"] != 2 or snapshot(folder) != files:
        raise ValueError("unexpected change during verification")
    row["decoded_copies"] = decoded
    row["confirmed_pictures"] = fps - fps//30
    row["unpublished_pictures"] = decoded["pictures"] - row["confirmed_pictures"]
    if edited:
        from retry_edits import verify_report
        row["presented"] = [verify_report(before, row["initial"]["edits"]),
                            verify_report(after, decoded["edits"][:1])]
    elif "Linux AAC edits:" in text:
        raise ValueError("unexpected AAC edit report")


def retained_files(folder):
    replacement = folder.with_name("recovered")
    if replacement.exists() or replacement.is_symlink():
        raise ValueError("unexpected replacement path")
    inventory(folder, True)
    if any(p.is_symlink() for p in folder.iterdir()):
        raise ValueError("unexpected link in interrupted recording")
    return snapshot(folder)


def take_report(after, fps, remaining, submitted=None, *, early=False):
    def one(pattern):
        matches = re.findall("^" + pattern, after, re.M)
        if len(matches) != 1:
            raise ValueError("missing or duplicate " + pattern.split(":")[0])
        return matches[0]

    lead, due = map(float, one(r"Playout start: ([\d.]+) ms of common audio lead applied, first deadline in ([\d.]+) ms"))
    if abs(lead + due - 50 - 1000/fps) > .0011:
        raise ValueError("wrong initial deadline")
    slots, over, rate, peak, slot, audio = one(
        r"Playout wake: (\d+) slots, mean [\d.]+ ms late, (\d+) over 1/(\d+) s, peak ([\d.]+) ms at slot (\d+)"
        r" \(before poll [\d.]+ ms late, audio poll ([\d.]+) ms,")
    from segment_tools import check_stop, stop_timing
    timing = stop_timing(after)
    recorded = int(slots)
    if early:
        check_stop(timing)
        if not fps < recorded < remaining*fps or recorded % 3:
            raise ValueError("invalid early stop boundary")
    elif timing or recorded != remaining*fps:
        raise ValueError("unexpected stop or duration")
    if int(rate) != fps or int(slot) >= recorded or int(over) > recorded:
        raise ValueError("retry playout slots")
    submitted_again, repeats = map(int, one(r"Source pictures: (\d+) submitted, repeats (\d+)"))
    if submitted_again != int(slots) or repeats >= submitted_again:
        raise ValueError("wrong recovery picture count")
    poll, lock, wait, budget, drain = one(
        r"Audio at peak wake: slot (\d+), lock ([\d.]+) ms, wait ([\d.]+) ms "
        r"\(budget ([\d.]+) ms\), drain ([\d.]+) ms")
    if poll != slot or float(budget) > 10 or sum(map(float, (lock, wait, drain))) > float(audio) + .0021:
        raise ValueError("wrong peak audio poll")
    result = dict(remaining=remaining, submitted=submitted, repeats=repeats, lead_ms=lead, first_due_ms=due,
                  peak_ms=float(peak), slot=int(slot), over=int(over), audio_poll_ms=float(audio))
    result.update(timing, retry_frames=recorded, mix_frames=recorded*(48000//fps))
    for name in ("system", "microphone"):
        got, total, lost = map(int, one(rf"{name}: (\d+)/(\d+) aligned frames, missing (\d+)"))
        if got+lost != total or total != result["mix_frames"]:
            raise ValueError("wrong retry audio budget")
        result[name] = lost
    result["both"] = int(one(r"Both inputs missing: (\d+) stereo frames"))
    if result["both"] > min(result["system"], result["microphone"]):
        raise ValueError("impossible shared loss")
    return result


def check_channel_advice(text, source, packet, *, before=False):
    """Check exactly one traced jump, including the case of no all-zero channel."""
    label = {"system": "System audio", "microphone": "Microphone"}[source]
    position = "last packet before" if before else "first packet after"
    markers = (f"had all-zero channels in the {position}",)
    if before:
        markers += ("longest retained one-sided run immediately before",)
    else:
        markers += ("longest confirmed one-sided return", "pre-gain readings at the raw return positions")
    lines = [line for line in text.splitlines() if any(marker in line for marker in markers)]
    expected = []
    mask = packet["zero_channels"]
    if mask:
        state = packet.get("clock")
        if mask not in (1, 2, 3) or state not in ("accepted", "rejected", None):
            raise ValueError("invalid channel or input clock")
        expected.append(
            f"{label} had all-zero channels in the {position} a timestamp gap. "
            f"Retained traces show left only {int(mask==1)}, right only {int(mask==2)}, "
            f"both channels {int(mask==3)}. First match at gap 0. Input clock decisions for these packets "
            f"were {int(state=='accepted')} accepted, {int(state=='rejected')} rejected and "
            f"{int(state is None)} unknown. If unexpected, check the input links for each channel.")
    if mask in (1, 2) and (not before or packet.get("clock") == "accepted"):
        run = packet["run"]
        side = "left" if mask == 1 else "right"
        details = f"all-zero frames on the {side} channel (gap 0, packet count {run['packets']}). "
        read = packet.get("pre_gain")
        if read:
            counts = (f"{read['left']} left-only zeros, {read['right']} right-only zeros, {read['both']} both zero, "
                      f"{read['neither']} neither zero, {read['missing']} missing and {read['unchecked']} unchecked frames.")
        if before:
            if not read:
                raise ValueError("missing pre-gain coverage before gap")
            expected.append(
                f"{label} longest retained one-sided run immediately before a timestamp gap measured "
                f"{run['frames']} accepted {details}Pre-gain readings at those positions had {counts}")
        else:
            expected.append(
                f"{label} longest confirmed one-sided return after a traced gap measured {run['frames']} "
                f"{details}The next raw packet had nonzero samples on both channels.")
            if read:
                expected.append(f"{label} pre-gain readings at the raw return positions after gap 0 had {counts}")
    if lines != expected:
        raise ValueError("incorrect channel advice before gap" if before else "incorrect channel return advice")
    return len(lines)


def check_staggered_cut(row):
    """Verify the intentionally disconnected side before the stereo dropout."""
    from recording_content import SHORT

    first, peer, mask = ("left", "right", 1) if row["cut_first"] == "FL" else ("right", "left", 2)
    prior = row["schedule"]["pair"]["prior"]
    if (row["cut_delay_ns"] < row["cut_delay_ms"] * 1_000_000
            or row["gap"]["start"] != row["input"]["start"]
            or prior["zero_channels"] != mask or prior.get("clock") != "accepted"):
        raise ValueError("unconfirmed single-channel interruption")
    frames = prior.get("run", {}).get("frames", 0)
    read = prior.get("pre_gain")
    # A zero sample on the connected channel puts the frame in the both
    # bin. It still has a zero on the disconnected channel.
    if (frames < SHORT or not read or read[first] + read["both"] != frames
            or not read[first] or any(read[k] for k in (peer, "neither", "missing", "unchecked"))):
        raise ValueError("incomplete pre-gain evidence before interruption")
    for mode in ("independent", "continuous"):
        edge = row["standalone"]["edges"][mode][row["cut"]]
        if not edge[first]["before_level"] < .02 <= edge[peer]["before_level"]:
            raise ValueError(f"{mode} decoding did not confirm the first disconnected port")
    return dict(first=first, frames=frames, both_zero=read["both"])


def check_staggered_return(text, row):
    """Require a real one-sided return in the deliberately delayed test."""
    name = row["cut"]
    if name == "both":
        name = "system" if row["mic_first"] else "microphone"
        packet = row["schedule"]["pairs"][name]["payload"]
        raw = row["input"][name]
    else:
        packet = row["schedule"]["pair"]["payload"]
        raw = row["input"]
    slow, fast, mask = ("left", "right", 1) if row["right_first"] else ("right", "left", 2)
    if packet["zero_channels"] != mask:
        raise ValueError("first packet does not isolate the delayed port")
    # Only fall back to the stream total if neither per-packet trace
    # identifies this clock decision.
    rejected, = re.findall(rf"^{name} packet sizes: \d+ raw frames, (\d+) rejected frames,", text, re.M)
    clock = packet["clock"]
    if clock == "rejected" or (clock is None and int(rejected) != 0):
        raise ValueError("clock acceptance of first packet not established")
    end = raw["start"] + raw["frames"]
    delays = {}
    residual = {}
    run = packet["run"]
    for mode in ("independent", "continuous"):
        edge = row["standalone"]["edges"][mode][name]
        if edge["end"] != end:
            raise ValueError("raw and mixed return positions differ")
        early, late = edge[fast], edge[slow]
        frames = late["aligned_delay"] - early["aligned_delay"]
        if frames <= 0 or late["center_delta"] <= early["center_delta"]:
            raise ValueError(f"{mode} decoding did not confirm the delayed port")
        delays[mode] = frames
        residual[mode] = late["center_delta"] - early["center_delta"] - run["frames"]
    return dict(source=name, delayed=slow, clock_evidence="packet" if clock else "no_rejections",
                rejected_frames=int(rejected), extra_frames=delays, center_minus_raw=residual)


def connect_channels(ports, connect, parallel, delay):
    """Release both clients together and retain both intervals, never a guessed activation time."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    gate = Barrier(2, timeout=3) if parallel else None

    def timed(side):
        if gate is not None:
            gate.wait()
        start = time.monotonic_ns()
        connect(side)
        return start, time.monotonic_ns()

    a, b = ports
    if parallel:
        if delay:
            raise ValueError("parallel return cannot delay one channel")
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = {side: pool.submit(timed, side) for side in ports}
            spans = {side: future.result() for side, future in tasks.items()}
        if max(x for x, _ in spans.values()) >= min(y for _, y in spans.values()):
            raise ValueError("link commands did not overlap")
        return spans
    first = timed(a)
    if delay:
        time.sleep(delay / 1000)
    return {a: first, b: timed(b)}


def capture_links(objects, graph):
    """Map each private input port to the serial of its active link, independent of reused IDs."""
    ports = {o["id"]: o["info"]["props"]["port.name"] for o in objects
             if o["type"] == "PipeWire:Interface:Port"}
    result = {}
    for name, (source, target) in ROUTES.items():
        input_node = graph[target.split(":")[0]][0]
        output_node = graph[source.split(":")[0]][0]
        incoming = [o["info"] for o in objects if o["type"] == "PipeWire:Interface:Link"
                    and o["info"]["input-node-id"] == input_node]
        if len(incoming) != 2:
            raise ValueError("expected two capture links")
        pair = {}
        for side in ("FL", "FR"):
            matches = [link for link in incoming if link["output-node-id"] == output_node
                       and ports[link["input-port-id"]] == target.split(":")[1]+"_"+side
                       and ports[link["output-port-id"]] == source.split(":")[1]+"_"+side]
            if len(matches) != 1 or matches[0]["state"] != "active":
                raise ValueError(f"missing active {name} {side} link")
            pair[side] = int(matches[0]["props"]["object.serial"])
        result[name] = pair
    if len({s for pair in result.values() for s in pair.values()}) != 4:
        raise ValueError("ambiguous capture link serials")
    return result


def active_offsets(log, initial, final, clients, pairs, before_cut):
    """Timestamp notification receipt, which may lag the actual graph transition."""
    active = {}
    for line in log.splitlines():
        serial, ns = map(int, line.split())
        if serial in active or ns <= 0:
            raise ValueError("invalid first active notification")
        active[serial] = ns
    if {s for pair in initial.values() for s in pair.values()} & {
            s for pair in final.values() for s in pair.values()}:
        raise ValueError("capture link serial reused")
    result = {}
    for name, pair in pairs.items():
        result[name] = {}
        for side in ("FL", "FR"):
            old = active.get(initial[name][side])
            new = active.get(final[name][side])
            start, finish = clients[name][side]
            if old is None or new is None or not old < before_cut <= start <= new:
                raise ValueError("missing or stale active notification")
            bounds = pair.get("boundaries", {"first": pair["ports"]})
            offsets = {label: edge["offsets_ns"][side][0]+new-start for label, edge in bounds.items()}
            result[name][side] = dict(from_start_ns=new-start, from_finish_ns=new-finish,
                                      from_cycles_ns=offsets)
    return result


def restore_links(routes, row, connect):
    """Only reorder the return, leaving startup and removal unchanged."""
    ports = ("FR", "FL") if row.get("right_first") else ("FL", "FR")
    order = routes[::-1] if row.get("mic_first") else routes
    clients = {}
    for name in order:
        delay = row.get("channel_delay_ms", 0) if name == order[-1] else 0
        clients[name] = connect(*ROUTES[name], ports=ports, delay=delay)
    return clients


def trial(cli, portal, fps, row, *, relink=False, profile=False, standalone=False, hold_ms=120,
          cut="microphone", observer=None):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        (root / "video").mkdir(mode=0o700)
        config = HERE / "pipewire-audio.conf"

        if profile:
            marker = "{ name = libpipewire-module-metadata }"
            template = config.read_text()
            config = root / "profile.conf"
            config.write_text(template.replace(marker, marker + "\n    { name = libpipewire-module-profiler }"))

        def start(args, env, log=sp.DEVNULL, *, stdin=sp.DEVNULL):
            proc = sp.Popen(args, cwd=root, env=env, stdin=stdin, stdout=log, stderr=log)
            if proc.stdin:
                stack.callback(proc.stdin.close)
            stack.callback(stop, proc)
            return proc

        def run(env, *args):
            return sp.check_output(args, env=env, cwd=root, timeout=5, text=True)

        def server(config, directory, remote):
            env = dict(os.environ, XDG_RUNTIME_DIR=str(directory), XDG_CONFIG_HOME=str(directory),
                       PIPEWIRE_REMOTE=remote, PIPEWIRE_RUNTIME_DIR=str(directory), LC_ALL="C")
            daemon = start(["pipewire", "-c", config], env)
            wait_for(daemon, (directory / remote).is_socket)
            return env

        def nodes(env):
            return {o["info"]["props"]["node.name"]: (o["id"], o["info"]["props"]["object.serial"])
                    for o in json.loads(run(env, "pw-dump")) if o["type"] == "PipeWire:Interface:Node"}

        pressure = "attempt" in row
        if pressure:
            from probe_pressure import prepare
            from worker_trace_pair import frame_count
            row["stage"] = "load"
            load = prepare(row, stack, root)
            cpus, progress, encoder = load
            row["capture_cpu"] = cpus[0]
            row["encoder_cpu"] = cpus[1] if encoder else None
        row["stage"] = "servers"
        audio = server(config, root, REMOTE)
        if row.get("fixed_quantum"):
            run(audio, "pw-metadata", "-r", REMOTE, "-n", "settings", "0", "clock.force-quantum", "512")
        video = server(VIDEO, root / "video", "pipewire-0")
        pattern = nodes(video)["studio-mock"][0]
        mic = nodes(audio)["tone-mic"]

        def link(source, target, *opts):
            for side in ("FL", "FR"):
                run(audio, "pw-link", *opts, source+"_"+side, target+"_"+side)

        def reconnect(source, target, *, ports, delay):
            def connect_side(side):
                run(audio, "pw-link", source+"_"+side, target+"_"+side)

            spans = connect_channels(ports, connect_side, row.get("parallel_channels", False), delay)
            if delay:
                row["channel_delay_ns"] = spans[ports[1]][0] - spans[ports[0]][1]
            return spans

        # Some SPA versions keep both audiotestsrc nodes at 440 Hz.
        # Feed independently generated 660 Hz stereo through the monitor.
        row["stage"] = "playback"
        tone = root / "playback.wav"
        with wave.open(str(tone), "wb") as out:
            out.setparams((2, 2, 48000, 0, "NONE", ""))
            period = b"".join(struct.pack("<h", round(4096*math.sin(math.tau*660*n/48000)))*2
                              for n in range(800))
            out.writeframes(period * (60*45))
        player = start(["pw-play", "--target", "0", tone], audio)
        source = wait_for(player, lambda: nodes(audio).get("pw-play"))
        run(audio, "pw-cli", "set-param", str(source[0]), "PortConfig", PORTS.replace("Input", "Output"))
        link("pw-play:output", "test-output:playback")
        folder = root / "first"
        log = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
        edited = row.get("aac_edits", False)
        scenario = "trace-segments" if standalone else "retry-fixed-mic"
        if edited:
            scenario = "trace-edits" if standalone else "retry-fixed-mic-edits"
        collision = row.get("final_collision", False)
        early = row.get("stop_on_retry", False) or collision
        if early:
            scenario += "-stop"
        cancel = row.get("cancel_retry", False)
        if cancel:
            scenario += "-cancel"
        seconds = 2 if standalone else SECONDS
        proc = start(["dbus-run-session", "--", portal, cli, str(pattern), str(seconds),
                      scenario, folder, "1", f"720p{fps}"], audio, log, stdin=sp.PIPE if early or cancel else sp.DEVNULL)

        def wait(read, seconds=10):
            end = time.monotonic() + seconds
            while proc.poll() is None and time.monotonic() < end:
                result = read()
                if result:
                    return result
                time.sleep(.02)
            raise RuntimeError("recording exited early or graph timeout")

        preserved = None
        startup_points = []
        startup_links = {}
        startup_task = None

        def connect(previous=None):
            nonlocal preserved, startup_task
            def ready():
                graph = nodes(audio)
                if set(NODES) <= graph.keys() and graph[NODES[1]][1] != previous:
                    return graph
            graph = wait(ready)
            if previous is not None:
                inventory(folder, True)
                preserved = snapshot(folder)
            if graph["tone-mic"] != mic:
                raise ValueError("synthetic microphone changed")
            for name in NODES:
                run(audio, "pw-cli", "set-param", str(graph[name][0]), "PortConfig", PORTS)

            def video_ports():
                def ports(flag, name):
                    return [s.strip() for s in run(video, "pw-link", flag).splitlines()
                            if s.strip().startswith(name+":")]
                target, = wait(lambda: ports("-i", "ruststudio-probe"))
                source, = ports("-o", "studio-mock")
                return source, target

            # Resolve the video names before measuring even for a zero gap.
            prepared = video_ports() if "startup_video_gap_ms" in row else None
            if row.get("startup_profile"):
                row["stage"] = "startup-worker"
                startup_task = capture_task(json.loads(run(audio, "pw-dump")), graph)
                startup_handle = stack.enter_context(startup_task.open("rb", buffering=0))
                startup_points.append(sample(startup_handle))
            link("test-output:monitor", "ruststudio-system:input")

            def mic_link(port):
                source, target = ROUTES["microphone"]
                run(audio, "pw-link", source+"_"+port, target+"_"+port)

            if "startup_mic_first" in row:
                first = row["startup_mic_first"]
                second = "FR" if first == "FL" else "FL"
                if row.get("startup_profile"):
                    row["stage"] = "startup-links"
                    startup_links.update(connect_channels((first, second), mic_link,
                                                          row["startup_parallel"], 0))
                    startup_points.append(sample(startup_handle))
                else:
                    mic_link(first)
                    if not row["startup_delay_ms"]:
                        mic_link(second)
            else:
                link(*ROUTES["microphone"])

            if prepared is None:
                run(video, "pw-link", *video_ports())
            else:
                row["stage"] = "startup-video"
                row["startup_video"] = timed_video_link(
                    startup_links, row["startup_video_gap_ms"], lambda: run(video, "pw-link", *prepared))
            if row.get("startup_delay_ms"):
                # Start video while only one microphone channel is connected.
                start = time.monotonic_ns()
                time.sleep(row["startup_delay_ms"]/1000)
                row["startup_delay_ns"] = time.monotonic_ns() - start
                mic_link(second)
            return graph

        try:
            row["stage"] = "first"
            serial = None
            if not standalone:
                serial = connect()[NODES[1]][1]
                row["stage"] = "publish"
                first = folder / "00001.mp4"
                wait(first.is_file)
                saved = hashlib.sha256(first.read_bytes()).digest()
                row["stage"] = "disconnect"
                link("tone-mic:capture", "ruststudio-mic:input", "-d")
                row["stage"] = "retry"
                if cancel:
                    row["stage"] = "picker"
                    def pending_report():
                        prefix = os.pread(log.fileno(), 1 << 20, 0)
                        if b"Second picker pending." in prefix:
                            return prefix

                    pending = wait(pending_report)
                    preserved = retained_files(folder)
                    if preserved[first.name] != saved or set(NODES).intersection(nodes(audio)):
                        raise ValueError("first file changed or capture still active at picker")
                    send_retry_command(proc, b"cancel\n")
                    row["stage"] = "cancel"
                    if proc.wait(timeout=10) != 1 or retained_files(folder) != preserved:
                        raise ValueError("unexpected cancellation status or interrupted files changed")
                    row["unchanged"] = sorted(preserved)
                    log.seek(0)
                    if os.pread(log.fileno(), len(pending), 0) != pending:
                        raise ValueError("first attempt report changed during cancellation")
                    original, report = cancel_report(log.read(), fps)
                    row.update(report)
                    row["stage"] = "decode-first"
                    initial = inspect(folder, fps, row["submitted"], interrupted=True, edited=edited,
                                      failure=(original, None))
                    if initial["pictures"] != row["saved"]:
                        raise ValueError("incorrect saved picture count after cancellation")
                    check_cancelled_mix(initial["publication"])
                    row["initial"] = initial
                    if edited:
                        from retry_edits import verify_report
                        row["presented"] = verify_report(original, initial["edits"])
                    elif "Linux AAC edits:" in original:
                        raise ValueError("unexpected AAC edit report")
                    row["stage"] = "complete"
                    return
            if profile:
                raw = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
                profiler = sp.Popen(["pw-profiler", "-J", "-r", REMOTE], cwd=root, env=audio,
                                    stdout=raw, stderr=sp.DEVNULL)
                stack.callback(stop, profiler)
            if pressure:
                driver_start = time.monotonic_ns()
            graph = connect(serial)
            if profile:
                row["stage"] = "schedule"
                origin = time.monotonic()
                objects = json.loads(run(audio, "pw-dump"))
                task = capture_task(objects, graph)
                if startup_task is not None and task != startup_task:
                    raise ValueError("capture worker changed during startup")
                if "worker_nice" in row:
                    capture_priority(task, row["worker_nice"], apply=True)
                if pressure:
                    pressure_placement(task, load, apply=True)
                if observer:
                    row["stage"] = "observe-links"
                    original_links = capture_links(objects, graph)
                    events = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
                    watcher = start([observer], audio, events)
                handle = stack.enter_context(task.open("rb", buffering=0))
                time.sleep(max(0, origin + .67 - time.monotonic()))
                points = [sample(handle)]
                if pressure and encoder:
                    first_count = frame_count(progress)
                time.sleep(max(0, origin + .92 - time.monotonic()))
                points.append(sample(handle))
            elif relink:
                time.sleep(row.get("collision_cut_ms", 920) / 1000)
            split = None
            if relink:
                row["stage"] = "relink"
                routes = tuple(ROUTES) if cut == "both" else (cut,)
                if observer:
                    before_cut = time.monotonic_ns()
                for name in routes:
                    source, target = ROUTES[name]
                    ports = ("FR", "FL") if row.get("cut_first") == "FR" else ("FL", "FR")
                    spans = connect_channels(ports, lambda side: run(
                        audio, "pw-link", "-d", source+"_"+side, target+"_"+side),
                        False, row.get("cut_delay_ms", 0))
                    if standalone and cut in ROUTES:
                        row["cut_delay_ns"] = spans[ports[1]][0] - spans[ports[0]][1]
                if profile and not standalone:
                    split = [sample(handle)]
                start = time.monotonic_ns()
                time.sleep(hold_ms / 1000)
                row["hold_ns"] = time.monotonic_ns() - start
                if split is not None:
                    split.append(sample(handle))
                clients = restore_links(routes, row, reconnect)
            elif profile:
                time.sleep(.12)
            if profile:
                points.append(sample(handle))
                time.sleep(.25)
                if pressure and encoder:
                    row["external_frames"] = frame_count(progress) - first_count
                    if row["external_frames"] <= 0:
                        raise ValueError("no encoder progress during worker samples")
                points.append(sample(handle))
                objects = json.loads(run(audio, "pw-dump"))
                if observer:
                    row["stage"] = "restored-links"
                    restored_links = capture_links(objects, graph)
                    if watcher.poll() is not None:
                        raise RuntimeError("link observer failed")
                    stop(watcher)
                    events.seek(0)
                    notifications = events.read()
                if capture_task(objects, graph) != task:
                    raise ValueError("changed capture worker")
                if "worker_nice" in row:
                    capture_priority(task, row["worker_nice"])
                if pressure:
                    pressure_placement(task, load)
            if relink:
                if nodes(audio)["tone-mic"] != mic:
                    raise ValueError("microphone replaced during relink")
            if early:
                row["stage"] = "stop-retry"
                wait((root / "recovered" / "00001.mp4").is_file)
                if collision:
                    output = root / "recovered"
                    wait((output / "00002.partial.mp4").is_file)
                    first_digest = hashlib.sha256((output / "00001.mp4").read_bytes()).digest()
                    with (output / "00002.mp4").open("xb") as occupied:
                        occupied.write(b"existing")
                time.sleep(.35)
                send_retry_command(proc, b"\n")
            row["stage"] = "finish"
            if proc.wait(timeout=20) != int(collision):
                raise RuntimeError("recorder failed")
            if pressure:
                driver_end = time.monotonic_ns()
            if pressure and encoder:
                if encoder.poll() is not None:
                    raise ValueError("external encoder stopped during recording")
                stop(encoder)
            if player.poll() is not None:
                raise ValueError("playback stopped during recording")
            log.seek(0)
            text = log.read()
            row["stage"] = "report"
            if standalone:
                if "Retry after " in text or text.count("Software preflight:") != 1:
                    raise ValueError("unexpected retry in traced control")
                row.update(take_report(text, fps, seconds))
            else:
                if snapshot(folder) != preserved or hashlib.sha256(first.read_bytes()).digest() != saved:
                    raise ValueError("published segment changed")
                if collision:
                    row["stage"] = "verify-collision"
                    inspect_collision(text, output, fps, row, first_digest, edited)
                    row["stage"] = "complete"
                    return
                row.update(retry_report(text, fps, early=early))
                initial_text, _, text = text.partition("Retry after ")
                row["stage"] = "decode-first"
                row["initial"] = inspect(folder, fps, row["submitted"], interrupted=True, edited=edited)
            if relink:
                row["stage"] = "gap"
                if cut == "both":
                    gaps = {k: dropout(text, row, k) for k in ROUTES}
                    row["gaps"] = gaps
                    row["input"] = {k: input_gap(text, gaps[k], k) for k in ROUTES}
                    row["gap"] = combined_gap(text, row, gaps, standalone)
                else:
                    row["gap"] = dropout(text, row, cut)
                    row["input"] = input_gap(text, row["gap"], cut)
            output = folder if standalone else root / "recovered"
            row["stage"] = "decode"
            shared = None
            single_take = row if standalone and relink and cut in ROUTES else None
            if standalone and (not relink or single_take is not None):
                from stall_profile import shared_frames
                shared = shared_frames(text, row["mix_frames"])
            row["standalone" if standalone else "retry"] = inspect(
                output, fps, row["retry_frames"], gap=row.get("gap"), cut=cut, gaps=row.get("gaps"),
                retry=not standalone, history=row.get("tail_history", False), edited=edited, shared=shared)
            if shared is not None:
                row["startup"] = startup_report(text, row)
                row["startup_advice"] = check_startup_advice(text, row["startup"])
            if standalone and edited:
                from retry_edits import verify_report
                row["presented"] = verify_report(text, row["standalone"]["edits"])
            elif standalone and "Linux AAC edits:" in text:
                raise ValueError("unexpected AAC edits on traced take")
            if not standalone:
                row["budget"] = retry_budget(row, fps)
                if edited:
                    from retry_edits import verify_report
                    row["presented"] = [verify_report(initial_text, row["initial"]["edits"]),
                                        verify_report(text, row["retry"]["edits"])]
                elif "Linux AAC edits:" in initial_text or "Linux AAC edits:" in text:
                    raise ValueError("unexpected AAC edit report")
                if relink:
                    row["commands"] = retry_commands(clients, routes, row)
            if profile:
                row["stage"] = "profile"
                profiler.send_signal(signal.SIGINT)
                if profiler.wait(timeout=3):
                    raise RuntimeError("profiler exit")
                raw.seek(0)
                trace = (text, row["input"]) if standalone and relink else None
                continuous = (text, row) if standalone and not relink else None
                events = (notifications, original_links, restored_links, before_cut) if observer else None
                records = json.load(raw)
                row["schedule"] = schedule(records, graph, points, relink, traced=trace, cut=cut,
                                           clients=clients if trace else None, split=split,
                                           link_events=events, continuous=continuous, single_take=single_take)
                if startup_points:
                    row["stage"] = "startup-cycles"
                    row["schedule"]["startup"] = startup_schedule(
                        text, row, records, graph, [*startup_points, points[0]], startup_links)
                if pressure:
                    row["stage"] = "driver-window"
                    row["schedule"]["extended"] = recording_window(
                        text, row["schedule"], records, graph, points, driver_start, driver_end, shared, take=row)
                if observer:
                    row["active"] = row["schedule"].pop("active")
                    if row.get("fixed_quantum") and any(row["schedule"][k]["quanta"] != [512] for k in ROUTES):
                        raise ValueError("expected only 512-frame audio driver cycles")
            if standalone and row.get("cut_delay_ms"):
                row["stage"] = "channel-cut"
                row["staggered_cut"] = check_staggered_cut(row)
            if standalone and row.get("channel_delay_ms"):
                row["stage"] = "channel-return"
                row["staggered"] = check_staggered_return(text, row)
            row["stage"] = "complete"
        except Exception as error:
            if not standalone:
                status = proc.poll()
                if isinstance(error, (BrokenPipeError, sp.CalledProcessError)) and status is None:
                    try:
                        status = proc.wait(timeout=2)
                    except sp.TimeoutExpired:
                        pass
                log.seek(0)
                row["exit"] = retry_exit(log.read(), status, error)
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--relink", action="store_true", help="briefly disconnect an audio input on retry")
    parser.add_argument("--profile", action="store_true", help="observe retry xrun and worker counters")
    controls = parser.add_mutually_exclusive_group()
    controls.add_argument("--pressure-trial", type=int, choices=range(1, 9),
                          help="continuous recording with pinned capture and optional external encoder")
    controls.add_argument("--trace-continuous", type=int, choices=(0, 19),
                          help="record both routes without relinking at capture worker nice 0 or 19")
    parser.add_argument("--startup-mic-first", choices=("FL", "FR"),
                        help="choose the first microphone link in a continuous recording")
    parser.add_argument("--startup-profile", action="store_true",
                        help="observe capture counters before startup links and match the first driver cycles")
    parser.add_argument("--startup-parallel", action="store_true",
                        help="release both microphone links together during --startup-profile")
    parser.add_argument("--startup-video-gap-ms", type=int, choices=(0, 12, 24),
                        help="resolve video ports early and wait from the later microphone command completion")
    parser.add_argument("--startup-delay-ms", type=int, choices=(0, 96), default=0,
                        help="defer the other microphone link until this long after connecting video")
    parser.add_argument("--trace-take", action="store_true",
                        help="trace a separate two-second recording with profiler and brief relink")
    parser.add_argument("--hold-ms", type=int, choices=(110, 120, 145),
                        help="disconnect duration for the separate traced recording (default 120)")
    parser.add_argument("--cut", choices=(*ROUTES, "both"),
                        help="interrupt this input during the short cut (default microphone)")
    parser.add_argument("--cut-first", choices=("FL", "FR"),
                        help="first port to disconnect on a traced single input (default FL)")
    parser.add_argument("--cut-delay-ms", type=int, choices=(0, 32), default=0,
                        help="pause between disconnecting the two ports on a traced single input")
    parser.add_argument("--mic-first", action="store_true", help="reconnect the microphone first after a dual cut")
    parser.add_argument("--right-first", action="store_true", help="submit FR before FL on each input (parallel execution order is measured)")
    parser.add_argument("--channel-delay-ms", type=int, choices=(0, 32), default=0,
                        help="pause between the two return links on the last input")
    parser.add_argument("--fixed-quantum", action="store_true",
                        help="force and verify 512-frame periods on the isolated audio server during link observation")
    parser.add_argument("--parallel-channels", action="store_true",
                        help="start both channel link commands together for each returning input")
    parser.add_argument("--tail-history", action="store_true",
                        help="compare AAC decoder history in the final file of a dual-input retry")
    parser.add_argument("--aac-edits", action="store_true",
                        help="verify edited traced or retry MP4s against their video cuts and continuous AAC")
    parser.add_argument("--stop-on-retry", action="store_true",
                        help="send Enter after the first recovered segment and check finalization time")
    parser.add_argument("--cancel-retry", action="store_true",
                        help="cancel the replacement picker after hashing the interrupted output")
    parser.add_argument("--collision-cut-ms", type=int, choices=(640, 920, 1180),
                        help="wait before cutting one retry input with --final-collision --relink")
    parser.add_argument("--final-collision", action="store_true",
                        help="occupy the second replacement filename before sending Enter")
    parser.add_argument("--link-observer", type=Path,
                        help="time first active callbacks for both inputs on the private traced graph")
    args = parser.parse_args()
    continuous = args.trace_continuous is not None or args.pressure_trial is not None
    if continuous and (args.relink or args.profile or args.trace_take or args.stop_on_retry
                       or args.final_collision or args.cancel_retry):
        parser.error("--trace-continuous runs a separate uninterrupted recording")
    if args.startup_video_gap_ms is not None and not args.startup_profile:
        parser.error("--startup-video-gap-ms requires --startup-profile")
    if args.startup_parallel and not args.startup_profile:
        parser.error("--startup-parallel requires --startup-profile")
    if args.startup_profile and (args.trace_continuous != 0 or args.startup_delay_ms):
        parser.error("--startup-profile requires --trace-continuous 0 without a delayed link")
    if (args.startup_mic_first or args.startup_delay_ms) and args.trace_continuous is None:
        parser.error("startup microphone controls require --trace-continuous")
    if args.fixed_quantum and not args.link_observer:
        parser.error("--fixed-quantum requires --link-observer")
    if args.link_observer and not (args.trace_take and args.cut == "both"):
        parser.error("--link-observer requires --trace-take --cut both")
    if args.collision_cut_ms is not None and not (args.final_collision and args.relink):
        parser.error("--collision-cut-ms requires --final-collision --relink")
    if args.final_collision and (args.stop_on_retry or args.trace_take or args.profile or args.cancel_retry
                                 or args.cut == "both" or args.parallel_channels or args.right_first
                                 or args.channel_delay_ms):
        parser.error("--final-collision allows only a single standard input cut")
    if args.cancel_retry and (args.stop_on_retry or args.trace_take or args.relink or args.profile):
        parser.error("--cancel-retry cannot record or profile a replacement")
    if args.stop_on_retry and args.trace_take:
        parser.error("--stop-on-retry requires a second take")
    if args.aac_edits and args.tail_history:
        parser.error("--aac-edits cannot be combined with --tail-history")
    if args.tail_history and not (args.relink and args.cut == "both"):
        parser.error("--tail-history requires --relink --cut both")
    if (args.cut_first or args.cut_delay_ms) and (not args.trace_take or args.cut == "both"):
        parser.error("cut order and delay require --trace-take with a single input")
    if args.parallel_channels and args.channel_delay_ms:
        parser.error("--parallel-channels cannot delay a channel")
    if (args.right_first or args.channel_delay_ms or args.parallel_channels) and not (args.relink or args.trace_take):
        parser.error("channel return options require --relink or --trace-take")
    if args.mic_first and args.cut != "both":
        parser.error("--mic-first requires --cut both")
    if args.cut and not (args.relink or args.trace_take):
        parser.error("--cut requires --relink or --trace-take")
    if args.hold_ms is not None and not args.trace_take:
        parser.error("--hold-ms requires --trace-take")
    if args.trace_take and (args.profile or args.relink):
        parser.error("--trace-take already includes profiling and relinking")
    failures = 0
    for fps in (30, 60):
        row = dict(fps=fps, relink=args.relink or args.trace_take, traced=args.trace_take or continuous, stage="start")
        if args.pressure_trial is not None:
            row.update(recording_pressure(args.pressure_trial))
        elif continuous:
            row["worker_nice"] = args.trace_continuous
            if args.startup_profile:
                row.update(startup_profile=True, startup_parallel=args.startup_parallel)
                if args.startup_video_gap_ms is not None:
                    row["startup_video_gap_ms"] = args.startup_video_gap_ms
            row.update(startup_mic_first=args.startup_mic_first or "FL", startup_delay_ms=args.startup_delay_ms)
        if args.final_collision:
            row["final_collision"] = True
            if args.relink:
                row["collision_cut_ms"] = args.collision_cut_ms or 920
        if args.cancel_retry:
            row["cancel_retry"] = True
        if args.stop_on_retry:
            row["stop_on_retry"] = True
        if args.aac_edits:
            row["aac_edits"] = True
        if row["relink"]:
            row["cut"] = args.cut or "microphone"
            if args.trace_take and args.cut != "both":
                row.update(cut_first=args.cut_first or "FL", cut_delay_ms=args.cut_delay_ms)
            row.update(right_first=args.right_first, channel_delay_ms=args.channel_delay_ms)
            if args.cut == "both":
                row["mic_first"] = args.mic_first
                row["tail_history"] = args.tail_history
            row["hold_ms"] = args.hold_ms or 120
            row["parallel_channels"] = args.parallel_channels
            if args.link_observer:
                row["fixed_quantum"] = args.fixed_quantum
        try:
            trial(args.cli.resolve(strict=True), args.portal.resolve(strict=True), fps, row,
                  relink=row["relink"], profile=args.profile or row["traced"], standalone=row["traced"],
                  hold_ms=args.hold_ms or 120, cut=args.cut or "microphone",
                  observer=args.link_observer.resolve(strict=True) if args.link_observer else None)
        except Exception as error:
            row.update(error=type(error).__name__, reason=str(error)[:200])
            failures += 1
        print("::notice::RECORD " + json.dumps(row, separators=(",", ":")), flush=True)
    raise SystemExit(failures)
