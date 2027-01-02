"""Join accepted system zero returns to mixer reads and decoded private tones."""
from collections import Counter
import re

from numbered_aac import measure
from numbered_returns import PACKET
from pipewire_retry_recording import pre_gain_span


def retained(text, track):
    """Match the bounded stereo summaries to independent clock and pre-gain evidence."""
    prefix = "system stereo zero run after gap "
    pattern = (r"(\d+) began at packet (\d+)\. Retained frames (\d+) \(accepted packet count (\d+)\)\. "
               r"Before gain at those positions, (\d+) frames were zero on both channels, "
               r"(\d+) had signal, (\d+) were missing and (\d+) were unchecked\.")
    reads = [int(v) for v in re.findall(r"^system zero read: packet (\d+) ", text, re.M)]
    if len(reads) > 64 or reads != sorted(set(reads)):
        raise ValueError("invalid pre-gain run order")
    details = track["zero_returns"]
    kept = {}
    previous = -1
    for line in text.splitlines():
        if not line.startswith(prefix):
            continue
        match = re.fullmatch(pattern, line[len(prefix):])
        if not match:
            raise ValueError("invalid zero return summary")
        i, p, frames, count, both, other, missing, unchecked = map(int, match.groups())
        if (not previous < i < min(64, len(track["gaps"])) or track["gaps"][i]["packet_index"] != p
                or p not in details or p in track["rejected"] or not 0 < count <= details[p]["count"]
                or frames != count*PACKET):
            raise ValueError("zero return does not match raw gap")
        previous = i
        read = pre_gain_span(text, "system", p, frames)
        if (not read or (both, missing, unchecked) != (read["both"], read["missing"], read["unchecked"])
                or other != read["left"]+read["right"]+read["neither"]):
            raise ValueError("zero return disagrees with pre-gain read")
        gap = track["gaps"][i]
        kept[p] = dict(packet=p, mask=3, count=count, start=gap["start"]+gap["frames"], read=read)
    for gap in track["gaps"][:64]:
        p = gap["packet_index"]
        if p in details and p not in kept and (len(reads) < 64 or p <= reads[-1]):
            raise ValueError("missing retained stereo return")
    return kept


def compare(text, tracks, files, frames, decoded):
    """Only compare isolated verified successors outside decoder restart windows."""
    track = tracks["system"]
    kept = retained(text, track)
    losses = {name: dict(losses=[dict(start=r["start"], frames=r["end"]-r["start"])
                                 for r in t["mix_returns"]]) for name, t in tracks.items()}
    data = dict(zero_reads=dict(runs=list(kept.values())))
    windows = measure(data, losses, files, frames, decoded)
    groups = {}
    for p, info in track["zero_returns"].items():
        kind = info["empty"]
        row = groups.setdefault(kind, dict(returns=0, status=Counter(), pre_gain=Counter(), levels={}))
        row["returns"] += 1
        if p not in kept:
            row["status"]["untraced"] += 1
    for w in windows:
        p = w["packet"]
        info, run = track["zero_returns"][p], kept[p]
        row = groups[info["empty"]]
        status, read = row["status"], run["read"]
        row["pre_gain"].update(read)
        now, after = w["during"], w["after"]
        if now is None:
            status["outside"] += 1
            continue
        lost = now["missing"]["system"]
        if not read["missing"] <= lost <= read["missing"]+read["unchecked"]:
            raise ValueError("return and mix coverage disagree")
        if read["unchecked"]:
            status["unchecked"] += 1
        elif lost:
            status["missing"] += 1
        elif read["both"] != PACKET*run["count"]:
            status["signal"] += 1
        elif info["count"] != 1 or info["following"] != "verified" or after is None:
            status["no_single_pair"] += 1
        elif now["restart_frames"] or after["restart_frames"]:
            status["restart"] += 1
        elif now["missing"]["microphone"] or any(after["missing"].values()):
            status["other_loss"] += 1
        else:
            status["compared"] += 1
            for name in ("system", "microphone"):
                for phase, sample in (("during", now), ("after", after)):
                    for channel, values in zip(("left", "right"), sample["channels"], strict=True):
                        value = values[name]
                        key = f"{name}_{phase}_{channel}"
                        limits = row["levels"].setdefault(key, [value, value])
                        limits[:] = min(limits[0], value), max(limits[1], value)
    return groups
