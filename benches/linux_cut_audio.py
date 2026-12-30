"""Join independently decoded tone windows to mixer positions during a short stop."""
from audio_gaps import file_ranges
from recording_content import LEAD_IN, SHORT
from recording_xruns import report

INPUTS = ("system", "microphone")


def window_map(row, losses):
    """Keep every weak window and the window containing the first restarted sample."""
    if not losses or losses["ranges"] is None:
        raise ValueError("complete input loss traces required")
    lengths = [n * 1024 for n in row["audio_packets_by_file"]]
    frames = row["captured_frames"] * 1600
    if (row["profile"] != "720p30" or len(lengths) != 2 or row["windows"] != frames // SHORT
            or not 0 <= sum(lengths) - LEAD_IN - frames < 1024):
        raise ValueError("expected two 720p30 AAC tracks covering the mix")
    restart = lengths[0] - LEAD_IN
    bins = {}
    if 0 <= restart < row["windows"] * SHORT:
        bins[restart // SHORT * SHORT] = []
    for i, weak in enumerate(row["weak_bins"]):
        start = weak["start"]
        if (start < 0 or start % SHORT or start + SHORT > frames
                or weak["files"] != file_ranges(lengths, LEAD_IN + start, SHORT)):
            raise ValueError("inconsistent weak window on the AAC timeline")
        bins.setdefault(start, []).append(i)

    totals = dict(system=0, microphone=0, both=0)
    previous = 0
    for span in losses["ranges"]:
        start, size = span["start"], span["frames"]
        owners = [name for name in INPUTS if name in span]
        if not owners or start < previous or size <= 0 or start + size > frames:
            raise ValueError("invalid or overlapping mix spans")
        previous = start + size
        for name in owners:
            totals[name] += size
        if len(owners) == 2:
            totals["both"] += size
    if totals != row["reported_missing_frames"]:
        raise ValueError("traced losses disagree with both mix totals")

    windows = []
    for start, weak in sorted(bins.items()):
        missing = dict(system=0, microphone=0, both=0)
        parts = []
        for i, span in enumerate(losses["ranges"]):
            left = max(start, span["start"])
            end = min(start + SHORT, span["start"] + span["frames"])
            if left >= end:
                continue
            parts.append(dict(range_index=i, frames=end - left))
            for name in INPUTS:
                if name in span:
                    missing[name] += end - left
            if all(name in span for name in INPUTS):
                missing["both"] += end - left
        windows.append(dict(start=start, from_restart=start - restart, weak_indices=weak,
                            missing=missing, parts=parts))
    return dict(restart=restart, ranges=losses["ranges"], windows=windows)


def correlate(row, text, records):
    # Counter changes retain their own driver clock. A window may overlap
    # several ranges belonging to the same gap. Never sum counters per window.
    traces = report(text, records)
    result = window_map(row, traces["mix_loss"])
    for name in INPUTS:
        source = traces[name]
        result[name] = {key: source[key] for key in ("cycles", "xruns", "gaps", "wake_stats")}
    return result
