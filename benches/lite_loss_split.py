"""Rebuild per-source published loss from independent Lite mixer traces."""
from audio_gaps import input_publications, mix_losses, shared_publication, traced_ending_frames


def loss_split(part, mix, saved):
    """Clip half-open missing spans on the captured mix, without AAC lead or padding."""
    coverage = mix["coverage"]
    mixed = coverage["mixed_frames"]
    if coverage["preroll_frames"] or not 0 < saved < mixed:
        raise ValueError("expected a confirmed prefix and a later unconfirmed mix")
    totals, intervals = loss_ranges(part, mix)
    missing = mix["missing"]
    both = totals["both"]
    lines = part.splitlines()
    reported = input_publications(lines, missing)
    reported["both"] = shared_publication(lines, both)
    counts = {}
    for name, spans in intervals.items():
        inside = sum(max(0, min(end, saved)-start) for start, end in spans)
        outside = totals[name]-inside
        bounds = reported.get(name)
        if totals[name] and bounds != dict(minimum=inside, maximum=inside):
            raise ValueError(f"{name} report lacks exact counts for the verified cut")
        counts[name] = dict(saved=inside, outside=outside)
    counts["either"] = {key: counts["system"][key]+counts["microphone"][key]-counts["both"][key]
                        for key in ("saved", "outside")}
    # Suppress only the deliberately disconnected microphone tail. A system
    # gap in the same interval is still an independently measured drop.
    stop = mixed-mix["ending_frames"]["microphone"]
    if not 0 < stop < saved:
        raise ValueError("expected microphone loss crossing the confirmed cut")
    counts["other_microphone"] = dict(saved=counts["microphone"]["saved"]-(saved-stop),
                                     outside=counts["microphone"]["outside"]-(mixed-saved))
    return counts


def loss_ranges(part, mix):
    """Validate both inputs and reconstruct the simultaneous intervals once per scan."""
    mixed = mix["coverage"]["mixed_frames"]
    missing = mix["missing"]
    totals = {key: missing.get(key.title(), 0) for key in ("system", "microphone")}
    both = missing.get("Both inputs", 0)
    # A preview can have a trace of its own. Only the failed take is relevant.
    if part.count("Interrupted deliveries: ") != 1:
        raise ValueError("expected exactly one interrupted recording trace")
    trace = part.split("Interrupted deliveries: ", 1)[1]
    tracks = mix_losses(trace, {k: dict(missing=n) for k, n in totals.items()},
                        both, mixed, check_longest=False, allow_unclassified=True)
    if not tracks or not all(t["complete"] for t in tracks.values()):
        raise ValueError("missing or incomplete mixer trace")
    intervals = {}
    for name, track in tracks.items():
        if traced_ending_frames(track, mixed) != mix["ending_frames"][name]:
            raise ValueError("trace disagrees with terminal input loss")
        intervals[name] = [(s["start"], s["start"]+s["frames"]) for s in track["spans"]]
    intervals["both"] = [(max(a, c), min(b, d)) for a, b in intervals["system"]
                         for c, d in intervals["microphone"] if a < d and c < b]
    totals["both"] = both
    return totals, intervals
