"""Validate independent channel evidence for failed 128-frame stereo packets."""
from collections import Counter
import re

from numbered_coverage import expand
from numbered_returns import FRAMES, PACKET

MAX_CHANNEL_FAILURES = 512


def parse_failures(text, data):
    lines = [s for s in text.splitlines() if s.startswith("system channel failure")]
    header = re.fullmatch(r"system channel failures: (\d+) retained, 0 omitted", lines[0] if lines else "")
    if not header or not int(header[1]) == len(lines)-1 <= MAX_CHANNEL_FAILURES:
        raise ValueError("missing or truncated channel failure trace")
    rows = []
    side = r" (\d+) (\d+) (\d+) (\d+|-)"
    for line in lines[1:]:
        match = re.fullmatch(r"system channel failure: (\d+)" + side*2 + r" (\d+) (\d+)", line)
        if not match:
            raise ValueError("invalid channel failure line")
        values = [None if v == "-" else int(v) for v in match.groups()]
        def channel(i):
            return dict(zip(("zeros", "invalid", "jumps", "first"), values[i:i+4], strict=True))
        rows.append(dict(packet=values[0], left=channel(1), right=channel(5),
                         paired=values[9], disagree=values[10]))
    summarize(dict(data, channels=rows), set())
    return rows


def count(value):
    if type(value) is not int or not 0 <= value <= PACKET:
        raise ValueError("invalid channel count")
    return value


def validate(side):
    zeros, invalid, jumps = (count(side[k]) for k in ("zeros", "invalid", "jumps"))
    good = PACKET-zeros-invalid
    if good < 0 or jumps > max(0, good-1):
        raise ValueError("impossible channel transitions")
    first = side["first"]
    if good == PACKET and not jumps:
        if type(first) is not int or not 0 <= first <= FRAMES-PACKET:
            raise ValueError("expected one complete channel label")
    elif first is not None:
        raise ValueError("partial packet has a whole channel label")
    return good


def classify(row):
    left, right = row["left"], row["right"]
    a, b = validate(left), validate(right)
    paired, diff = count(row["paired"]), count(row["disagree"])
    if not max(0, a+b-PACKET, diff) <= paired <= min(a, b):
        raise ValueError("invalid paired label counts")
    if paired == PACKET and not diff and left["jumps"] != right["jumps"]:
        raise ValueError("identical stereo labels disagree on jumps")
    if left["first"] is not None and right["first"] is not None:
        if left["first"] == right["first"] or diff != PACKET:
            raise ValueError("inconsistent stereo mismatch")
        return "shifted"
    if left["zeros"] == right["zeros"] == PACKET:
        return "both_zero"
    if left["zeros"] == PACKET:
        return "left_zero"
    if right["zeros"] == PACKET:
        return "right_zero"
    if left["invalid"] or right["invalid"]:
        return "invalid"
    if left["zeros"] or right["zeros"]:
        return "partial_zero"
    return "discontinuous"


def failures(data, labels):
    rows = data["channels"]
    if not isinstance(rows, list) or len(rows) > MAX_CHANNEL_FAILURES:
        raise ValueError("invalid channel list")
    missing = (i for i in range(data["packets"]) if i not in labels)
    for i, row in zip(missing, rows, strict=True):
        if type(row["packet"]) is not int or i != row["packet"]:
            raise ValueError("channel failure disagrees with verified packet ranges")
        yield row, classify(row)


def summarize(data, rejected):
    labels = expand(data)
    totals = {name: Counter() for name in ("leading", "interior", "trailing")}
    rejected_counts = Counter()
    first, last = next(iter(labels)), next(reversed(labels))
    for row, kind in failures(data, labels):
        i = row["packet"]
        region = "leading" if i < first else "trailing" if i > last else "interior"
        totals[region][kind] += 1
        if i in rejected:
            rejected_counts[kind] += 1
    return dict(**{k: dict(v) for k, v in totals.items()}, rejected=dict(rejected_counts))
