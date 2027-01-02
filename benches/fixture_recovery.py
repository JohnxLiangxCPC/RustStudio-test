"""Recheck the first joint AAC tone windows against recorded mixer coverage."""
from audio_gaps import file_ranges
from fixture_cadence import RATE, TRACKS
from recording_content import LEAD_IN, SHORT, check_boundaries, tone_recovery

STABLE = 5 * SHORT


def lengths(segments, edited):
    """Keep one Linux lead-in and exclude duplicated AAC history from all cuts."""
    if type(edited) is not bool:
        raise ValueError("missing AAC edit mode")
    result = []
    carry = 0
    for row, pictures in zip(segments, [300]*6+[1], strict=True):
        count = row["audio_packets"]
        if (type(count) is not int or count <= 0 or type(row["video_packets"]) is not int
                or row["video_packets"] != pictures):
            raise ValueError("invalid segment counts")
        samples = pictures*(RATE//30)
        if edited:
            leading = 3072-carry if result else 0
            carry += count*1024-samples
            if any(type(row[k]) is not int or row[k] != v for k, v in
                   (("leading", leading), ("padding", carry), ("presented", samples))):
                raise ValueError("invalid edited segment")
        elif any(k in row for k in ("leading", "padding", "presented")):
            raise ValueError("unexpected edit details")
        result.append(samples if edited else count*1024)
    check_boundaries(segments)
    return result


def first_clear(gaps, start, stop):
    """Find the first uninterrupted 50 ms using half-open per-input losses."""
    cursor = start
    for a, b in gaps:
        if a >= cursor+STABLE:
            break
        cursor = max(cursor, b)
    return cursor-start if cursor+STABLE <= stop else None


def check_delay(saved, expected):
    if saved != expected or any(v is not None and type(v) is not int for v in saved.values()):
        raise ValueError("inconsistent recovery delay")


def recovery(take):
    """Call only after validating the pause and both raw gap lists with pause_coverage."""
    cuts = take["aac_cuts"]
    sizes = lengths(take["files"], cuts["edited"])
    start = take["audio_server_pause"]["mix_interval"][1]
    stop = min(60*RATE, start+RATE)
    report = cuts["pause_recovery"]
    if (type(report["start"]) is not int or report["start"] != start
            or type(report["checked_frames"]) is not int or report["checked_frames"] != stop-start):
        raise ValueError("inconsistent recovery interval")
    tracks = take.get("cycles") or take["packets"]
    gaps = {n: [(r["start"], r["end"]) for r in tracks[n]["mix_returns"]] for n in TRACKS}
    gaps["both"] = sorted(gaps["system"]+gaps["microphone"])
    mixer = {n: first_clear(rows, start, stop) for n, rows in gaps.items()}
    check_delay(report["mixer"], mixer)
    output = dict(mixer=mixer)
    for mode in ("independent", "continuous"):
        row = report[mode]
        flags = row["flags"]
        limit = (stop-start)//SHORT
        if any(type(flags[side][n]) is not str or len(flags[side][n]) > limit
               for side in ("left", "right") for n in TRACKS):
            raise ValueError("invalid tone trace")
        delay = tone_recovery(flags)
        check_delay(row["delay"], delay)
        joint = delay["both"]
        checked = limit if joint is None else (joint+STABLE)//SHORT
        if len(flags["left"]["system"]) != checked:
            raise ValueError("incomplete or excess tone windows")
        files = missing = None
        if joint is not None:
            a = start+joint
            files = file_ranges(sizes, LEAD_IN+a, STABLE)
            missing = {n: sum(max(0, min(y, a+STABLE)-max(x, a)) for x, y in gaps[n]) for n in TRACKS}
        if (row["files"] != files or files is not None
                and any(type(f[k]) is not int for f in row["files"] for k in ("start", "frames"))):
            raise ValueError("incorrect recovery presentation range")
        output[mode] = dict(delay=delay, files=files, missing=missing)
    return output
