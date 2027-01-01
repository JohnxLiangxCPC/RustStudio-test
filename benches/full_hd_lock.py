"""Exercise a capture-only PipeWire client rule on an isolated test service."""
from pathlib import Path

from worker_trace_pair import NODES


def locked_client(root, env):
    """Scope the experiment to the recorder process and its two audio streams."""
    config = Path(env.get("PIPEWIRE_CONFIG_DIR", "/usr/share/pipewire")) / "client.conf"
    client = root / "lock-client"
    client.mkdir(mode=0o700)
    (client / "client.conf").write_bytes(config.read_bytes())
    overrides = client / "client.conf.d"
    overrides.mkdir()
    matches = " ".join("{ node.name = " + name + " }" for name in NODES)
    (overrides / "90-lock.conf").write_text(
        "stream.rules = [ { matches = [ " + matches + " ]\n"
        "  actions = { update-props = { node.lock-quantum = true } } } ]\n")
    capture = dict(env, PIPEWIRE_CONFIG_DIR=str(client))
    capture.pop("PIPEWIRE_CONFIG_NAME", None)
    return capture


def verify_locks(objects, enabled):
    expected = set(NODES) if enabled else set()
    found = []
    for obj in objects:
        if obj["type"] != "PipeWire:Interface:Node":
            continue
        props = obj["info"]["props"]
        if props.get("node.lock-quantum") in (True, "true"):
            found.append(props["node.name"])
        if props.get("node.force-quantum") not in (None, 0, "0"):
            raise ValueError("forced period on private server")
    if sorted(found) != sorted(expected):
        raise ValueError("unexpected quantum lock owners")
    return sorted(found)


def capture_periods(frames, first, locked, periods, *, baseline=None):
    """Expected outer and middle periods, independently checked against the raw packets."""
    if not locked:
        outer = baseline or 512
        return (frames, outer) if first else (outer, frames)
    if len(periods) != 1:
        raise ValueError("driver changed period during lock")
    actual = periods[0]["frames"]
    if (first and actual != frames) or (not first and actual <= frames):
        raise ValueError("capture lock did not retain the initial period")
    if not first and baseline is not None and actual != baseline:
        raise ValueError("lock retained a different playback period")
    return actual, actual


def verify_playback(records, driver, start, end, frames):
    """Verify a separate playback interval on the same clock before or after capture."""
    clocks = [r for r in records if r.get("type") == "clock" and start <= r["nsec"] <= end]
    if (len(clocks) < 2 or clocks[-1]["nsec"] - clocks[0]["nsec"] < 400_000_000
            or any(c["id"] != driver or c["duration"] != frames or c["rate"] != "1/48000" for c in clocks)):
        raise ValueError("requested playback period unavailable outside capture")
    steps = [round((b["nsec"] - a["nsec"]) * 48000 / 1e9) for a, b in zip(clocks, clocks[1:])]
    if min(steps) <= 0 or 2 * steps.count(frames) <= len(steps):
        raise ValueError("missing playback clock cadence")
    return dict(frames=frames, cycles=len(clocks), regular=steps.count(frames))
