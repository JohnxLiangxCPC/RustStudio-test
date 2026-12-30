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
