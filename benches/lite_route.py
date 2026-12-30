"""Compare PipeWire followers on the exact cycles of a raw input gap."""
from collections import defaultdict

from pipewire_cycles import follower_state, ticks, unsigned
from worker_trace_pair import NODES

ROUTES = {
    "system": {"capture": NODES[0], "monitor": "test-output", "player": "pw-play"},
    "microphone": {"capture": NODES[1], "source": "tone-mic"},
}


class RouteTrace:
    """Index one verified shared-driver observation without exporting node IDs."""

    def __init__(self, records, graph, cycles):
        self.cycles = cycles
        self.positions = defaultdict(list)
        by_clock = {}
        for i, cycle in enumerate(cycles):
            self.positions[ticks(cycle["stamp"])].append(i)
            by_clock[cycle["clock"], cycle["stamp"]] = i
        if len(by_clock) != len(cycles):
            raise ValueError("duplicate connected clock")
        names = {node for route in ROUTES.values() for node in route.values()}
        self.samples = [{} for _ in cycles]
        self.timing = [{} for _ in cycles]
        active = None
        for item in records:
            kind = item.get("type")
            if kind == "info":
                active = None
            elif kind == "clock":
                active = by_clock.get((item["id"], item["nsec"]))
            elif active is not None and kind == "follower" and item.get("name") in names:
                name = item["name"]
                sample = self.samples[active]
                if name in sample or unsigned(item, "id") != graph[name][0]:
                    raise ValueError("ambiguous connected follower")
                state = follower_state(item)
                wait = item["awake"]-item["signal"] if state == "ordered" else None
                sample[name] = (unsigned(item, "xrun_count"), state, wait)
                if name in NODES and state == "ordered":
                    self.timing[active][name] = dict(
                        signal_ns=item["signal"]-cycles[active]["stamp"],
                        work_ns=item["finish"]-item["awake"])
        for sample, cycle in zip(self.samples, cycles, strict=True):
            for node in NODES:
                if node not in sample or sample[node][0] != cycle["inputs"][node]:
                    raise ValueError("capture counters disagree with driver trace")

    def capture_cycles(self, origin):
        """Keep intact ticks as controls, including either side of a profiler break."""
        result = []
        for cycle, sample, timing in zip(self.cycles, self.samples, self.timing, strict=True):
            row = dict(start=(cycle["stamp"]*48000+999_999_999)//1_000_000_000-origin,
                       period=cycle["duration"], sequence=cycle["sequence"]-self.cycles[0]["sequence"])
            for source, node in zip(("system", "microphone"), NODES, strict=True):
                count, state, wait = sample[node]
                row[source] = dict(xruns=count-self.samples[0][node][0], state=state,
                                   wait_ns=wait, **timing.get(node, {}))
            result.append(row)
        return result

    def gap(self, name, before, after):
        if before >= after:
            return dict(status="nonforward")
        starts, ends = self.positions.get(before), self.positions.get(after)
        if not starts or not ends:
            return dict(status="unmatched")
        if len(starts) != 1 or len(ends) != 1:
            return dict(status="ambiguous")
        left, right = starts[0], ends[0]
        for i in range(left, right):
            a, b = self.cycles[i:i+2]
            if (b["sequence"] != a["sequence"]+1
                    or ticks(b["stamp"])-ticks(a["stamp"]) != a["duration"]):
                return dict(status="incomplete")
        result = dict(status="matched", first_edge=left, edges=right-left)
        for role, node in ROUTES[name].items():
            points = [s.get(node, (None, "absent", None)) for s in self.samples[left:right+1]]
            counts, states, waits = zip(*points)
            changes = [None if a is None or b is None else b-a for a, b in zip(counts, counts[1:])]
            if any(d is not None and d < 0 for d in changes):
                raise ValueError("connected follower counter reset")
            result[role] = dict(xruns=changes, states=states, wait_ns=waits)
        return result
