"""Cross-check accepted stereo silence on the private 128-frame graph."""
import re

from fixture_admission import labelled_blocks
from fixture_cadence import PACKET, TRACKS
from numbered_zero_reads import accepted_runs, mix_window
from pipewire_retry_recording import pre_gain_span, zero_packets


def check(text, take, tracks, name):
    """Compare raw masks, clock decisions and mixer readings by delivery sequence."""
    header, = re.findall(rf"^{name} zero packets: (\d+) retained, (\d+) omitted$", text, re.M)
    if int(header[1]) or take["rejections"][name]["omitted"]:
        return dict(complete=False)
    zero = zero_packets(text, name)
    if name == "system":
        marked = [p for p, value in enumerate(labelled_blocks(take)) if value == "zero"]
        if marked != [p for p, raw in zero.items() if raw["mask"] == 3]:
            raise ValueError("stereo zeros disagree with system labels")
    refused = {r["packet"] for r in take["rejections"][name]["rows"]}
    packets = []
    for p, raw in zero.items():
        rejected = p in refused
        if (p >= take["input_sizes"][name]["packets"] or raw["frames"] != PACKET
                or raw["clock"] not in (None, "rejected" if rejected else "accepted")):
            raise ValueError("inconsistent zero delivery")
        packets.append(dict(packet=p, start=raw["start"], mask=raw["mask"], rejected=rejected))

    runs = accepted_runs(packets)
    reads = re.findall(rf"^{name} zero read: packet (\d+) ", text, re.M)
    if list(map(int, reads)) != [run["packet"] for run in runs]:
        raise ValueError("unmatched zero reading")
    for run in runs:
        run["read"] = pre_gain_span(text, name, run["packet"], run["count"]*PACKET)
        if run["read"] is None:
            raise ValueError("incomplete pre-gain reading")
    mix_window(dict(runs=runs), tracks[name], take["capture"][name])

    edges = {e["packet"]: e for e in take["fixture_steps"][name]["edges"] if "gap" in e}
    prefix = f"{name} stereo silence after gap "
    lines = [s for s in text.splitlines() if s.startswith(prefix)]
    expected = []
    events = []
    for run in runs:
        p, count = run["packet"], run["count"]
        if run["mask"] != 3 or p not in edges:
            continue
        edge = edges[p]
        i = edge["gap"]
        gap = tracks[name]["gaps"][i]
        if (edge["accepted"] is not True or gap["start"]+gap["frames"] != run["start"]
                or int(zero[p]["previous"].split()[-1]) != gap["frames"]):
            raise ValueError("stereo return does not match timestamp gap")
        read = run["read"]
        other = read["neither"]+read["left"]+read["right"]
        expected.append(f"{prefix}{i} began at packet {p}. The retained run had {count} accepted packets "
                        f"and {count*PACKET} frames. Before gain at those positions, {read['both']} frames "
                        f"were zero on both channels, {other} had signal, {read['missing']} were missing "
                        f"and {read['unchecked']} were unchecked.")
        events.append(dict(gap=i, packet=p, count=count, read=read, empty=gap["empty"]))
    if lines != expected:
        raise ValueError("stereo gap return summary disagrees with pre-gain evidence")
    return dict(complete=True, raw_stereo=sum(row["mask"] == 3 for row in packets),
                rejected_stereo=sum(row["mask"] == 3 and row["rejected"] for row in packets), returns=events)


def capture(text, take, tracks):
    if any(take["input_sizes"][n][k] != PACKET for n in TRACKS for k in ("min_frames", "max_frames")):
        return None
    return {name: check(text, take, tracks, name) for name in TRACKS}
