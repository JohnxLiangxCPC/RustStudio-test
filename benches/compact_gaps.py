"""Check compact gap metadata on isolated 48 kHz recordings without inferring xruns."""
import re

from lite_mixer_onsets import mix_origin
from lite_steady_edges import compact_edges
from recording_xruns import gap_edges, gap_history, mixer_report
from recording_xrun_windows import raw_wait_coverage

INPUTS = ("system", "microphone")
WAITS = {"L": "reached", "S": "below", "U": "unavailable"}


def check_tail(rows, expected):
    counts = {key: dict(gaps=0, frames=0) for key in WAITS.values()}
    for row in rows:
        bucket = counts[WAITS[row["wait_class"]]]
        bucket["gaps"] += 1
        bucket["frames"] += row["frames"]
    if counts != expected:
        raise ValueError("compact waits disagree with whole-take counters")
    return counts


def read_track(text, name, sizes):
    pairs, omitted = gap_history(text, name, allow_prefix=True)
    prefix = gap_edges(text, name, {}, pairs)
    total = len(prefix)+omitted
    (packets, gaps, widest), = re.findall(
        rf"^{name} input: (\d+) packets, forward gaps (\d+), widest (\d+) frames,", text, re.M)
    source = dict(packets=int(packets), gaps=int(gaps), widest=int(widest))
    if source["packets"] != sizes["packets"] or source["gaps"] != total:
        raise ValueError("inconsistent compact gap header")
    ids = re.findall(rf"^{name} gap native: (\d+) packet (\d+) driver ", text, re.M)
    previous = 0
    for i, (gap, pair, (index, packet)) in enumerate(zip(prefix, pairs, ids, strict=True)):
        packet = int(packet)
        if int(index) != i or not previous < packet < source["packets"]:
            raise ValueError("unordered prefix delivery")
        previous = packet
        gap.update(packet_index=packet, before=int(pair[0]), after=int(pair[1]))
    tail = compact_edges(text, name, source, prefix, omitted)
    if tail is None or tail["omitted"]:
        raise ValueError("need full compact gap coverage")
    rows = prefix + tail["rows"]
    if max((r["frames"] for r in rows), default=0) != source["widest"]:
        raise ValueError("incorrect widest compact gap")
    for a, b in zip(rows, rows[1:]):
        if a["packet_index"]+1 == b["packet_index"] and a["after"] != b["before"]:
            raise ValueError("adjacent returns disagree on graph clock")
    coverage = raw_wait_coverage(text, name, prefix, omitted)
    if total and coverage is None:
        raise ValueError("missing whole-take wait counters")
    stats = dict(detailed=len(prefix), compact=omitted)
    if coverage:
        stats["waits"] = check_tail(tail["rows"], coverage["omitted"])
    return rows, stats


def partition(ranges, name, rows, prefix):
    """Charge every missing mixer frame once even when a raw timestamp repeats."""
    totals = dict(detailed=0, below=0, reached=0, unavailable=0, ambiguous=0, unmatched=0)
    for part in ranges:
        if name not in part:
            continue
        owners = part[name]["gaps"]
        if not owners:
            key = "unmatched"
        elif len(owners) != 1:
            key = "ambiguous"
        elif owners[0] < prefix:
            key = "detailed"
        else:
            key = WAITS[rows[owners[0]]["wait_class"]]
        totals[key] += part["frames"]
    return totals


def summarize(text, sizes, capture, frames):
    mix_origin(text, INPUTS)
    tracks = {}
    summary = {}
    for name in INPUTS:
        edges, summary[name] = read_track(text, name, sizes[name])
        tracks[name] = dict(gaps=edges)
    total, mix = mixer_report(text, tracks)
    if total != frames or not mix or mix["ranges"] is None or mix["shared"] != capture["both"]:
        raise ValueError("need complete mixer coverage for compact gaps")
    for name, stats in summary.items():
        stats["mix"] = partition(mix["ranges"], name, tracks[name]["gaps"], stats["detailed"])
        if sum(stats["mix"].values()) != capture[name]:
            raise ValueError("inconsistent compact mixer loss")
    return summary
