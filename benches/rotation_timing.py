"""Validate Linux MP4 cut timing against the encoder worker report."""
import re


def rotation_peak(output, worker, slow_frames):
    rows = [line for line in output.splitlines() if line.startswith("MP4 rotation")]
    if not rows:
        return None
    match = re.fullmatch(
        r"MP4 rotation peak: segment ([1-9]\d{0,9}) on frame (\d{1,10}) from (\d{1,20}) to (\d{1,20}) ns, "
        r"trailer (\d{1,20}) ns, sync (\d{1,20}) ns, publication (\d{1,20}) ns", rows[0])
    if len(rows) != 1 or not match:
        raise ValueError("invalid MP4 rotation trace")
    segment, frame, start, end, trailer, sync, publication = map(int, match.groups())
    total = trailer + sync + publication
    peak = worker.get("finalization")
    if (segment >= 2**32 or frame >= worker["frames"] or not start < end < 2**64
            or total > end - start or total > round(worker["slowest_ms"] * 1e6) + 500
            or (frame == worker["slowest_index"] and total > round(worker["mux_ms"] * 1e6) + 500)
            or not peak or peak["segment"] < segment or total > round(peak["total_ms"] * 1e6) + 500):
        raise ValueError("inconsistent MP4 rotation trace")
    parts = dict(trailer=trailer, sync=sync, publication=publication, total=total)
    if peak["segment"] == segment and any(
            abs(round(peak[f"{name}_ms"] * 1e6) - ns) > 500 for name, ns in parts.items()):
        raise ValueError("MP4 rotation disagrees with finalization")
    for index, left, right, work in slow_frames:
        if ((index < frame and right > start) or (index > frame and left < end)
                or (index == frame and ((left, right) != (start, end) or work < total))):
            raise ValueError("MP4 rotation disagrees with slow frames")
    return (start, end, dict(segment=segment, frame=frame, bracket_slack_ns=end - start - total,
                             **{f"{key}_ns": ns for key, ns in parts.items()}))


def cut_frame(output, worker):
    """Pair finalization with its own worker stages, even when another frame peaks."""
    peak = rotation_peak(output, worker, ())
    rows = [line for line in output.splitlines() if line.startswith("MP4 cut frame")]
    if not peak or len(rows) != 1:
        raise ValueError("expected one MP4 cut and its frame")
    start, end, report = peak
    match = re.fullmatch(
        r"MP4 cut frame (\d{1,10}): queue (\d{1,20}) ns, video (\d{1,20}) ns, audio (\d{1,20}) ns, "
        r"output (\d{1,20}) ns, next queue (?:(\d{1,20}) ns|unavailable)", rows[0])
    if not match:
        raise ValueError("invalid MP4 cut frame")
    frame, queued, video, audio, mux, following = (int(x) if x is not None else None for x in match.groups())
    work = video + audio + mux
    residence = worker["residence"]
    if (report["frame"] != frame or work > end - start or report["total_ns"] > mux
            or (following is None) != (frame + 1 == worker["frames"])
            or max(queued, following or 0) > round(worker["max_queue_ms"] * 1e6) + 500
            or work > round(worker["slowest_ms"] * 1e6) + 500
            or queued + work > round(residence["peak_ms"] * 1e6) + 500):
        raise ValueError("inconsistent MP4 cut frame")

    def check(actual, expected):
        if any(abs(ns - round(ms * 1e6)) > 500 for ns, ms in zip(actual, expected, strict=True)):
            raise ValueError("MP4 cut disagrees with worker peak")

    if frame == worker["slowest_index"]:
        check((work, video, audio, mux),
              (worker["slowest_ms"], worker["video_ms"], worker["audio_ms"], worker["mux_ms"]))
    if frame == residence["index"]:
        stages = residence["stages_ms"]
        check((queued, work, queued + work, video, audio, mux),
              (residence["queue_ms"], residence["work_ms"], residence["peak_ms"],
               stages["video"], stages["audio"], stages["output"]))
    elif frame + 1 == residence["index"]:
        check((following,), (residence["queue_ms"],))
    return dict(report, queue_ns=queued, video_ns=video, audio_ns=audio, output_ns=mux,
                other_output_ns=mux - report["total_ns"], work_ns=work,
                residence_ns=queued + work, next_queue_ns=following)
