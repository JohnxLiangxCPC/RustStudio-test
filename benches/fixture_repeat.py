"""Count real mixer losses and source skips around repeated 128-frame driver clocks."""
from fixture_admission import distinct, labelled_blocks, review, skips
from fixture_cadence import PACKET, RATE, TRACKS
from fixture_windows import regions
from full_hd_empty_schedule import bounds
from full_hd_repeat_report import audit


def returning_blocks(blocks, packet, *, period=PACKET):
    """Keep the first raw return distinct from the next verifiable source label."""
    packet *= period//PACKET
    end = packet
    while end < len(blocks) and type(blocks[end]) is not int:
        end += 1
    prefix = blocks[packet:end]
    result = dict(first="labelled" if not prefix else prefix[0],
                  zero=prefix.count("zero"), unknown=prefix.count("unknown"))
    key = "first_label_after_packets" if period == PACKET else "first_label_after_blocks"
    result[key] = end-packet if end < len(blocks) else None
    return result


def source_evidence(take, track):
    """Only a complete loss with both neighbouring labels can confirm a raw skip."""
    period = take.get("numbered_period", PACKET)
    blocks = labelled_blocks(take, period=period)
    edges = [row for row in take["fixture_steps"]["system"]["edges"] if "gap" in row]
    if len(edges) != len(track["gaps"]):
        raise ValueError("missing source gap")
    evidence = {}
    for loss, mix in zip(track["mix_returns"], take["source_blocks"]["mix"], strict=True):
        a, b = loss["start"], loss["end"]
        if (mix["start"], mix["end"], mix.get("gap")) != (a, b, loss.get("gap")):
            raise ValueError("labelled mix range moved")
        before, after = mix["before"], mix["after"]
        delta = None if None in (before, after) else after-before-1
        if mix["source_skip"] != delta:
            raise ValueError("incorrect mixer source skip")
        row = evidence[a] = dict(frames=b-a, mix_skip=delta, matched=False)
        if "gap" not in loss:
            continue
        i = loss["gap"]
        if type(i) is not int or not 0 <= i < len(edges):
            raise ValueError("invalid source gap")
        gap = track["gaps"][i]
        edge = edges[i]
        packet = edge["packet"]
        boundary = packet*(period//PACKET)
        prior, current = (v if type(v) is int else None for v in blocks[boundary-1:boundary+1])
        row["return_blocks"] = returning_blocks(blocks, packet, period=period)
        jump = skips(prior, current)
        left = None if None in (before, prior) else before-prior-PACKET+1
        right = None if None in (after, current) else after-current
        if (edge["gap"] != i or mix["packet"] != packet or edge["source_skip"] != jump
                or edge["offset"] != gap["frames"] or (mix["before_delta"], mix["after_delta"]) != (left, right)):
            raise ValueError("raw and mixed source evidence disagree")
        row.update(raw_frames=gap["frames"], raw_offset=gap["start"]-a, raw_skip=jump,
                   before_delta=left, after_delta=right, accepted=edge["accepted"], late_frames=edge["late_frames"])
        row["matched"] = (a == gap["start"] and jump == delta == b-a == gap["frames"]
                          and left == right == 0 and edge["accepted"] is True and edge["late_frames"] == 0)
    return evidence


def matches(evidence):
    return {start for start, row in evidence.items() if row["matched"]}


def empty():
    return dict(frames=0, system_only=0, microphone_only=0, shared=0, labelled_shared=0, labelled_system_only=0)


def partition(zone, tracks, verified, capture):
    """Intersect half-open ranges. Count the common part only once, splitting at every boundary."""
    buckets = {key: empty() for key in ("inside", "outside", "unobserved")}
    windows = {}
    runs = [tracks[n]["mix_returns"] for n in TRACKS]
    cuts = sorted({p for rows in runs for r in rows for p in (r["start"], r["end"])} |
                  {p for a, b, _ in zone for p in (a, b)})
    k = 0
    for a, b in zip(cuts, cuts[1:]):
        while zone[k][1] <= a:
            k += 1
        left, right, key = zone[k]
        if not left <= a < b <= right:
            raise ValueError("missing worker boundary")
        active = [next((r for r in rows if r["start"] <= a < r["end"]), None) for rows in runs]
        system, mic = active
        group = "shared" if system and mic else "system_only" if system else "microphone_only"
        owners = [buckets[key]] if isinstance(key, str) else [buckets["inside"], windows.setdefault(key, empty())]
        for counts in owners:
            counts["frames"] += b-a
            if system or mic:
                counts[group] += b-a
                if system and system["start"] in verified:
                    counts["labelled_"+group] += b-a

    def total(key):
        return sum(row[key] for row in buckets.values())

    shared = total("shared")
    if (shared != capture["both"] or shared+total("system_only") != capture["system"]
            or shared+total("microphone_only") != capture["microphone"]
            or shared+total("system_only")+total("microphone_only") != capture["missing"]):
        raise ValueError("inconsistent independent and shared loss")
    return buckets, windows


def pause_load(take):
    """Keep unforced, unloaded stops separate from measured concurrent encoding."""
    limits = take["audio_server_pause"].get("encoder_cpu")
    if take["extra_encoder"] is False:
        if limits is not None or take["extra_encoder_fps"] is not None:
            raise ValueError("unexpected pause encoder")
        return None
    fps = take["extra_encoder_fps"]
    priority = take.get("priority", {})
    if (take["extra_encoder"] is not True or type(fps) is not int or fps not in (25, 30)
            or not isinstance(limits, dict) or set(limits) != {"inner_ns", "outer_ns"}
            or any(type(n) is not int or n < 0 for n in limits.values())
            or limits["inner_ns"] > limits["outer_ns"]
            or priority.get("encoder_nice") != 0 or priority.get("encoder_policy") != "other"
            or priority.get("capture_nice") != 0 or priority.get("frames", 0) <= 0
            or priority.get("cpu_ns", 0) <= 0):
        raise ValueError("unverified pause encoder")
    return dict(fps=fps, frames=priority["frames"], **limits)


def pause_refusals(take, tracks, start, end):
    """Use raw packet positions, never infer arrival times from a packet index."""
    result = {}
    for name in TRACKS:
        rejected = take["rejections"][name]["rows"]
        counts = distinct(rejected, tracks[name]["mix_returns"], window=(start, end))
        rows = []
        for row in rejected:
            a = row["start"]
            overlap = max(0, min(end, a+row["frames"])-max(start, a))
            rows.append(dict(packet=row["packet"], offset=a-end, overlap=overlap))
        result[name] = dict(rows=rows, **counts)
    if "pre_gain_labels" in take:
        saved = take["pre_gain_labels"]["pause"]["refused"]
        if saved != result["system"]["rows"] or any(type(x) is not int for r in saved for x in r.values()):
            raise ValueError("disagreement with pre-gain refusal positions")
    return result


def pause_coverage(take):
    """Intersect the confirmed server stop with mix positions, independently of xrun timing."""
    review(take)
    tracks = take.get("cycles") or take["packets"]
    hold = take["audio_server_pause"]
    a, b = hold["mix_interval"]
    encoder = pause_load(take)
    if (type(a) is not int or type(b) is not int or not 0 < a < b < RATE*60
            or b-a != hold["confirmed_ticks"] or not 1 <= hold["requested_ms"] <= 100
            or hold["observed_ns"] < hold["requested_ms"]*10**6
            or abs((b-a)*10**9-hold["observed_ns"]*RATE) >= 10**9):
        raise ValueError("invalid private stop interval")
    checks = 0
    for name in TRACKS:
        for gap, (start, stop) in zip(tracks[name]["gaps"], hold["packet_offsets"][name], strict=True):
            left = gap["start"]+gap["driver_minus_raw_start"]-gap["prior_frames"]
            right = gap["start"]+gap["frames"]+gap["driver_minus_raw_end"]
            if (left-start, right-stop) != (a, b):
                raise ValueError("pause disagrees with packet clock")
            checks += 1
    if not checks:
        raise ValueError("no packet anchor for private pause")
    zone = [(0, a, "outside"), (a, b, 0), (b, RATE*60, "outside")]
    evidence = source_evidence(take, tracks["system"])
    buckets, _ = partition(zone, tracks, matches(evidence), take["capture"])
    losses = []
    for start, row in evidence.items():
        overlap = min(b, start+row["frames"])-max(a, start)
        if overlap > 0:
            losses.append(dict(offset=start-a, overlap=overlap, **row))
    result = dict(during=buckets["inside"], remaining=buckets["outside"], anchors=checks, system_losses=losses)
    result["refusals"] = pause_refusals(take, tracks, a, b)
    if encoder is not None:
        result["encoder"] = encoder
    return result


def summarize(take):
    # Require complete worker counter partitions, raw admissions and labelled mix clocks.
    checked = audit(take)
    admission = review(take)
    data = take["discontinuity"]["unaligned"]
    if not data.get("mix_clock"):
        raise ValueError("missing mixer anchor")
    zone = regions(data, data["mix_clock"])
    tracks = take["packets"]
    verified = matches(source_evidence(take, tracks["system"]))
    buckets, windows = partition(zone, tracks, verified, take["capture"])
    rows = []
    for i, (w, paired) in enumerate(zip(data["repeat_details"], take["paired_workers"]["repeats"], strict=True)):
        if any(s["duration"] != PACKET for s in w["steps"]):
            raise ValueError("unexpected driver period")
        sample = bounds(paired["whole"], PACKET)
        rows.append(dict(mix=windows.get(i, empty()), xruns=w["xruns"],
                         waits_ns={n: sample[n]["wait_ns"] for n in ("server", "capture")} if sample else None))
    return dict(continuous_clock=False, repeated_edges=checked["repeated_edges"], mix=buckets,
                xruns={key: checked[key] for key in ("inside", "outside")},
                rejections=[admission[n]["rejected"] for n in TRACKS], windows=rows)


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="locked capture with complete repeated clock evidence")
    parser.add_argument("--pause", action="store_true", help="audit a saved server pause and AAC recovery")
    args = parser.parse_args()
    try:
        take = json.loads(args.file.read_text())
        if args.pause:
            from fixture_recovery import recovery
            result = dict(stage=take["stage"], coverage=pause_coverage(take), recovery=recovery(take))
        else:
            result = summarize(take)
    except (KeyError, AttributeError, ValueError, IndexError, TypeError, OSError):
        parser.error("invalid or incomplete labelled repeat evidence")
    print(json.dumps(result, indent=2))
