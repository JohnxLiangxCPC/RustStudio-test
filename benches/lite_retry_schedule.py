import argparse
import json
from pathlib import Path
import re

from probe_drivers import verify
from worker_trace_pair import NODES


def capture_phases(records, graph, points):
    from pipewire_retry_recording import worker_intervals

    labels = ("connected", "disconnect", "disconnected")
    if len(points) == 8:
        labels = ("connected", "unlink", "single", "relink", "restored", "disconnect", "disconnected")
    elif len(points) == 6:
        labels = ("connected", "unlink", "single", "disconnect", "disconnected")
    elif len(points) != 4:
        raise ValueError("expected worker samples bracketing each link change")
    phases = worker_intervals(points)
    bounds = [(a[1], b[0]) for a, b in zip(points, points[1:])]
    options = dict(separate="shared", switch=True)
    cycles = verify(records, bounds[0][0], bounds[-1][1], graph, options, sequence=True)
    result = dict(worker={name: dict(elapsed_ns=wall, cpu_ns=cpu, wait_ns=wait, slices=slices)
                          for name, (wall, cpu, wait, slices) in zip(labels, phases, strict=True)})
    for key, node in zip(("system", "microphone"), NODES, strict=True):
        ticks = cycles[key]
        steps = [b["sequence"]-a["sequence"] for a, b in zip(ticks, ticks[1:])]
        if any(delta <= 0 for delta in steps):
            raise ValueError("driver sequence reset during one attempt")
        seen = [node in t["inputs"] for t in ticks]
        if not all(seen) and key == "system":
            raise ValueError("system follower disappeared")
        stages = {}
        for label, (start, end) in zip(labels, bounds, strict=True):
            inside = [t for t in ticks if start <= t["stamp"] <= end]
            counts = [t["inputs"][node] for t in inside if node in t["inputs"]]
            if label in ("connected", "single", "restored") and (len(counts) < 2 or len(counts) != len(inside)):
                raise ValueError(f"incomplete {label} phase")
            if label in ("unlink", "relink") and len(counts) != len(inside):
                raise ValueError("capture follower disappeared during link change")
            if label == "disconnected" and len(inside) < 2:
                raise ValueError("missing post-command driver cycles")
            # Do not bridge absent observations. An increase over such an
            # edge remains unassigned even if both endpoints are in a phase.
            edges = [b["inputs"][node]-a["inputs"][node]
                     for a, b in zip(inside, inside[1:])
                     if b["sequence"] == a["sequence"]+1 and node in a["inputs"] and node in b["inputs"]]
            stages[label] = dict(visible=len(counts), absent=len(inside)-len(counts),
                                 edges=len(edges), xruns=sum(edges) if edges else None)
        driver = options["drivers"][key]
        result[key] = dict(phases=stages, xruns=driver["xruns"], irregular=driver["other_steps"],
                           skipped_cycles=sum(delta-1 for delta in steps),
                           unassigned=driver["xruns"]-sum(p["xruns"] or 0 for p in stages.values()))
    return result


def pair_schedules(records, observations):
    (first, a), (second, b) = observations
    if (a[-1][1] >= b[0][0] or any(first[name][1] == second[name][1] for name in NODES)
            or first["Dummy-Driver"] != second["Dummy-Driver"]):
        raise ValueError("expected disjoint attempts and fresh capture nodes on one driver")
    return [capture_phases(records, graph, points) for graph, points in observations]


def compare_zero_tail(start, zeros, preceding):
    """Compare decoded weak windows with the bounded, pre-gain zero run."""
    out = {}
    for side, frames in zeros.items():
        if not 0 <= frames <= min(2400, start):
            raise ValueError("invalid zero count before microphone gap")
        ends = preceding.get("microphone_"+side, [])
        # A window touching the start without entering the run is outside.
        full = sum(d+480 <= frames for d in ends)
        partial = sum(d < frames < d+480 for d in ends)
        windows = max(0, start//480 - (start-frames+479)//480)
        out[side] = dict(windows=windows, weak_full=full, weak_partial=partial,
                         weak_outside=len(ends)-full-partial)
    return out


def copied_zeros(part):
    prefix = "Lite copied Before final gap  ·  Microphone"
    rows = [line for line in part.splitlines() if line.startswith(prefix)]
    pattern = (prefix + r"  ·  left (\d+), right (\d+) consecutive zero frames "
               r"\(48 kHz, capped at 2400, before volume\)")
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("missing or duplicate pre-gap microphone levels")
    left, right = map(int, match.groups())
    return dict(left=left, right=right)


def pressure_case(pair):
    """Mirror the three placements on the second CPU. Vary nice within each pair."""
    from pipewire_retry_recording import recording_pressure
    if not 1 <= pair <= 6:
        raise ValueError("expected one of six Lite pressure pairs")
    # The CLI benchmark also has two shared/nice-19 rows. Lite already
    # compares worker priorities in successive takes using --low-priority.
    case = recording_pressure(pair if pair <= 3 else pair+2)
    return dict(mode=case["mode"], attempt=case["attempt"])


def pressure_report(row, index):
    mode = row["mode"]
    capture, external = row["capture_cpu"], row["encoder_cpu"]
    progress = row["connected_frames"]
    if (len(progress) != 2 or type(capture) is not int or capture < 0
            or mode not in ("idle", "shared", "separate")):
        raise ValueError("invalid Lite pressure pair")
    if mode == "idle":
        if external is not None or progress != [None, None]:
            raise ValueError("unexpected encoder on idle control")
    elif (type(external) is not int or external < 0 or (capture == external) != (mode == "shared")
          or any(type(n) is not int or n <= 0 for n in progress)):
        raise ValueError("encoder placement or progress mismatch")
    return dict(mode=mode, capture_cpu=capture, encoder_cpu=external, frames=progress[index-1])


def main():
    from pipewire_retry_recording import trial

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop_test", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--reverse", action="store_true", help="exchange the two disconnection delays")
    parser.add_argument("--connected-windows", action="store_true",
                        help="sample connected worker waits every 50 ms and compare with missing input spans")
    parser.add_argument("--trace-loss", action="store_true",
                        help="verify published input totals against both interrupted mixer traces")
    parser.add_argument("--long-retry", action="store_true",
                        help="keep the replacement microphone connected for one more MP4")
    parser.add_argument("--low-priority", choices=(1, 2), type=int,
                        help="lower only this attempt's private capture thread to nice 19")
    parser.add_argument("--first-channel", choices=("FL", "FR"), default="FL",
                        help="disconnect this microphone channel first on both attempts")
    parser.add_argument("--channel-gap-ms", type=int, choices=(0, 42), default=0,
                        help="pause between channel commands to expose a one-sided interval")
    parser.add_argument("--retry-cut", choices=("unlink", "remove"),
                        help="verify both disconnected links or remove the private source on the second take")
    parser.add_argument("--temporary-cut", choices=("FL", "FR"),
                        help="unlink this microphone side for 120 ms and restore it before terminal loss")
    parser.add_argument("--sustain-on", choices=(1, 2), type=int,
                        help="keep the selected side unlinked on this attempt only")
    parser.add_argument("--pressure-pair", type=int, choices=range(1, 7),
                        help="pin capture and compare idle, separate and shared encoder CPUs in both orders")
    args = parser.parse_args()
    if args.retry_cut and (not args.connected_windows or args.temporary_cut or args.channel_gap_ms
                           or args.first_channel != "FL"):
        parser.error("--retry-cut requires --connected-windows, FL first, no channel gap and no temporary cut")
    if args.connected_windows and not (args.trace_loss and args.long_retry):
        parser.error("--connected-windows requires --long-retry and --trace-loss")
    if args.trace_loss and not args.long_retry:
        parser.error("--trace-loss requires --long-retry")
    if args.long_retry and args.temporary_cut:
        parser.error("single-channel recovery analysis requires a one-file retry")
    if args.pressure_pair and (args.temporary_cut or (args.channel_gap_ms and not args.long_retry)):
        parser.error("pressure trials with staggered terminal cuts require --long-retry and no temporary cut")
    if args.sustain_on and not args.temporary_cut:
        parser.error("--sustain-on needs a side selected by --temporary-cut")
    if args.temporary_cut and args.channel_gap_ms:
        parser.error("the temporary cut requires adjacent terminal disconnect commands")
    delays = (680, 550) if args.reverse else (550, 680)
    if args.long_retry:
        delays = (delays[0], delays[1]+1000)
    row = dict(connected_windows=args.connected_windows, trace_loss=args.trace_loss,
               low_priority=args.low_priority, first_channel=args.first_channel,
               sustain_on=args.sustain_on, channel_gap_ms=args.channel_gap_ms, temporary_cut=args.temporary_cut)
    if args.retry_cut:
        row["retry_cut"] = args.retry_cut
    if args.pressure_pair:
        row.update(pressure_case(args.pressure_pair))
    trial(args.desktop_test.resolve(strict=True), args.portal.resolve(strict=True), 30, row,
          profile=True, lite_delays=delays)
    if args.retry_cut:
        for attempt in row["attempts"]:
            if not attempt["schedule"]["microphone"]["phases"]["disconnected"]["absent"]:
                raise ValueError("no observation of the disconnected microphone")
    for index, (delay, attempt) in enumerate(zip(delays, row["attempts"], strict=True), 1):
        if args.temporary_cut:
            sustained = args.sustain_on == index
            phases = attempt["schedule"]["worker"]
            if "single" not in phases or ("restored" in phases) == sustained:
                raise ValueError("unexpected single-channel scheduling phases")
            recovery = channel_recovery(attempt, args.temporary_cut, sustained=sustained)
            attempt["recovery"] = recovery if sustained else match_return(attempt, recovery)
        nice = 19 if args.low_priority == index else 0
        first = args.temporary_cut if args.sustain_on == index else args.first_channel
        data = dict(attempt=index, delay_ms=delay, nice=nice, first=first,
                    channel_gap_ms=args.channel_gap_ms, **attempt)
        if index == 2 and args.retry_cut:
            data["retry_cut"] = args.retry_cut
            if args.retry_cut == "remove":
                data["first"] = None
        if args.pressure_pair:
            data["pressure"] = dict(pair=args.pressure_pair, **pressure_report(row, index))
        print("::notice::LITE " + json.dumps(data, separators=(",", ":")))


if __name__ == "__main__":
    main()
