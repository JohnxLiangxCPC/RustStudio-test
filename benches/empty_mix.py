"""Joint PipeWire EMPTY coverage on the mixer timeline."""


def declared_parts(start, end, system, microphone):
    """Partition a shared interval using the two declarations in mix coordinates."""
    if system is None or microphone is None:
        yield "unknown", start, end
        return
    cuts = sorted({start, end} | {x for x in (*system, *microphone) if start < x < end})
    for left, right in zip(cuts, cuts[1:]):
        a = system[0] <= left < system[1]
        b = microphone[0] <= left < microphone[1]
        yield ("neither", "system_only", "microphone_only", "both")[a + 2*b], left, right


def declaration(track, owners, start, end):
    """Only a single covering raw gap can provide a measured declaration."""
    if not owners or len(owners) != 1:
        return None
    index, = owners
    if type(index) is not int or not 0 <= index < len(track["gaps"]):
        raise ValueError("invalid EMPTY gap index")
    gap = track["gaps"][index]
    if not gap["start"] <= start < end <= gap["start"] + gap["frames"]:
        raise ValueError("shared loss outside raw gap")
    if gap["empty"] == "none":
        return 0, 0
    if gap["empty"] != "positioned":
        return None
    span = gap["empty_span"]
    left = gap["start"] + span["offset"]
    return left, left + span["frames"]


def shared_parts(tracks, start, end, inputs):
    return declared_parts(start, end, *(declaration(tracks[name], inputs[name], start, end)
                                        for name in ("system", "microphone")))


def coverage(tracks, mix):
    counts = dict(both=0, system_only=0, microphone_only=0, neither=0, unknown=0)
    for part in mix["ranges"]:
        if "system" not in part or "microphone" not in part:
            continue
        start = part["start"]
        inputs = {name: part[name]["gaps"] for name in ("system", "microphone")}
        for label, a, b in shared_parts(tracks, start, start + part["frames"], inputs):
            counts[label] += b-a
    if sum(counts.values()) != mix["shared"]:
        raise ValueError("incomplete shared EMPTY coverage")
    return counts


def verify_shared(text, counts):
    total = sum(counts.values())
    prefix = "PipeWire EMPTY coverage of "
    expected = [f"{prefix}{total} shared missing mix frames. "
                f"Both inputs {counts['both']}, system only {counts['system_only']}, "
                f"microphone only {counts['microphone_only']}, neither {counts['neither']}, "
                f"unknown {counts['unknown']}."] if total else []
    if [s for s in text.splitlines() if s.startswith(prefix)] != expected:
        raise ValueError("shared EMPTY report disagrees with mixed frames")
