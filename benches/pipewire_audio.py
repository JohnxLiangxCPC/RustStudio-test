from pathlib import Path
from worker_trace_pair import REMOTE
import re


def clock_resets(output, name, resets):
    """The first matching condition restarts an established input clock."""
    rows = re.findall(rf"^{name} clock resets: (.*)$", output, re.M)
    match = re.fullmatch(r"(\d+) marked, (\d+) forward, (\d+) overlap, (\d+) phase",
                         rows[0]) if len(rows) == 1 else None
    if not match or sum(map(int, match.groups())) != resets:
        raise ValueError(f"inconsistent {name} clock resets")
    return dict(zip(("marked", "forward", "overlap", "phase"), map(int, match.groups()), strict=True))


def verify_private(env, directory):
    root = Path(directory)
    if (env.get("PIPEWIRE_REMOTE") != REMOTE or env.get("PIPEWIRE_RUNTIME_DIR") != str(root)
            or env.get("XDG_RUNTIME_DIR") != str(root) or (root / REMOTE).is_symlink()
            or not (root / REMOTE).is_socket()):
        raise ValueError("expected a dedicated PipeWire socket")


def graph_markers(output, name, gaps):
    """Keep per-input counts independent of optional packet and scheduler traces."""
    result = {}
    if re.search(r"^(system|microphone) gap markers:", output, re.M):
        rows = [line for line in output.splitlines() if line.startswith(f"{name} gap markers:")]
        pattern = rf"{name} gap markers: (\d+) of {gaps} forward gaps without a discontinuity flag"
        marker = re.fullmatch(pattern, rows[0]) if len(rows) == 1 else None
        if not marker or int(marker[1]) > gaps:
            raise ValueError(f"inconsistent {name} gap markers")
        result["unmarked"] = int(marker[1])
    if re.search(r"^(system|microphone) empty markers:", output, re.M):
        rows = [line for line in output.splitlines() if line.startswith(f"{name} empty markers:")]
        pattern = rf"{name} empty markers: (\d+) of {gaps} forward gaps with an EMPTY chunk"
        empty = re.fullmatch(pattern, rows[0]) if len(rows) == 1 else None
        if not empty or "unmarked" not in result or int(empty[1]) > gaps - result["unmarked"]:
            raise ValueError(f"inconsistent {name} empty markers")
        result["empty_marked"] = int(empty[1])
    returns = [line for line in output.splitlines() if line.startswith(f"{name} all-zero returns")]
    if returns:
        pattern = (rf"{name} all-zero returns: (\d+) of (\d+) EMPTY-marked gaps, "
                   r"(\d+) raw frames before clock acceptance")
        row = re.fullmatch(pattern, returns[0]) if len(returns) == 1 else None
        if not row:
            raise ValueError(f"invalid {name} all-zero returns")
        count, marked, frames = map(int, row.groups())
        if (not 0 < marked == result.get("empty_marked") or count > marked
                or not count <= frames <= count*9600):
            raise ValueError(f"inconsistent {name} all-zero returns")
        result["empty_zero_returns"] = dict(packets=count, frames=frames)
    reads = [line for line in output.splitlines() if line.startswith(f"{name} first zero return")]
    if reads:
        pattern = (rf"{name} first zero return positions: before gain (\d+) zero, (\d+) with signal, "
                   r"(\d+) missing, (\d+) unchecked")
        row = re.fullmatch(pattern, reads[0]) if len(reads) == 1 else None
        if not row or not returns or not count:
            raise ValueError(f"invalid {name} first zero return")
        read = dict(zip(("zero", "signal", "missing", "unchecked"), map(int, row.groups()), strict=True))
        length = sum(read.values())
        if not 1 <= length <= 9600 or not count-1 <= frames-length <= (count-1)*9600:
            raise ValueError(f"inconsistent {name} first zero return length")
        result["first_empty_zero_read"] = read
    clocks = [line for line in output.splitlines() if line.startswith(f"{name} zero return clock")]
    if clocks:
        pattern = rf"{name} zero return clock: (accepted|rejected)"
        match = re.fullmatch(pattern, clocks[0]) if len(clocks) == 1 else None
        if not match or not reads:
            raise ValueError(f"invalid {name} first zero return clock")
        result["first_empty_zero_clock"] = match[1]
    if re.search(r"^(system|microphone) pause markers", output, re.M):
        rows = [line for line in output.splitlines() if line.startswith(f"{name} pause markers")]
        pattern = rf"{name} pause markers: (\d+) of {gaps} forward gaps with a stream pause"
        pause = re.fullmatch(pattern, rows[0]) if len(rows) == 1 else None
        if not pause or "unmarked" not in result or int(pause[1]) > gaps - result["unmarked"]:
            raise ValueError(f"inconsistent {name} pause markers")
        count = int(pause[1])
        trace = [line for line in output.splitlines() if line.startswith(f"{name} raw gap stream pauses")]
        if trace and trace != [f"{name} raw gap stream pauses: {count} of {gaps} gaps"]:
            raise ValueError(f"{name} pause markers disagree with trace")
        result["pause_marked"] = count
    return result
