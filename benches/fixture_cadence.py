"""Check 200 ms recurrence in strictly matched shared skips of one 128-frame packet."""
from collections import Counter

PACKET = 128
RATE = 48_000
STEP = RATE // 5
TRACKS = ("system", "microphone")


def cadence(starts):
    """Adjacent gaps only. Keep one-period runs distinct from skips of several periods."""
    previous = None
    exact = multiples = longest = run = 0
    phases = Counter()
    for start in starts:
        if type(start) is not int or start < 0 or previous is not None and start <= previous:
            raise ValueError("unordered mix starts")
        phases[start % STEP] += 1
        distance = None if previous is None else start-previous
        run = run+1 if distance == STEP else 1
        if distance == STEP:
            exact += 1
        if distance is not None and distance % STEP == 0:
            multiples += 1
        longest = max(longest, run)
        previous = start
    return dict(events=len(starts), intervals=max(0, len(starts)-1), exact=exact, multiples=multiples,
                longest=longest, most_same_phase=max(phases.values(), default=0))


def evidence(take, name):
    track = take["cycles"][name]
    edges = [e for e in take["fixture_steps"][name]["edges"] if "gap" in e]
    gaps = track["gaps"]
    for i, (gap, edge) in enumerate(zip(gaps, edges, strict=True)):
        if (edge["gap"] != i or edge["offset"] != gap["frames"] or edge["prior"] != gap["prior_frames"]
                or edge["wait_ns"] != gap["wait_ns"] or edge["xrun_delta"] != gap["xrun_delta"]):
            raise ValueError("inconsistent raw packet evidence")
    result = {}
    end = total = 0
    for loss in track["mix_returns"]:
        a, b = loss["start"], loss["end"]
        if not end <= a < b <= RATE*60:
            raise ValueError("invalid mixer range")
        total += b-a
        end = b
        if "gap" not in loss or b-a != PACKET or loss["last_status"] != "visible":
            continue
        i = loss["gap"]
        if type(i) is not int or not 0 <= i < len(gaps):
            raise ValueError("invalid gap index")
        g, e = gaps[i], edges[i]
        if (g["start"] != a or g["frames"] != PACKET or g["shared_frames"] != PACKET
                or not g.get("aligned") or g["returning"] != g["before"]+2
                or e["prior"] != PACKET or e["width"] != PACKET
                or e["accepted"] is not True or e["late_frames"] != 0):
            continue
        returning = g["return_window"]["returning"]
        if not returning or not returning["in_worker"]:
            continue
        result[a] = (g, e)
    if total != take["capture"][name]:
        raise ValueError("incomplete mixer intervals")
    return result


def summarize(take):
    """Never pool different takes or infer periodicity from a failed profiler."""
    if (take["stage"] != "complete" or "discontinuity" in take or not take.get("locks")
            or take["temporary"]["switch"] != [128]*3 or take["capture"]["frames"] != 1800
            or not take.get("labelled_switch") or any(take["rejections"][n]["omitted"] for n in TRACKS)):
        raise ValueError("need complete locked short-period capture")
    system, mic = (evidence(take, name) for name in TRACKS)
    starts = []
    for row, mix in zip(take["source_blocks"]["mix"], take["cycles"]["system"]["mix_returns"], strict=True):
        a = row["start"]
        if (a, row["end"], row.get("gap")) != (mix["start"], mix["end"], mix.get("gap")):
            raise ValueError("source labels moved relative to the mix")
        if a not in system or a not in mic:
            continue
        left, edge = system[a]
        right, peer = mic[a]
        if row["packet"] != edge["packet"]:
            raise ValueError("source packet changed")
        if (left["returning"] != right["returning"] or row["source_skip"] != PACKET
                or edge["source_skip"] != PACKET or row["before_delta"] != 0 or row["after_delta"] != 0):
            continue
        starts.append(dict(start=a, returning=left["returning"],
                           xruns=[g["xrun_delta"] for g in (left, right)],
                           waits_ns=[g["wait_ns"] for g in (left, right)],
                           packet=edge["packet"], mic_packet=peer["packet"]))
    if len(starts)*PACKET > take["capture"]["both"]:
        raise ValueError("shared skips exceed joint loss")
    report = cadence([r["start"] for r in starts])
    report.update(rows=starts, other_shared_frames=take["capture"]["both"]-len(starts)*PACKET)
    return report


def verify_rejections(take, name, *, period=PACKET):
    """Check the saved decision on each side of a gap against the full rejection list."""
    sizes = take["input_sizes"][name]
    count = sizes["packets"]
    trace = take["rejections"][name]
    steps = take["fixture_steps"][name]
    if (type(period) is not int or period not in (PACKET, 2*PACKET)
            or type(count) is not int or count <= 0 or count != steps["packets"]
            or sizes["min_frames"] != period or sizes["max_frames"] != period
            or sizes["raw"] != count*period or trace["omitted"] or trace["omitted_frames"]):
        raise ValueError("incomplete fixed packet inventory")
    rejected = {}
    last = -1
    for row in trace["rows"]:
        packet = row["packet"]
        if type(packet) is not int or not last < packet < count or row["frames"] != period:
            raise ValueError("invalid rejection order or size")
        rejected[packet] = []
        last = packet
    if len(rejected)*period != sizes["rejected_frames"]:
        raise ValueError("inconsistent rejected frame count")
    edges = [e for e in steps["edges"] if "gap" in e]
    previous = 0
    for i, (edge, decisions) in enumerate(zip(edges, trace.get("gap_packets", []), strict=True)):
        index = edge["packet"]
        if (type(index) is not int or not previous < index < count or decisions["packet"] != index
                or ("following" in decisions) != (index+1 < count)):
            raise ValueError("inconsistent gap decisions")
        previous = index
        for role, packet in (("prior", index-1), ("returning", index), ("following", index+1)):
            if packet == count:
                continue
            decision = decisions[role]
            accepted = packet not in rejected
            late = decision["late_frames"]
            if (decision["accepted"] is not accepted
                    or decision["rejection"] != ("absent" if accepted else "matched")
                    or (accepted and (type(late) is not int or not 0 <= late <= period))
                    or (not accepted and late is not None)
                    or role == "returning" and (accepted is not edge["accepted"] or late != edge["late_frames"])):
                raise ValueError("gap admission disagrees with rejection trace")
            if not accepted:
                rejected[packet].append(dict(gap=i, role=role))
    if any(row["neighbors"] != rejected[row["packet"]] for row in trace["rows"]):
        raise ValueError("incorrect rejection neighbors")
    return sum(bool(neighbors) for neighbors in rejected.values())


def frame_intervals(rows):
    """Classify exact multiples of nominal 25 and 30 fps periods, on both clocks."""
    bins = dict(both=0, only_25=0, only_30=0, neither=0, different_cycles=0)
    for a, b in zip(rows, rows[1:]):
        distance = b["start"]-a["start"]
        ticks = b["returning"]-a["returning"]
        if distance <= 0 or ticks <= 0:
            raise ValueError("non-advancing mixer or driver position")
        if distance != ticks*PACKET:
            bins["different_cycles"] += 1
            continue
        at25 = distance % (RATE//25) == 0
        at30 = distance % (RATE//30) == 0
        key = {(True, True): "both", (True, False): "only_25",
               (False, True): "only_30", (False, False): "neither"}[at25, at30]
        bins[key] += 1
    return bins


def compare(takes):
    """Review a matched three-load run. Never join events across recordings."""
    from worker_trace_pair import NODES

    results = []
    loads = set()
    setup = None
    for take in takes:
        fps = take["extra_encoder_fps"]
        if fps is not None and (type(fps) is not int or fps not in (25, 30)):
            raise ValueError("unexpected encoder rate")
        if fps in loads or take["extra_encoder"] is not (fps is not None):
            raise ValueError("duplicate or inconsistent load")
        loads.add(fps)
        cpus = take["allowed"]
        config = (cpus, "node_logs" in take)
        if (setup is not None and setup != config or type(cpus) is not int or cpus < 2
                or take["locks"] != sorted(NODES) or take["player_request"] != "256/48000"
                or take["release"]["frames"] != 256 or len(take["files"]) != 7):
            raise ValueError("different capture configuration")
        setup = config
        worker = take["worker"]
        cycles = worker["cycles"]
        if (type(cycles) is not int or cycles <= 0 or worker["period_changes"] != 0
                or worker["periods"] != [dict(frames=PACKET, cycles=cycles)]
                or any(type(x) is not int or x < 0 for x in worker["xruns"])
                or worker["xruns"] != [take["cycles"][n]["worker_xruns"] for n in TRACKS]):
            raise ValueError("inconsistent capture clock")
        encoded = 0
        if fps is not None:
            priority = take["priority"]
            encoded = priority["frames"]
            if (type(encoded) is not int or encoded <= 0 or priority["encoder_nice"] != 0
                    or priority["capture_nice"] != 0 or priority["encoder_policy"] != "other"):
                raise ValueError("unexpected encoder workload")
        elif "priority" in take:
            raise ValueError("unexpected external encoder")
        expected = f"allowed={cpus} encoded={encoded} load_us="
        load = take["external"]
        if not load.startswith(expected) or not load[len(expected):].isdecimal():
            raise ValueError("inconsistent external CPU report")
        cpu = int(load[len(expected):])
        if bool(cpu) != bool(encoded):
            raise ValueError("no encoder progress")
        associated = [verify_rejections(take, name) for name in TRACKS]
        result = summarize(take)
        rows = result.pop("rows")
        shared = 0
        for a in take["cycles"]["system"]["mix_returns"]:
            for b in take["cycles"]["microphone"]["mix_returns"]:
                shared += max(0, min(a["end"], b["end"])-max(a["start"], b["start"]))
        if type(shared) is not int or shared != take["capture"]["both"]:
            raise ValueError("joint loss differs from actual intersections")
        phases = frame_intervals(rows)
        verified = sum(b["start"]-a["start"] == STEP and b["returning"]-a["returning"] == STEP//PACKET
                       for a, b in zip(rows, rows[1:]))
        results.append(dict(fps=fps, encoded=encoded, encoder_cpu_us=cpu, shared_frames=shared,
                            worker_xruns=worker["xruns"], exact_with_75_cycles=verified,
                            nominal_frame_intervals=phases,
                            both_xrun=sum(all(x is not None and x > 0 for x in r["xruns"]) for r in rows),
                            rejected_near_gaps=associated, rejected=[len(take["rejections"][n]["rows"]) for n in TRACKS], **result))
    if loads != {None, 25, 30}:
        raise ValueError("expected three encoder loads")
    return results


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs=3, help="individual successful full_hd_capture JSON reports")
    args = parser.parse_args()
    try:
        report = compare(json.loads(path.read_text()) for path in args.files)
    except (KeyError, ValueError, IndexError, TypeError, AttributeError, OSError):
        parser.error("invalid or incomplete three-load recording reports")
    print(json.dumps(report, indent=2))
