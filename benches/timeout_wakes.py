"""Separate old PipeWire notifications from measured wakes at a route return."""
from collections import Counter

from probe_drivers import INPUTS, NODES
from recording_xruns import observe_wake, wake_stats


def capture_wakes(cycles):
    """Read both streams on the verified shared clock. Never reuse a stale signal."""
    latest = [0, 0]
    last_seen = [None, None]
    states = [Counter(), Counter()]
    delays = [[], []]
    returns = []
    total = 0
    prior = None
    for i, cycle in enumerate(cycles):
        # A missed profiler sequence cannot prove the previous quantum's bounds.
        adjacent = prior if prior and prior["sequence"] + 1 == cycle["sequence"] else None
        pair = {}
        for k, node in enumerate(NODES):
            sample, _, latest[k] = observe_wake(cycle, adjacent, node, latest[k])
            state = sample["signal_state"] if node in cycle["inputs"] else "absent"
            states[k][state] += 1
            if sample["wake_ns"] is not None:
                delays[k].append(sample["wake_ns"])
            pair[INPUTS[k]] = dict(signal=state, state=sample["state"],
                                   offset_ns=sample["signal_ns"], wake_ns=sample["wake_ns"])
        for k, node in enumerate(NODES):
            if node not in cycle["inputs"]:
                continue
            left = last_seen[k]
            if left is not None and i > left + 1:
                total += 1
                if len(returns) < 16:
                    previous = cycles[left]
                    returns.append(dict(source=INPUTS[k], cycle=i, absent=i-left-1,
                                        skipped=cycle["sequence"]-previous["sequence"]-(i-left),
                                        xruns=cycle["inputs"][node]-previous["inputs"][node],
                                        pair=pair))
            last_seen[k] = i
        prior = cycle
    summary = {key: dict(signals=dict(states[k]), **wake_stats(len(cycles), delays[k]))
               for k, key in enumerate(INPUTS)}
    return dict(inputs=summary, returns=returns, omitted=total-len(returns))
