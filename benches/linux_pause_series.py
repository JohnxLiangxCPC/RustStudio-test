"""Exercise the real Linux gap trace limit on a private stereo input pair."""
import argparse
from itertools import groupby
import json
from pathlib import Path
import re
import time

from linux_cut_relink import interrupt
from linux_cut_stop import stop_and_verify
from probe_relink import ROUTES
from recording_content import SHORT
from recording_xrun_windows import records, report, returning_packets


COUNT = 67
CUT = 33


def capture(row, folder, proc, log, wait, inspect, finished, graph, dump, link):
    row.update(stop_cut=CUT, delay_ms=300, profile="720p30", stage="series", operations=[])
    wait(lambda: (folder / "00001.partial.mp4").is_file())
    start = time.monotonic_ns()
    for i in range(COUNT):
        due = start + 500_000_000 + i*480_000_000
        remaining = due - time.monotonic_ns()
        if remaining <= 0:
            raise ValueError(f"missed link change {i}")
        time.sleep(remaining/1e9)
        if proc.poll() is not None:
            raise ValueError(f"recording ended before link change {i}")
        offset = time.monotonic_ns()-start
        op = interrupt("relink-"+row["pause_series"], graph, dump, link)
        row["operations"].append([offset, op["disconnect_ns"], op["detached_ns"], op["reconnect_ns"]])
    stop_and_verify(row, folder, proc, log, wait, inspect, edited=True, on_stopped=finished)


def bursts(weak, target, windows):
    """Locate interruptions solely in decoded PCM, independently of the trace."""
    peer, = set(ROUTES)-{target}
    silent = weak[target]["left"] & weak[target]["right"]
    any_weak = set().union(*(s for pair in weak.values() for s in pair.values()))
    result = []
    for _, group in groupby(enumerate(sorted(silent)), lambda pair: pair[1]-pair[0]):
        bins = [value for _, value in group]
        if len(bins) < 5:
            continue
        first, end = bins[0], bins[-1]+1
        if not 12 <= end-first <= 32:
            raise ValueError(f"unexpected decoded loss duration at bin {first}")
        if any((first+end)//2 in side for side in weak[peer].values()):
            raise ValueError("other input weak during link interruption")
        result.append([first, end])
    if len(result) != COUNT:
        raise ValueError(f"expected {COUNT} sustained stereo interruptions, got {len(result)}")
    # Five consecutive 10 ms windows with both tones on both channels.
    previous = 0
    for first, end in result + [[windows, windows]]:
        if not any(any_weak.isdisjoint(range(i, i+5)) for i in range(previous, first-4)):
            raise ValueError("missing stable tones before, between or after interruptions")
        previous = end
    return result


def decoded(row):
    spans = {}
    for mode in ("independent", "continuous"):
        weak = {name: dict(left=set(), right=set()) for name in ROUTES}
        for item in row["weak_bins"]:
            if item["decode"] == mode:
                weak[item["source"]][item["side"]].add(item["start"]//SHORT)
        spans[mode] = bursts(weak, row["pause_series"], row["windows"])
    if spans["independent"] != spans["continuous"]:
        raise ValueError("different decoded interruption positions across AAC presentations")
    return spans["continuous"]


def check_trace(text, track, target, spans):
    label = {"system": "System audio", "microphone": "Microphone"}[target]
    gaps = track["gaps"]
    omitted = track["omitted_gaps"]
    summary = track["raw_gap_waits"]["stream_pauses"]
    if len(gaps) != 64 or omitted < COUNT-64 or summary["total"] != COUNT or summary["omitted"] < COUNT-64:
        raise ValueError(f"unexpected marker coverage {summary}, omitted gaps {omitted}")
    hint = (f"{label} stream paused before the returning packet at {COUNT} of {len(gaps)+omitted} "
            "raw timestamp gaps. Check input routing and source availability.")
    if (text.splitlines().count(hint) != 1
            or f"{label} capture wait overlap unavailable (incomplete trace)." not in text.splitlines()
            or f"{label} PipeWire stream pauses marked gaps covering" in text
            or f"{label} pause markers on " in text):
        raise ValueError("missing raw warning or unsupported mixer attribution")
    markers = []
    for i, (gap, packet) in enumerate(zip(gaps, returning_packets(text, target, gaps), strict=True)):
        if "pause" not in packet["reasons"]:
            continue
        first, end = spans[len(markers)]
        center = (first+end)*SHORT//2
        if not gap["start"] <= center < gap["start"]+gap["frames"]:
            raise ValueError(f"decoded loss outside retained timestamp gap {i}")
        markers.append(i)
    if len(markers) != summary["retained"] or len(spans)-len(markers) != summary["omitted"]:
        raise ValueError("decoded losses disagree with retained and omitted markers")
    return markers


def last_pause(text, label, track, span, frames):
    """Check the final raw marker against the last independent stereo dropout."""
    lines = [line for line in text.splitlines() if "last pause-marked raw gap" in line]
    pattern = (rf"{label} last pause-marked raw gap (\d+) starts (\d+) frames \((\d+) ms\) "
               r"from mix start, width (\d+) frames\. Verify in playback\.")
    if len(lines) != 1 or not (match := re.fullmatch(pattern, lines[0])):
        raise ValueError("expected a single raw pause playback hint")
    index, start, ms, width = map(int, match.groups())
    size = len(track["gaps"])
    if (not size + track["raw_gap_waits"]["stream_pauses"]["omitted"] - 1 <= index < size+track["omitted_gaps"]
            or ms != start//48 or not width or start+width > frames):
        raise ValueError("invalid raw pause position or index")
    # The 10 ms tone analysis grid does not resolve individual PCM frames.
    head = start - span[0]*SHORT
    tail = start+width - span[1]*SHORT
    if max(abs(head), abs(tail)) > 2*SHORT:
        raise ValueError("last pause does not align with decoded stereo loss")
    return dict(index=index, start=start, width=width, ms=ms, start_error=head, end_error=tail)


def review(row, text, raw):
    row["stage"] = "series-review"
    target = row["pause_series"]
    measured = report(text, records(raw))
    spans = decoded(row)
    row["marked_indices"] = check_trace(text, measured[target], target, spans)
    row["decoded_bins"] = spans
    label = "System audio" if target == "system" else "Microphone"
    row["last_pause"] = last_pause(text, label, measured[target], spans[-1], row["captured_frames"]*1600)
    row["audio"] = {}
    for name in ROUTES:
        track = measured[name]
        if name != target and track.get("raw_gap_waits", {}).get("stream_pauses", {}).get("total", 0):
            raise ValueError("unexpected stream pause on continuous input")
        row["audio"][name] = {k: track[k] for k in ("cycles", "xruns", "gaps", "omitted_gaps",
                                                    "raw_gap_waits") if k in track}
    row["max_aac_difference"] = max(part["peak"] for part in row["edits"])
    del row["weak_bins"]


def run(cli, portal, target):
    from pipewire_retry_recording import trial

    if target not in ROUTES:
        raise ValueError("unknown isolated input")
    row = dict(pause_series=target)
    trial(cli.resolve(strict=True), portal.resolve(strict=True), 30, row, profile=True)
    if row["stage"] != "complete":
        raise ValueError("series did not complete")
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("target", choices=ROUTES)
    args = parser.parse_args()
    print(json.dumps(run(args.cli, args.portal, args.target)))
