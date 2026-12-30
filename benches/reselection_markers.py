"""Compare the original microphone frequency across decodes of one replacement take."""
from recording_content import LEAD_IN, MARKER_LIMIT, ORIGINAL_MIC, SHORT, tone_level, tone_window

SIDES = ("left", "right")


class MarkerFailure(ValueError):
    """A presented or continuously decoded window failed the frequency check."""


def classify(samples, continuous, cold, frames, cuts):
    """Attribute only the independently reproduced first AAC packet to a restart."""
    end = 2*(LEAD_IN+frames)
    if (frames < 10*SHORT or any(len(pcm) < end or len(pcm) % 2 for pcm in (samples, continuous, cold))
            or not cuts or any(type(k) is not int or not 0 < k < frames for k in cuts)
            or any(a+1024 > b for a, b in zip(cuts, cuts[1:]))):
        raise ValueError("invalid marker comparison coverage")

    # Include the tail windows used by edges() when the mix ends off-grid.
    offsets = sorted(set(range(0, frames-SHORT+1, SHORT)) | set(range(frames-10*SHORT, frames, SHORT)))
    result = dict(windows=len(offsets), hz=ORIGINAL_MIC, limit=MARKER_LIMIT)
    for index, side in enumerate(SIDES):
        events = {}
        for start in offsets:
            decoded, joined, replay = (tone_window(pcm, start, index) for pcm in (samples, continuous, cold))
            actual, reference, direct = (tone_level(window, ORIGINAL_MIC) for window in (decoded, joined, replay))
            if max(actual, reference, direct) < MARKER_LIMIT:
                continue
            cut = next((k for k in cuts if start < k+1024 and start+SHORT > k), None)
            if reference >= MARKER_LIMIT:
                kind = "continuous"
            elif actual < MARKER_LIMIT:
                kind = "simulation_only"
            elif (cut is not None and decoded == replay
                  and all(x == y or cut <= i < cut+1024 for i, (x, y) in enumerate(zip(decoded, joined), start))):
                kind = "decoder_restart"
            else:
                kind = "unexplained"
            event = events.setdefault(kind, dict(count=0))
            event["count"] += 1
            level = reference if kind == "continuous" else direct if kind == "simulation_only" else actual
            if "peak" not in event or level > event["peak"]:
                event.update(peak=level, frame=start, cut=cut, independent=actual, continuous=reference, cold=direct)
        result[side] = events
    return result


def require_clean(report):
    """Prioritize reference evidence, even when the other channel fails first."""
    for kind in ("continuous", "unexplained", "decoder_restart"):
        for side in SIDES:
            if kind in report[side]:
                frame = report[side][kind]["frame"]
                raise MarkerFailure(f"{kind} at {ORIGINAL_MIC} Hz on {side} at mix frame {frame}")
