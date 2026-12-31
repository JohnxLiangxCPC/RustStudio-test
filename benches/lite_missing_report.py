"""Verify the desktop full-mix counts against submitted private coverage."""
import re


def comparison(text, inputs, tones):
    prefix = "Lite copied Incomplete 10 ms blocks  ·  "
    lines = [line for line in text.splitlines() if line.startswith(prefix)]
    result = {}
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        total = inputs[name]["missing"]
        info = tones[name]["loss_positions"]
        tail = total-info["frames"]
        if tail < 0:
            raise ValueError("exported loss exceeds the full mix")
        keys = ["under_half", "under_three_quarters", "at_least_three_quarters", "full"]
        counts = [sum(info["bins"].get(k, [0])[0] for k in (key, key+"_center")) for key in keys]
        reported = [0]*4
        if total:
            pattern = (prefix+label+r"  ·  (\d+) missing 1–239 frames, (\d+) missing 240–359, "
                       r"(\d+) missing 360–479, (\d+) entirely missing \(before volume, may include unsaved audio\)")
            if not lines or not (match := re.fullmatch(pattern, lines.pop(0))):
                raise ValueError("missing block counts for "+name)
            reported = list(map(int, match.groups()))
        a, b, c, d = [x-y for x, y in zip(reported, counts, strict=True)]
        if min(a, b, c, d) < 0 or not a+240*b+360*c+480*d <= tail <= 239*a+359*b+479*c+480*d:
            raise ValueError("unexpected difference between full and submitted coverage")
        result[name] = dict(reported=reported, submitted=counts, extra_frames=tail)
    if lines:
        raise ValueError("unexpected extra incomplete block report")
    return result
