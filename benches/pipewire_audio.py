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
