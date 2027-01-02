"""Audit recorder decisions independently of profiler continuity on fixed-period takes."""
from fixture_cadence import PACKET, RATE, TRACKS, verify_rejections
from numbered_returns import FRAMES


def labelled_blocks(take, *, period=PACKET):
    """Only the system route carries exact stereo source labels."""
    inventory = take["source_blocks"]["runs"]
    count = take["input_sizes"]["system"]["packets"]
    if type(period) is not int or period not in (PACKET, 2*PACKET):
        raise ValueError("unsupported playback period")
    count *= period//PACKET
    if not 0 < len(inventory) <= 256 or not 0 < count <= FRAMES//PACKET:
        raise ValueError("invalid label count")
    result = []
    for width, length, first in inventory:
        if width != period or type(length) is not int or not 0 < length <= count-len(result):
            raise ValueError("invalid block size")
        if first in ("zero", "unknown"):
            result.extend([first]*length)
        elif type(first) is int and 0 <= first <= FRAMES-length*PACKET:
            result.extend(first+i*PACKET for i in range(length))
        else:
            raise ValueError("invalid source label")
    if len(result) != count:
        raise ValueError("incomplete source labels")
    return result


def labels(take, *, period=PACKET):
    return [value if type(value) is int else None for value in labelled_blocks(take, period=period)]


def skips(first, second):
    if first is not None and second is not None:
        return second-first-PACKET
    return None


def distinct(rows, misses, *, window=(0, RATE*60)):
    """Count each covered frame once on this track, clipped to the chosen interval."""
    left, right = window
    if type(left) is not int or type(right) is not int or not 0 <= left < right <= RATE*60:
        raise ValueError("invalid rejection window")
    positions = set()
    if len(rows) > 64:
        raise ValueError("too many retained rejections")
    for row in rows:
        a, length = row["start"], row["frames"]
        if type(a) is not int or type(length) is not int or length not in (128, 256):
            raise ValueError("invalid labelled rejection position")
        positions.update(range(max(left, a), min(right, a+length)))
    lost = sum(any(m["start"] <= i < m["end"] for m in misses) for i in positions)
    return dict(positions=len(positions), missing=lost)


def packet_coverage(rows, misses):
    """Check individual overlaps and their union for any negotiated packet size."""
    union = packet_union(rows, misses)
    for row in rows:
        start, size = row["start"], row["frames"]
        left, right = max(0, start), min(RATE*60, start+size)
        overlap = sum(max(0, min(right, m["end"])-max(left, m["start"])) for m in misses)
        if row["mix_overlap"] != overlap:
            raise ValueError("rejected packet disagrees with mix returns")
    return union


def packet_union(rows, misses):
    """Count each rejected position just once, including across repeated deliveries."""
    limit = RATE*60
    if len(rows) > 64:
        raise ValueError("too many retained rejections")
    # Bound storage by the recording duration, even for packets outside the mix.
    covered = bytearray(limit)
    for row in rows:
        start, size = row["start"], row["frames"]
        if type(start) is not int or type(size) is not int or size <= 0:
            raise ValueError("invalid rejected packet range")
        left, right = max(0, start), min(limit, start+size)
        if left < right:
            covered[left:right] = b"\x01"*(right-left)
    missing = sum(covered.count(1, m["start"], m["end"]) for m in misses)
    return dict(positions=covered.count(1), missing=missing)


def verify_mix(text, traces, tracks, *, coverage=distinct):
    """Independently reconstruct the CLI's union from the two raw packet inventories."""
    result = {}
    for name, label in zip(TRACKS, ("System audio", "Microphone"), strict=True):
        prefix = label+" rejected packet"
        lines = [s for s in text.splitlines() if s.startswith(prefix)]
        trace = traces[name]
        expected = []
        if trace["omitted"]:
            expected = [f"{prefix} overlap unavailable (incomplete trace)."]
        elif trace["rows"]:
            counts = result[name] = coverage(trace["rows"], tracks[name]["mix_returns"])
            expected = [f"{prefix}s covered {counts['positions']} distinct frame positions within the recording. "
                        f"Of these, {counts['missing']} were missing from this input in the mix."]
        if lines != expected:
            raise ValueError("rejected positions disagree with mix coverage")
    return result


def _repeat_line(prefix, packet, prior, repeat):
    return (f'{prefix} at packet {packet}: preceding gap {prior["missing"]} '
            f'of {prior["positions"]} frames missing, repeated position '
            f'{repeat["missing"]} of {repeat["positions"]} frames missing.')


def verify_packet_repeats(text, traces, tracks):
    """Use per-delivery snapshots to identify equal-size triples in negotiated audio."""
    result = {}
    for name, label in zip(TRACKS, ("System audio", "Microphone"), strict=True):
        trace, track = traces[name], tracks[name]
        prefix = label+" repeat coverage"
        lines = [line for line in text.splitlines() if line.startswith(prefix)]
        if trace["omitted"]:
            if lines:
                raise ValueError("repeat coverage requires complete rejections")
            continue
        summary = trace.get("repeated_returns", {})
        count = summary.get("reported", 0)
        snapshots = summary.get("snapshots", {})
        events = snapshots.get("rows", [])
        if snapshots.get("omitted") or len(events) != count:
            raise ValueError("incomplete repeat delivery snapshots")
        rejected = {row["packet"]: row for row in trace["rows"]}
        rows = result[name] = []
        expected = []
        for event in events:
            packet, size = event["packet"], event["frames"]
            row = rejected.get(packet)
            if (not row or row["frames"] != size or row.get("start_step") != 0 or row["reasons"]
                    or packet-1 in rejected or packet-2 in rejected):
                raise ValueError("invalid rejected repeat delivery")
            links = [link["gap"] for link in row["neighbors"] if link["role"] == "following"]
            if len(links) != 1 or not 0 <= links[0] < len(trace.get("gap_packets", [])):
                raise ValueError("missing unique gap before rejected repeat")
            i = links[0]
            pair, gap = trace["gap_packets"][i], track["gaps"][i]
            if (pair["packet"] != packet-1 or not pair["prior"]["accepted"]
                    or not pair["returning"]["accepted"] or pair.get("following", {}).get("accepted") is not False
                    or gap["frames"] != size or gap["prior_frames"] != size or gap["start"]+size != row["start"]):
                raise ValueError("inconsistent repeat gap")

            def coverage(start):
                left, right = max(start, 0), min(start+size, RATE*60)
                lost = sum(max(0, min(m["end"], right)-max(m["start"], left)) for m in track["mix_returns"])
                return dict(positions=max(0, right-left), missing=lost)

            prior, repeat = coverage(gap["start"]), coverage(row["start"])
            if repeat["missing"] != row["mix_overlap"]:
                raise ValueError("inconsistent repeat loss")
            rows.append(dict(packet=packet, gap=i, prior=prior, repeat=repeat))
            expected.append(_repeat_line(prefix, packet, prior, repeat))
        if lines != expected:
            raise ValueError("inconsistent negotiated repeat coverage")
    return result


def verify_repeat_mix(text, take, tracks, *, period=PACKET):
    """Rebuild both sides of an equal-width repeat on a fixed-period route."""
    result = {}
    for name, label in zip(TRACKS, ("System audio", "Microphone"), strict=True):
        verify_rejections(take, name, period=period)
        trace = take["rejections"][name]
        track = tracks[name]
        prefix = label+" repeat coverage"
        lines = [line for line in text.splitlines() if line.startswith(prefix)]
        expected = []
        rows = result[name] = []
        for r in trace["rows"]:
            if r["reasons"] or r.get("start_step") != 0:
                continue
            for link in r["neighbors"]:
                if link["role"] != "following":
                    continue
                index = link["gap"]
                gap = track["gaps"][index]
                pair = trace["gap_packets"][index]
                if (gap["frames"] != period or not pair["prior"]["accepted"]
                        or not pair["returning"]["accepted"]):
                    continue
                if gap["start"]+period != r["start"]:
                    raise ValueError("repeat position differs from gap end")
                prior = distinct([gap], track["mix_returns"])
                repeat = distinct([r], track["mix_returns"])
                rows.append(dict(packet=r["packet"], gap=index, prior=prior, repeat=repeat))
                expected.append(_repeat_line(prefix, r["packet"], prior, repeat))
        if lines != expected or len(rows) != trace.get("repeated_returns", {}).get("reported", 0):
            raise ValueError("inconsistent repeat mix coverage")
    return result


def review(take):
    stage = take["stage"]
    if stage == "complete" and "discontinuity" not in take:
        tracks = take["cycles"]
    elif (stage == "profile" and "discontinuity" in take
          or stage in ("temporary player", "cycles") and take.get("discontinuity", {}).get("scope") == "input_ticks"):
        tracks = take["packets"]
    else:
        raise ValueError("missing recorder evidence")
    period = take.get("numbered_period", PACKET)
    if take["capture"]["frames"] != 1800:
        raise ValueError("expected a complete minute of labelled packets")
    if "numbered_period" in take:
        if (take["locks"] != [] or take.get("labelled_switch") or take["quantum"] is not None
                or take["temporary_player"] is not None or take["player_frames"] != period
                or take["player_request"] != f"{period}/{RATE}" or "rejoin" in take):
            raise ValueError("expected a single unlocked player")
    elif not take["labelled_switch"] or not take["locks"]:
        raise ValueError("expected locked labelled packets")
    result = dict(stage=stage)
    for name in TRACKS:
        near = verify_rejections(take, name, period=period)
        stride = period//PACKET
        source = labels(take, period=period) if name == "system" else None
        count = take["input_sizes"][name]["packets"]
        edges = {}
        last = 0
        for edge in take["fixture_steps"][name]["edges"]:
            index = edge["packet"]
            if type(index) is not int or not last < index < count:
                raise ValueError("misordered packet steps")
            edges[index] = edge
            last = index
        intervals = []
        end = total = 0
        for loss in tracks[name]["mix_returns"]:
            a, b = loss["start"], loss["end"]
            if type(a) is not int or type(b) is not int or not end <= a < b <= 60*RATE:
                raise ValueError("invalid mix coverage")
            total += b-a
            end = b
            intervals.append((a, b))
        if total != take["capture"][name]:
            raise ValueError("incomplete mix coverage")
        rows = []
        for row in take["rejections"][name]["rows"]:
            p, start = row["packet"], row["start"]
            if type(start) is not int or abs(start) >= 2**64:
                raise ValueError("invalid relative position")
            overlap = sum(max(0, min(b, start+period)-max(a, start)) for a, b in intervals)
            if overlap != row["mix_overlap"]:
                raise ValueError("wrong rejected range overlap")
            # Unlisted edges in a complete compressed trace have ordinary steps.
            edge = edges.get(p)
            step = cycle = None
            if p:
                step = period+edge["offset"] if edge else period
                cycle = edge["cycle"] if edge else period
                if any(type(x) is not int or abs(x) >= 2**64 for x in (step, cycle)):
                    raise ValueError("invalid clock steps")
            if (row.get("start_step"), row.get("cycle_step")) != (step, cycle):
                raise ValueError("rejection and independent packet clocks disagree")
            event = dict(packet=p, start_step=step, cycle_step=cycle, mix_overlap=overlap,
                         neighbors=row["neighbors"])
            if source is not None:
                left, right = p*stride, (p+1)*stride
                before = skips(source[left-1], source[left]) if p else None
                after = skips(source[right-1], source[right]) if p+1 < count else None
                for index, delta in ((p, before), (p+1, after)):
                    if ((index in edges and edges[index]["source_skip"] != delta)
                            or (index not in edges and delta)):
                        raise ValueError("rejected source step disagrees with labels")
                event.update(skip_before=before, skip_after=after)
            rows.append(event)
        result[name] = dict(rejected=len(rows), near_gaps=near, rows=rows)
    if "rejected_mix" in take:
        # Old reports contain per-packet overlap only. Never sum those counts.
        expected = {n: distinct(take["rejections"][n]["rows"], tracks[n]["mix_returns"])
                    for n in TRACKS if result[n]["rejected"]}
        saved = take["rejected_mix"]
        if saved != expected or any(type(v) is not int for counts in saved.values() for v in counts.values()):
            raise ValueError("inconsistent saved rejection coverage")
        result["rejected_mix"] = expected
    return result


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        result = review(json.loads(args.file.read_text()))
    except (KeyError, ValueError, TypeError, OSError, IndexError, AttributeError):
        parser.error("invalid or incomplete recorder report")
    print(json.dumps(result, indent=2))
