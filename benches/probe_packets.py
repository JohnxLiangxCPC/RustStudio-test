"""Raw device packet counts and rejection-time comparisons, before mixer reads."""
import re


REJECTION_FIELDS = ("consumed", "expired", "holes", "beyond", "equal", "left_differs", "right_differs", "both_differ")


def rejected_positions(output, name, rejected_frames):
    """Partition attempted positions at rejection time, independently of mix losses."""
    rows = re.findall(rf"^{name} rejected positions: (.*)$", output, re.M)
    match = re.fullmatch(r"(\d+) consumed, (\d+) expired, (\d+) holes, (\d+) beyond, (\d+) equal, "
                         r"(\d+) left differs, (\d+) right differs, (\d+) both differ",
                         rows[0]) if len(rows) == 1 else None
    if not match or sum(map(int, match.groups())) != rejected_frames:
        raise ValueError(f"invalid {name} rejected positions")
    return dict(zip(REJECTION_FIELDS, map(int, match.groups()), strict=True))


def packet_sizes(output, name, packets, rejected, accepted):
    """Check raw sizes against both sides of the input clock filter."""
    rows = re.findall(rf"^{name} packet sizes: (.*)$", output, re.M)
    match = re.fullmatch(r"(\d+) raw frames, (\d+) rejected frames, min (\d+), max (\d+), (\d+) changes",
                         rows[0]) if len(rows) == 1 else None
    if not match:
        raise ValueError(f"missing or invalid {name} packet sizes")
    return checked_sizes(name, packets, rejected, accepted, *map(int, match.groups()))


def checked_sizes(name, packets, rejected, accepted, raw, dropped, low, high, changes):
    valid = packets - rejected
    # Both extrema must occur. A change between consecutive packets is
    # possible only for a nonconstant size, even when a stamp was rejected.
    if (not 0 <= rejected < packets < 2**64 or not 1 <= low <= high <= 9600 or not 0 <= changes < packets
            or bool(changes) != (low != high)
            or not (packets - 1) * low + high <= raw <= (packets - 1) * high + low
            or raw != accepted + dropped or not rejected * low <= dropped <= rejected * high
            or not valid * low <= accepted <= valid * high):
        raise ValueError(f"inconsistent {name} packet sizes")
    return dict(raw_frames=raw, rejected_frames=dropped, minimum=low, maximum=high, changes=changes)


def rejected_samples(track):
    """Input-wide comparisons, including positions outside the published prefix."""
    counts = track["rejected_positions"]
    frames = track.get("rejected_frames")
    if (not isinstance(counts, dict) or set(counts) != set(REJECTION_FIELDS)
            or any(type(n) is not int or n < 0 for n in counts.values())
            or type(frames) is not int or sum(counts.values()) != frames):
        raise ValueError("invalid rejected position counts")
    different = counts["left_differs"] + counts["right_differs"] + counts["both_differ"]
    comparable = counts["equal"] + different
    return dict(comparable=comparable, different=different, unavailable=frames-comparable)


def attach_packets(row, text, name, packets, rejected, host):
    """Keep packet and frame counts together, without exporting raw timing or samples."""
    if " packet sizes:" not in text:
        if " rejected positions:" in text:
            raise ValueError("rejected positions require packet sizes")
        return
    if host or "coverage" not in row:
        raise ValueError("packet sizes require device clock coverage")
    sizes = packet_sizes(text, name, packets, rejected, row["coverage"]["accepted"])
    row["packet_sizes"] = sizes
    row["packet_counts"] = dict(raw=packets, rejected=rejected)
    if " rejected positions:" in text:
        row["rejected_positions"] = rejected_positions(text, name, sizes["rejected_frames"])
