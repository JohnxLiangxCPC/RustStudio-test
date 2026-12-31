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


def verify_release(records, driver, start, end, frames):
    """Check the same driver with another short-period player after capture exits."""
    clocks = [r for r in records if r.get("type") == "clock" and start <= r["nsec"] <= end]
    if (len(clocks) < 2 or clocks[-1]["nsec"] - clocks[0]["nsec"] < 400_000_000
            or any(c["id"] != driver or c["duration"] != frames or c["rate"] != "1/48000" for c in clocks)):
        raise ValueError("short playback period unavailable after recorder exit")
    steps = [round((b["nsec"] - a["nsec"]) * 48000 / 1e9) for a, b in zip(clocks, clocks[1:])]
    if min(steps) <= 0 or 2 * steps.count(frames) <= len(steps):
        raise ValueError("missing post-recording clock cadence")
    return dict(frames=frames, cycles=len(clocks), regular=steps.count(frames))
