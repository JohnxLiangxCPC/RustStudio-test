"""Stream a saved dual-input pw-profiler -J capture into five-minute summaries."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re

from recording_xruns import (NODES, gap_edges, gap_history, mixer_report, observe_wake,
                             profile_cycles, ticks, wake_stats)


WINDOW = 300 * 48000
MAX_RECORD = 1 << 20
SPACE = re.compile(r"[ \n\r\t]*")


def records(stream, chunk=65536):
    """Read a single JSON array of objects, including objects spanning reads."""
    decoder = json.JSONDecoder()
    state = "start"
    data = ""
    offset = 0
    while True:
        offset = SPACE.match(data, offset).end()
        if offset == len(data):
            data = stream.read(chunk)
            offset = 0
            if not data:
                if state != "end":
                    raise ValueError("incomplete profiler array")
                return
            continue
        token = data[offset]
        if state == "start" and token == "[":
            state = "first"
        elif state in ("first", "separator") and token == "]":
            state = "end"
        elif state == "separator" and token == ",":
            state = "next"
        elif state in ("first", "next") and token == "{":
            try:
                obj, after = decoder.raw_decode(data, offset)
            except json.JSONDecodeError:
                if len(data) - offset >= MAX_RECORD or not (extra := stream.read(chunk)):
                    raise ValueError("invalid or oversized profiler object") from None
                data = data[offset:] + extra
                offset = 0
                continue
            if after - offset > MAX_RECORD:
                raise ValueError("oversized profiler object")
            yield obj
            state = "separator"
            offset = after
            continue
        else:
            raise ValueError("expected a single profiler array of objects")
        offset += 1


class Track:
    """Keep two adjacent driver snapshots and one window of measured wakes."""

    def __init__(self, name, node, text):
        self.name = name
        self.node = node
        self.pairs, self.omitted = gap_history(text, name, allow_prefix=True)
        self.endpoints = {int(t) for pair in self.pairs for t in pair}
        self.counts = {}
        self.clock = None
        self.previous = None
        self.invalid = False
        self.latest_signal = 0
        self.baseline = None
        self.last = None
        self.missing = 0
        self.windows = []
        self.window = None

    def finish_window(self):
        if self.window is None:
            return
        self.window["wake_stats"] = {
            key: wake_stats(self.observed[key], waits) for key, waits in self.wakes.items()}
        self.windows.append(self.window)
        self.window = None

    def add(self, clock, cycle):
        value = cycle["inputs"].get(self.node)
        if self.clock is None and value is not None:
            self.clock = clock
        if clock != self.clock:
            return
        frame = ticks(cycle["stamp"])
        prior = self.previous
        self.previous = cycle
        if (cycle["driver"] != clock or not cycle["duration"] or cycle["rate"] != "1/48000"
                or (prior and frame <= ticks(prior["stamp"]))):
            self.invalid = True
        # Ignore unrelated trailing observations after the last visible node.
        # A reappearance makes every intervening driver observation relevant.
        if value is None:
            self.missing += 1
            if not self.invalid and frame in self.endpoints:
                self.counts.setdefault(frame, None)
            return
        if self.invalid:
            raise ValueError("invalid driver or discontinuous profiler clock")
        if self.baseline is None:
            self.origin = frame
            self.baseline = self.last = value
        if value < self.last:
            raise ValueError("counter reset inside profile")
        if frame in self.endpoints:
            self.counts[frame] = value
        self.last_frame = frame
        index = (frame - self.origin) // WINDOW
        if index >= 120:
            raise ValueError("profiler span exceeds ten hours")
        if not self.window or index != self.window["index"]:
            self.finish_window()
            self.window = dict(index=index, first_frame=frame-self.origin, visible=0,
                               absent_before=0, xruns=0, unpaired_xruns=0)
            self.observed = Counter()
            self.wakes = dict(flat=[], rise=[], unpaired=[])
        # Bound memory even for bogus profiles with a one-frame quantum.
        if self.window["visible"] >= 500_000:
            raise ValueError("too many observations in one window")
        self.window["visible"] += 1
        self.window["last_frame"] = frame-self.origin
        self.window["absent_before"] += self.missing
        self.missing = 0
        delta = value - self.last
        self.window["xruns"] += delta
        self.last = value
        sample, group, self.latest_signal = observe_wake(cycle, prior, self.node, self.latest_signal)
        if group == "unpaired":
            self.window["unpaired_xruns"] += delta
        self.observed[group] += 1
        if sample["wake_ns"] is not None:
            self.wakes[group].append(sample["wake_ns"])

    def finish(self, text):
        self.finish_window()
        visible = sum(w["visible"] for w in self.windows)
        if visible < 2:
            raise ValueError("insufficient capture samples")
        cycles = visible + sum(w["absent_before"] for w in self.windows)
        counts = {t: n for t, n in self.counts.items() if t <= self.last_frame}
        return dict(cycles=cycles, visible=visible, xruns=self.last-self.baseline,
                    omitted_gaps=self.omitted, gaps=gap_edges(text, self.name, counts, self.pairs), windows=self.windows)


def report(text, items):
    tracks = [Track(name, node, text) for name, node in zip(("system", "microphone"), NODES, strict=True)]
    for clock, cycle in profile_cycles(items):
        for track in tracks:
            track.add(clock, cycle)
    result = {track.name: track.finish(text) for track in tracks}
    result["mix_loss"] = mixer_report(text, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("profiler", type=Path)
    args = parser.parse_args()
    try:
        if args.trace.stat().st_size > 8 << 20:
            parser.error("trace exceeds 8 MiB")
        text = args.trace.read_text(encoding="utf-8")
        with args.profiler.open(encoding="utf-8") as source:
            result = report(text, records(source))
    except (OSError, UnicodeError, RecursionError):
        parser.error("cannot read the trace or profiler JSON")
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
