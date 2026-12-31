"""Compare the Lite copy action with isolated PipeWire link changes and the saved MP4."""
import argparse
from itertools import groupby
import json
from pathlib import Path
import re
import time

from linux_cut_relink import interrupt
from recording_content import SHORT, weak_stereo_windows

LABELS = {"system": "System audio", "microphone": "Microphone"}
CASES = {
    "mic": ["microphone"],
    "mic-first": ["microphone", "system", "microphone"],
    "system-first": ["system", "microphone", "system"],
}


def worker_timing(text):
    """Keep optional dispatch counters separate for each side of a retry."""
    prefix = "Lite worker timing ns"
    rows = [line for line in text.splitlines() if line.startswith(prefix)]
    if not rows:
        return None
    if len(rows) != 1 or not re.fullmatch(prefix+r"(?: [0-9]{1,20}){6}", rows[0]):
        raise ValueError("invalid worker timing row")
    values = list(map(int, rows[0][len(prefix):].split()))
    lifetime, recording = values[:3], values[3:]
    if (not 0 < recording[0] < lifetime[0] or not recording[1]
            or any(a > b for a, b in zip(recording, lifetime, strict=True))):
        raise ValueError("inconsistent worker timing counters")
    return dict(lifetime=lifetime, recording=recording)


def marker_counts(text, order, action, *, traced=False):
    prefix = f"Lite {action} Input timestamp gaps"
    rows = [line for line in text.splitlines() if line.startswith(prefix)]
    if len(rows) != 2 or (" gap trace:" in text) != traced:
        raise ValueError("expected two copied sources and the requested trace mode")
    result = {}
    for name, label in LABELS.items():
        prefix = f"Lite {action} Input timestamp gaps  ·  {label}  ·  "
        row, = [line.removeprefix(prefix) for line in rows if line.startswith(prefix)]
        counts = re.match(r"(\d+) before mixing, widest (\d+) frames  ·  ", row)
        if not counts:
            raise ValueError("missing raw gap counts")
        total, widest = map(int, counts.groups())
        markers = [field for field in row.split("  ·  ") if "stream pause" in field]
        number = order.count(name)
        if markers != ([f"{number} with a PipeWire stream pause"] if number else []):
            raise ValueError(f"unexpected {name} pause count, expected {number}, observed {markers}")
        if total < number or (total > 0) != (widest > 96):
            raise ValueError("inconsistent pause and timestamp counts")
        result[name] = dict(marked=number, gaps=total, widest=widest)
    return result


def copied(text, order, *, traced=False):
    result = marker_counts(text, order, "copied", traced=traced)
    for name, entry in result.items():
        missing, = re.findall(rf"^Lite {name} missing (\d+) frames$", text, re.M)
        longest = re.findall(rf"^Lite {name} longest (\d+) frames from (\d+)$", text, re.M)
        if len(longest) != int(int(missing) > 0) or (entry["marked"] and not longest):
            raise ValueError("missing saved gap bounds")
        entry["missing"] = int(missing)
        if longest:
            width, start = map(int, longest[0])
            if not 0 < width <= int(missing):
                raise ValueError("invalid longest gap")
            entry.update(start=start, width=width)
    return result


def decoded(weak, windows, order, report):
    """Find sustained stereo drops independently, then compare the longest mix gap per input."""
    events = []
    unavailable = set()
    for name in LABELS:
        left, right = (set(weak[name][side]) for side in ("left", "right"))
        unavailable.update(left | right)
        spans = []
        for _, seq in groupby(enumerate(sorted(left & right)), lambda p: p[1]-p[0]):
            bins = [b for _, b in seq]
            if len(bins) < 5:
                continue
            if not 12 <= len(bins) <= 32:
                raise ValueError(f"unexpected {name} drop length")
            first, end = bins[0], bins[-1]+1
            peer, = set(LABELS)-{name}
            if any((first+end)//2 in side for side in weak[peer].values()):
                raise ValueError("other source weak during interruption")
            events.append((first, end, name))
            spans.append((first, end))
        if len(spans) != order.count(name):
            raise ValueError(f"unexpected {name} stereo drop count")
        if spans:
            start = report[name]["start"]
            end = start + report[name]["width"]
            if not any(max(abs(a*SHORT-start), abs(b*SHORT-end)) <= 2*SHORT for a, b in spans):
                raise ValueError(f"{name} longest mixer gap differs from decoded sound")
    events.sort()
    if [name for _, _, name in events] != order:
        raise ValueError("decoded interruptions in wrong order")
    previous = 0
    for first, end, _ in events + [(windows, windows, None)]:
        if not any(unavailable.isdisjoint(range(i, i+5)) for i in range(previous, first-4)):
            # Keep the same five-window requirement. Distinguish a short interval
            # from an interval split by additional one-sided weak windows.
            longest = current = 0
            for i in range(previous, first):
                current = 0 if i in unavailable else current+1
                longest = max(current, longest)
            counts = [sum(previous <= i < first for i in set(weak[name][side]))
                      for name in ("system", "microphone") for side in ("left", "right")]
            raise ValueError(f"no stable stereo recovery in [{previous},{first}) of {windows} bins, "
                             f"longest {longest}/5, weak system L/R {counts[:2]}, mic L/R {counts[2:]}")
        previous = end
    return [[a, b] for a, b, _ in events]


def capture(row, folder, proc, log, wait, graph, dump, link, inspect):
    order = CASES[row["lite_pauses"]]
    row.update(stage="lite-links", order=order, links=[])
    partial = wait(lambda: next(folder.glob("*/00001.partial.mp4"), None))
    start = time.monotonic_ns()
    for index, name in enumerate(order):
        remaining = start+350_000_000+480_000_000*index-time.monotonic_ns()
        if remaining <= 0:
            raise ValueError("link change missed")
        time.sleep(remaining/1e9)
        if proc.poll() is not None:
            raise ValueError("Lite exited before link change")
        offset = time.monotonic_ns()-start
        op = interrupt("relink-"+name, graph, dump, link)
        row["links"].append([offset, op["disconnect_ns"], op["detached_ns"], op["reconnect_ns"]])
    row["stage"] = "lite-save"
    code = proc.wait(timeout=12)
    log.seek(0)
    text = log.read()
    if code or "Lite copied the saved mix counts and offsets without a path." not in text:
        raise ValueError(f"Lite copy or save failed (exit {code})")
    if set(folder.iterdir()) != {partial.parent}:
        raise ValueError("unexpected recording directories")
    saved, = re.findall(r"^Lite saved (\d+) frames$", text, re.M)
    stop, = re.findall(r"^Lite stop to final MP4: (\d+) us$", text, re.M)
    row.update(stage="lite-report", stop_us=int(stop), pictures=int(saved))
    row["inputs"] = copied(text, order)
    from pipewire_audio import graph_markers
    for name, details in row["inputs"].items():
        counts = graph_markers(text, name, details["gaps"])
        if counts.get("pause_marked") != details["marked"]:
            raise ValueError(f"{name} pause markers disagree with the Lite clipboard")
        details["unmarked"] = counts["unmarked"]
    row["stage"] = "lite-decode"

    def compare(segments, counts, separate, continuous):
        frames = int(saved)*1600
        if len(segments) != 1 or len(counts) != 1:
            raise ValueError("expected one saved MP4")
        independent = weak_stereo_windows(separate, frames)
        if independent != weak_stereo_windows(continuous, frames):
            raise ValueError("MP4 and extracted AAC disagree")
        row["bins"] = decoded(independent, frames//SHORT, order, row["inputs"])

    output = inspect(partial.parent, 30, int(saved), on_decode=compare)
    if "bins" not in row or output["segments"] != 1:
        raise ValueError("incomplete decode")
    row["windows"] = output["windows"]


def run(lite, portal, case):
    from pipewire_retry_recording import trial
    row = dict(lite_pauses=case)
    trial(lite.resolve(strict=True), portal.resolve(strict=True), 30, row)
    if row["stage"] != "complete":
        raise ValueError("incomplete Lite trial")
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lite", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("case", choices=CASES)
    args = parser.parse_args()
    print(json.dumps(run(args.lite, args.portal, args.case)))
