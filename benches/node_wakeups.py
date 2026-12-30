"""Keep isolated PipeWire server and recorder diagnostics separate from profiler counts."""
from collections import Counter
import re

from worker_trace_pair import NODES


def logging_env(env, level):
    child = dict(env, PIPEWIRE_DEBUG=f"1,pw.node:{level}", PIPEWIRE_LOG_COLOR="false")
    child.pop("PIPEWIRE_LOG", None)
    return child


def messages(text, node, expected=None):
    # The client has its own namespace. The server must use the verified graph ID.
    pattern = re.compile(r"\(" + re.escape(node) + r"-(\d+)\) (.*)")
    return [match[2] for match in pattern.finditer(text)
            if expected is None or int(match[1]) == expected]


def collect(server, client, graph):
    """Export counts only. Keep monotonic timestamps private to this recording."""
    report, signals = {}, {}
    for name, node in zip(("system", "microphone"), NODES, strict=True):
        daemon = messages(server, node, graph[node][0])
        recorder = messages(client, node)
        events = []
        states = Counter()
        for line in daemon:
            if line.startswith("xrun state:"):
                match = re.search(r" s:(\d+) .* status:(triggered|awake) ", line)
                if not match:
                    raise ValueError("invalid PipeWire target xrun message")
                events.append(int(match[1]))
                states[match[2]] += 1
        signals[name] = events if daemon else None
        missed = []
        for line in recorder:
            if line.startswith("client missed "):
                match = re.fullmatch(r"client missed ([1-9]\d*) wakeups", line)
                if not match:
                    raise ValueError("invalid PipeWire client wakeup message")
                missed.append(int(match[1]))
        # Without evidence of the named node on a stream, silence is inconclusive.
        report[name] = dict(
            target=dict(triggered=states["triggered"], awake=states["awake"]) if daemon else None,
            client=dict(messages=len(missed), missed=sum(missed)) if recorder else None)
    return report, signals


def match_signals(cycles, node, base, events, rises):
    """Link only exact one-to-one signal observations to adjacent counter changes."""
    pending = Counter(events)
    seen = Counter()
    observed = {}
    for i, cycle in enumerate(cycles):
        signal = cycle["followers"].get(node, {}).get("signal")
        if signal and signal in pending:
            seen[signal] += 1
            observed[signal] = i + base
    adjacent = {r["last"] for r in rises if r.get("signal") in ("previous", "current")}
    matched = sorted(observed[s] for s, n in pending.items()
                     if n == seen[s] == 1 and observed[s] in adjacent)
    return dict(rise_cycles=matched, unmatched=len(events)-len(matched))
