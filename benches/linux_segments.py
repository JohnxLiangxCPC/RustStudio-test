"""Linux recording summary validation used by the fixture."""
from fractions import Fraction
import re

from gst_trace import HARDWARE_TYPES
from linux_encoder import verify_worker
from segment_tools import check_stop, linux_edit_report, read_report, reconcile_failure, source_pictures, stop_timing
from video_modes import MODES


def reconcile(output, result, require=None):
    """Match one successful CLI run, excluding the encoder lead-in from capture."""
    if result["interrupted"]:
        raise ValueError("Interrupted recordings have no completion report")

    def single(pattern):
        rows = re.findall(pattern, output, re.MULTILINE)
        if len(rows) != 1:
            raise ValueError("Expected stdout from one complete Linux recording")
        return rows[0]

    profile, frames = single(r"^PipeWire ((?:720|1080)p(?:30|60)): ([0-9]+) output frames,")
    count, factory = single(r"^.+: ([0-9]+) completed MP4 segment\(s\) \((\w+), voaacenc\)$")
    if factory != "openh264enc" and factory not in HARDWARE_TYPES:
        raise ValueError("Unrecognized Linux H.264 encoder")
    if require is not None and (require not in HARDWARE_TYPES or factory != require):
        raise ValueError("Recording did not use the required Linux hardware encoder")
    if (profile != result["profile"] or int(frames) != result["captured_frames"]
            or int(count) != result["segments"]):
        raise ValueError("Profile, capture length or segment count disagrees with Linux report")

    mode = MODES[profile]
    total = result["captured_frames"] * mode.step
    gaps = {}
    for name in ("system", "microphone"):
        covered, expected, missing = map(int, single(
            rf"^{name}: ([0-9]+)/([0-9]+) aligned frames, missing ([0-9]+),"))
        if expected != total or covered + missing != total:
            raise ValueError(f"Incorrect reported {name} coverage")
        gaps[name] = missing
    both = int(single(r"^Both inputs missing: ([0-9]+) stereo frames$"))
    if both > min(gaps.values()) or sum(gaps.values()) - both > total:
        raise ValueError("Impossible reported audio gap counts")
    fields = dict(reported_encoder=factory, reported_missing_frames=dict(gaps, both=both))
    if factory in HARDWARE_TYPES:
        fields["encoder_timing"] = verify_worker(output, Fraction(int(frames), mode.fps), factory, fps=mode.fps)
    elif re.search(r"^\S+ on frame .*including driver waits$", output, re.M):
        raise ValueError("Hardware worker disagrees with OpenH264 completion")
    fields.update(linux_edit_report(output, result))
    fields.update(stop_timing(output))
    fields.update(source_pictures(output, result, platform="Linux"))
    return fields
