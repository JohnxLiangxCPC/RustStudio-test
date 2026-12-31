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


def boundary_replay(decoded):
    """Follow each speaker and time bin across decoder starts and the saved MP4."""
    history = decoded.pop("history")
    actual = decoded.pop("weak_positions")
    decoded.pop("first_tones", None)
    if "edits" not in decoded and actual != history[0]["weak_positions"]:
        raise ValueError("unprimed playback disagrees with fresh restart")

    def channels(positions, key):
        return {(p["start"], label) for p in positions for label in p[key]}

    reference = channels(actual, "continuous")
    presented = channels(actual, "independent") - reference
    replay = []
    peaks = []
    for depth in range(4):
        rows = history[depth]["weak_positions"]
        if channels(rows, "continuous") != reference:
            raise ValueError("continuous weak speakers changed across replay")
        replay.append(channels(rows, "independent") - reference)
        cuts = history[depth]["cuts"]
        if [c["file"] for c in cuts] != list(range(2, decoded["segments"]+1)):
            raise ValueError("incomplete restarted file list")
        peaks.append([max(c["first_peak"] for c in cuts), max(c["rest_peak"] or 0 for c in cuts)])

    fresh = replay[0]
    overlapping = 0
    examples = []
    total = 0
    for pos in history[0]["weak_positions"]:
        start = pos["start"]
        affected = [name for name in pos["independent"] if (start, name) in fresh]
        if not affected:
            continue
        total += 1
        if pos["restart_frames"]:
            overlapping += len(affected)
        if len(examples) < 16:
            # Anchor to the first unique packet in the later file. A window
            # straddling the cut has a negative offset, never a forced zero.
            part = pos["files"][-1]
            offset = part["start"] + part["frames"] - SHORT
            keep = [mask(name for name in affected if (start, name) in layer)
                    for layer in (*replay, presented)]
            examples.append([start//SHORT, int(part["file"].split(".")[0]), offset,
                             pos["restart_frames"], *keep])

    layers = [*replay, presented]
    decoded["boundary"] = dict(continuous=len(reference), fresh=len(fresh), overlapping=overlapping,
                               retained=[len(fresh & layer) for layer in layers],
                               added=[len(layer - fresh) for layer in layers], peaks=peaks,
                               examples=examples, omitted=total-len(examples))
    return decoded


def trial_60(lite, portal, *, draft, edited, period=512, review_cut=False):
    from pipewire_retry_recording import trial

    if type(review_cut) is not bool or review_cut and draft:
        raise ValueError("check the first cut in the Lite view")
    if type(draft) is not bool or type(edited) is not bool or period not in (128, 512):
        raise ValueError("invalid 60 fps comparison")
    row = dict(lite_steady=period, trace=True, restart=False, draft=draft,
               restart_60=True, aac_edits=edited, review_cut=review_cut)
    trial(lite, portal, 60, row, profile=True)
    return row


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
