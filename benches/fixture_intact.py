"""Compare input xruns at a shared gap and nearby intact deliveries without selecting on counters."""
from fixture_admission import labelled_blocks
from fixture_cadence import PACKET, RATE, TRACKS
from fixture_read_labels import at, parse

# The center spans two driver intervals, from the last packet before the
# missing one to the return. Each control uses the same number of intervals.
OFFSETS = dict(earlier=-4, before=-2, after=2, later=4)


class Coverage:
    def __init__(self, take, tracks, text):
        self.period = take["numbered_period"]
        self.tracks = tracks
        self.steps = take["fixture_steps"]
        self.traces = take["rejections"]
        self.blocks = labelled_blocks(take, period=self.period)
        self.reads = parse(text, RATE*60, take["source_blocks"]["mix"])
        self.rejected = {}
        self.irregular = {}
        for name in TRACKS:
            trace = self.traces[name]
            if trace["omitted"] or trace["omitted_frames"]:
                raise ValueError("incomplete comparison inventory")
            self.rejected[name] = {r["packet"] for r in trace["rows"]}
            # Unlisted edges have nominal steps in the complete fixture trace.
            # Changes in label alone need not imply a clock change.
            self.irregular[name] = {
                e["packet"] for e in self.steps[name]["edges"]
                if e["driver"] != self.period or e["cycle"] != self.period or e["offset"]
            }

    def control(self, entry, shift):
        """Test three complete packet positions, including both timing endpoints."""
        n = self.period
        if entry["frames"] != n or shift not in OFFSETS.values():
            raise ValueError("wrong control offset or duration")
        start = entry["start"]+(shift-1)*n
        end = start+3*n
        if start < 0 or end > RATE*60:
            return "outside"
        for name in TRACKS:
            index = entry["indices"][name]
            losses = self.tracks[name]["mix_returns"]
            if not any(m.get("gap") == index and m["start"] == entry["start"]
                       and m["end"] == entry["start"]+n for m in losses):
                return "unmatched"
            if any(m["start"] < end and m["end"] > start for m in losses):
                return "missing"
            pair = self.traces[name]["gap_packets"][index]
            if any(not pair[k]["accepted"] or pair[k]["late_frames"] for k in ("prior", "returning")):
                return "admission"
            # Walk the full path between the control and the corresponding
            # anchor. There is no delivered packet at the missing cycle.
            anchor = pair["packet"]-int(shift < 0)
            first = anchor+shift if shift < 0 else anchor+shift-2
            left, right = min(first, anchor), max(first+2, anchor)
            if left < 0 or right >= self.steps[name]["packets"]:
                return "outside"
            if any(p in self.rejected[name] for p in range(left, right+1)):
                return "admission"
            if any(p in self.irregular[name] for p in range(left+1, right+1)):
                return "timing"
            if name == "system":
                block = first*(n//PACKET)
        # Labels are independent evidence. A zero packet can still have
        # full mixer coverage, so keep it in the xrun comparison.
        label = self.blocks[block]
        exact = (type(label) is int
                 and all(self.blocks[block+j] == label+j*PACKET for j in range(3*n//PACKET))
                 and all(at(self.reads, start+j) == label+j for j in range(3*n)))
        return "continuous" if exact else "covered"


def compare(coverage, entry, i, regular, delta, sample):
    """Return per-cycle charges without treating the first cycle after a gap as part of it."""
    period = coverage.period
    controls = {}
    for name, shift in OFFSETS.items():
        left = i+shift
        if not regular(min(left, i), max(left, i)+2, period):
            controls[name] = dict(state="clock")
            continue
        state = coverage.control(entry, shift)
        row = controls[name] = dict(state=state)
        if state in ("continuous", "covered"):
            waits = sample(left, period)
            row.update(first=delta(left, left+1), second=delta(left+1, left+2),
                       wait_ns={k: waits[k]["wait_ns"] for k in ("server", "capture")} if waits else None)
    return controls
