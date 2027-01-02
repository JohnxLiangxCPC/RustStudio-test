"""Lite input delivery row checks for isolated tests."""
import re


def check_gap_intervals(output, track, name, prefix):
    """Verify both marginal counts and every available paired observation."""
    marker = f"{prefix} Timestamp gaps by late interval  ·  {name}  ·  "
    rows = [row for row in output.splitlines() if row.startswith(marker)]
    match = re.fullmatch(r"(\d+) at dequeue only, (\d+) at mixer delivery only, "
                         r"(\d+) at both, (\d+) at neither \(over 2 ms late\)",
                         rows[0][len(marker):]) if len(rows) == 1 else None
    if not match:
        raise ValueError(f"invalid {prefix} gap interval row")
    native, delivery, both, neither = map(int, match.groups())
    if (native + delivery + both + neither != track["timestamp_gaps"]
            or native + both != track["dequeue"]["late_with_gap"]
            or delivery + both != track["late_with_gap"]):
        raise ValueError(f"inconsistent {prefix} gap interval totals")
    # At most 64 raw intervals are kept. Every observed pair must fit its
    # own category even when later gaps were omitted from the trace.
    remaining = {(True, False): native, (False, True): delivery,
                 (True, True): both, (False, False): neither}
    for gap in track.get("intervals", []):
        key = gap["late_dequeue"], gap["late_delivery"]
        remaining[key] -= 1
        if remaining[key] < 0:
            raise ValueError(f"inconsistent {prefix} paired gap timing")
    return rows[0].removeprefix(prefix + " ")


def input_delivery_rows(track, name, output, prefix, *, legacy=False):
    expected = []
    graph = track["graph"]
    markers = (f"  ·  {graph['unmarked']} without a discontinuity flag"
               if track["timestamp_gaps"] and "unmarked" in graph else "")
    expected.append(f"Input timestamp gaps  ·  {name}  ·  "
                    f"{track['timestamp_gaps']} before mixing, widest {track['widest_jump']} frames  ·  "
                    f"{graph['driver_matches']} matched PipeWire driver jumps, "
                    f"{graph['unmapped_gaps']} unavailable for comparison{markers}")
    if not legacy and graph.get("pause_marked"):
        expected[-1] += f"  ·  {graph['pause_marked']} with a PipeWire stream pause"
    if not legacy and track["timestamp_gaps"] and "empty_marked" in graph:
        expected[-1] += f"  ·  {graph['empty_marked']} with a PipeWire EMPTY flag"
    if not legacy and "driver_jumps" in graph:
        without = graph["driver_jumps"] - graph["driver_with_gap"]
        mismatch = graph["driver_with_gap"] - graph["driver_matches"]
        if without or mismatch:
            expected[-1] += (f"  ·  Driver jumps without a timestamp gap {without}"
                             f"  ·  Jump size differences over 2 ms {mismatch} (timing only)")
    if not legacy and track["timestamp_gaps"] and "raw_gap_frames" in graph:
        frames = graph["raw_gap_frames"]
        expected[-1] += (f"  ·  {frames['total']} raw gap frames, {frames['joint']} matching both PipeWire clocks"
                         f" (gap count {frames['joint_gaps']})")
        if (empty := graph.get("empty_gap_frames")) and empty["flagged"]:
            expected[-1] += f"  ·  EMPTY-marked gaps span {empty['flagged']} raw frames"
            if empty["located"]:
                expected[-1] += (f"  ·  Known EMPTY positions overlap {empty['overlap']} of "
                                 f"{empty['located']} measured gap frames")
                if coverage := graph.get("empty_coverage"):
                    expected[-1] += (f"  ·  EMPTY coverage of measured gaps  ·  {coverage['full']} full, "
                                     f"{coverage['partial']} partial, {coverage['outside']} outside")
            if empty["located"] < empty["flagged"]:
                expected[-1] += f"  ·  EMPTY extent unknown for {empty['flagged'] - empty['located']} gap frames"
    zeros = graph.get("empty_zero_returns")
    if not legacy and zeros and zeros["packets"]:
        expected[-1] += (f"  ·  First packet entirely zero after {zeros['packets']} of "
                         f"{graph['empty_marked']} EMPTY-marked gaps ({zeros['frames']} raw frames "
                         "before clock acceptance, separate from missing frames)")
    dequeue = track["dequeue"]
    expected.append(f"PipeWire dequeue  ·  {name}  ·  {track['input_packets']} packets, "
                    f"{dequeue['late_intervals']} intervals over 2 ms late "
                    f"({dequeue['late_with_gap']} with timestamp gaps), max excess {dequeue['max_excess_us']} us, "
                    f"max handoff {dequeue['max_handoff_us']} us, backlog {dequeue['backlog_packets']} packets, "
                    f"peak {dequeue['peak_buffers']} buffers")
    if not legacy and any(track.get(k, 0) for k in ("repeated_pts", "backward_pts", "overlaps")):
        expected[-1] += (f"  ·  Repeated starts {track['repeated_pts']}, backward starts {track['backward_pts']}, "
                         f"overlaps over 2 ms {track['overlaps']}")
    if track["timestamp_gaps"] and not legacy:
        expected.append(check_gap_intervals(output, track, name, prefix))
    return expected
