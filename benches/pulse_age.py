"""Read optional Linux pulse timings against validated pairs on the 48 kHz timeline."""
import re

PREFIX = "Pulse mix age"
ROW = re.compile(r"Pulse mix age ([0-9]+): (?:unavailable|system (-?[0-9]{1,19}) ns, microphone (-?[0-9]{1,19}) ns)")


def distribution(values):
    if not values:
        return None
    values.sort()
    n = len(values)
    # Nearest rank, retaining exact signed nanoseconds.
    return dict(min=values[0], p50=values[(n-1)//2], p95=values[(95*n-1)//100], max=values[-1])


def read_mix_ages(text, pairs):
    """Return None only for an older report with no age rows."""
    lines = [line for line in text.splitlines() if line.startswith(PREFIX)]
    if not lines:
        return None
    ages = []
    for i, (line, (system, mic)) in enumerate(zip(lines, pairs, strict=True)):
        match = ROW.fullmatch(line)
        if not match or match[1] != str(i):
            raise ValueError("invalid pulse age row or index")
        if match[2] is None:
            ages.append(None)
            continue
        a, b = int(match[2]), int(match[3])
        if any(not -(2**63) <= ns < 2**63 for ns in (a, b)):
            raise ValueError("pulse age out of range")
        # The same mix block uses one clock observation, with each onset rounded to ns.
        if system // 480 == mic // 480 and abs((a-b)*48000 - (mic-system)*1_000_000_000) > 48000:
            raise ValueError("conflicting pulse ages in a shared block")
        ages.append([a, b])
    valid = [pair for pair in ages if pair is not None]
    summary = dict(available=len(valid), unavailable=len(ages)-len(valid),
                   system=distribution([pair[0] for pair in valid]),
                   microphone=distribution([pair[1] for pair in valid]))
    return dict(pairs_ns=ages, summary_ns=summary)
