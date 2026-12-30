"""Bounded evidence from four AAC restart depths on one saved steady take."""
from recording_content import SHORT

CHANNELS = ("system_left", "system_right", "microphone_left", "microphone_right")


def mask(labels):
    return sum(1 << CHANNELS.index(label) for label in set(labels))


def summarize(decoded):
    history = decoded.pop("history")
    if decoded.pop("weak_positions") != history[0]["weak_positions"]:
        raise ValueError("unmatched fresh AAC restart")
    decoded.pop("first_tones", None)
    rows = []
    counts = []
    for depth in range(4):
        positions = history[depth]["weak_positions"]
        separate = [p for p in positions if p["independent"]]
        counts.append([len(separate), sum(p["restart_frames"] > 0 for p in separate),
                       sum(bool(p["continuous"]) for p in positions)])
        for p in positions:
            # Retain coordinates once per depth and bin, including decoder disagreement.
            if len(rows) < 32:
                rows.append([depth, p["start"] // SHORT, int(p["files"][-1]["file"].split(".")[0]),
                             p["restart_frames"], mask(p["independent"]), mask(p["continuous"])])
    decoded["restart"] = dict(counts=counts, rows=rows,
                              omitted=sum(len(h["weak_positions"]) for h in history.values()) - len(rows))
    return decoded


def adjusted_replay(decoded, click):
    """Track the same channel and 10 ms bin across fresh and primed decoders."""
    if type(click) is not int or not 0 <= click < decoded["pictures"]:
        raise ValueError("adjustment outside the saved picture range")
    history = decoded["history"]
    positions = history[0]["weak_positions"]
    channels = []
    for depth in range(4):
        channels.append({p["start"]: mask(p["independent"]) for p in history[depth]["weak_positions"]})
    counts = [0] * 4
    samples = []
    for pos in positions:
        start = pos["start"]
        # Exclude speakers that were weak even with continuous playback.
        fresh = channels[0][start] & ~mask(pos["continuous"])
        if not fresh:
            continue
        remaining = [fresh & table.get(start, 0) for table in channels]
        for depth, bits in enumerate(remaining):
            counts[depth] += bits.bit_count()
        if len(samples) < 12:
            part = pos["files"][-1]
            samples.append(dict(bin=start//SHORT, file=int(part["file"].split(".")[0]),
                                offset=part["start"], restart=pos["restart_frames"],
                                from_click=start-click*1600, masks=remaining))
    decoded = summarize(decoded)
    decoded["restart"]["fresh_only"] = dict(weak_channels=counts, samples=samples)
    return decoded
