"""Private stereo counters at repeated starts during a loaded recording."""
from array import array
import re
import sys
import wave

RATE = 48_000
FRAMES = 100 * RATE
PACKET = 128


def numbered_wave(path, seconds=100):
    """Use the sign for a 660 Hz carrier, the absolute value for a unique frame.

    Each channel fits exactly in f32. The nonzero offset keeps both decoded
    AAC channels testable with the existing mid-segment tone checks.
    """
    with wave.open(str(path), "wb") as out:
        out.setparams((2, 4, RATE, 0, "NONE", "not compressed"))
        for second in range(seconds):
            words = array("i")
            for i in range(second*RATE, (second+1)*RATE):
                word = ((1 << 20) + i) << 7
                if i*11 % 800 >= 400:
                    word = -word
                words.append(word)
                words.append(word)
            if sys.byteorder != "little":
                words.byteswap()
            out.writeframesraw(words)


def parse(text, sizes):
    data = parse_labels(text, sizes)
    if "runs" in data:
        data["gap_packets"] = gap_packets(text, data["packets"])
    return data


def parse_labels(text, sizes):
    """Read the independent label inventory without requiring detailed gap clocks."""
    lines = [line for line in text.splitlines() if line.startswith("system numbered ")]
    head = re.fullmatch(r"system numbered packets: (\d+) of (\d+) verified, (\d+) retained, 0 omitted",
                        lines[0] if lines else "")
    if not head:
        raise ValueError("missing or truncated private label trace")
    verified, total, count = map(int, head.groups())
    if (not 0 < verified <= total == sizes["packets"] or count != len(lines)-1 or count > 64
            or sizes["min_frames"] != PACKET or sizes["max_frames"] != PACKET):
        raise ValueError("inconsistent numbered packet counts")
    events = []
    previous = 1
    for line in lines[1:]:
        match = re.fullmatch(r"system numbered repeat: (\d+)" + r" (\d+|-)"*4, line)
        if not match:
            raise ValueError("invalid numbered repeat")
        packet = int(match[1])
        labels = [None if v == "-" else int(v) for v in match.groups()[1:]]
        if (not previous < packet < total or any(v is not None and v+PACKET > FRAMES for v in labels)
                or packet+1 == total and labels[-1] is not None):
            raise ValueError("invalid numbered packet position")
        events.append(dict(packet=packet, labels=labels))
        previous = packet
    data = dict(verified=verified, packets=total, events=events)
    if "system label run" in text:
        from numbered_coverage import parse_runs
        data["runs"] = parse_runs(text, data)
    if "system channel failure" in text:
        from numbered_channels import parse_failures
        data["channels"] = parse_failures(text, data)
    return data


def gap_packets(text, total):
    """Retain delivery indices even when all input clocks accepted their packets."""
    from recording_xruns import gap_history
    pairs, _ = gap_history(text, "system")
    rows = re.findall(r"^system gap native: (\d+) packet (\d+) driver ", text, re.M)
    result = []
    for i, (_, (index, packet)) in enumerate(zip(pairs, rows, strict=True)):
        packet = int(packet)
        if int(index) != i or not (result[-1] if result else 0) < packet < total:
            raise ValueError("inconsistent system gap delivery")
        result.append(packet)
    return result
