from collections import Counter
import re

def refresh_totals(output, name, losses, scope="preview"):
    pattern = re.compile(
        rf"{name} {scope} refresh: (unchecked|no_plan|exchanged|busy|no_needed_packets|"
        r"no_clock|empty_read|ends_reached|no_accepted|packet_overflow|unsafe_window|"
        r"(?:system|microphone)_(?:marked|timestamp|limit)) ([1-9]\d*) missing frames")
    counts = {}
    for row in output.splitlines():
        if row.startswith(f"{name} {scope} refresh"):
            if not (match := pattern.fullmatch(row)) or match[1] in counts:
                raise ValueError("invalid preview refresh")
            counts[match[1]] = int(match[2])
    if counts and sum(counts.values()) != sum(s["frames"] for s in losses["spans"]):
        raise ValueError("inconsistent preview refresh coverage")
    return counts


def read_losses(output, name, losses, refresh, scope="preview"):
    """Preserve each read, including misses with no matching raw packet."""
    pattern = re.compile(
        rf"{name} {scope} loss: ([a-z_]+) at (\d+), (\d+) expired, (\d+) hole, (\d+) pending"
        r"(?:, poll (-?\d+) ns, empty (-?\d+) ns, unlocked by (-?\d+) ns from read)?")
    reads = []
    counts = Counter()
    for line in output.splitlines():
        if not line.startswith(f"{name} {scope} loss"):
            continue
        if not (match := pattern.fullmatch(line)) or len(reads) >= 2048:
            raise ValueError("invalid preview loss")
        reason = match[1]
        start, expired, hole, pending = map(int, match.group(2, 3, 4, 5))
        check = None
        if match[6] is not None:
            poll, observed, released = map(int, match.group(6, 7, 8))
            if reason != "no_needed_packets" or not -(2**63) <= poll <= observed <= released <= 0:
                raise ValueError("invalid empty queue clock")
            check = dict(poll_ns=poll, observed_ns=observed, unlocked_by_ns=released)
        size = expired + hole + pending
        if (reason not in refresh or not 0 < size <= 480 - start % 480
                or (reads and reads[-1]["end"] > start)
                or (reads and reads[-1]["start"] // 480 == start // 480 and (
                    reads[-1]["refresh"] != reason or reads[-1].get("empty_check") != check))):
            raise ValueError("invalid preview loss bounds or decision")
        counts[reason] += size
        reads.append(dict(start=start, end=start + size, refresh=reason,
                          expired=expired, hole=hole, pending=pending))
        if check:
            reads[-1]["empty_check"] = check
    if not reads:
        return []
    if counts != refresh:
        raise ValueError("inconsistent preview loss counts")

    def intervals(pairs):
        merged = []
        for a, b in pairs:
            if merged and merged[-1][1] == a:
                merged[-1] = (merged[-1][0], b)
            else:
                merged.append((a, b))
        return merged

    if intervals((r["start"], r["end"]) for r in reads) != intervals(
            (s["start"], s["start"] + s["frames"]) for s in losses["spans"]):
        raise ValueError("preview loss positions disagree with mix")
    return reads


def read_parts(reads):
    for read in reads:
        start = read["start"]
        for kind in ("expired", "hole", "pending"):
            end = start + read[kind]
            if start < end:
                yield start, end, read["refresh"], kind
            start = end
