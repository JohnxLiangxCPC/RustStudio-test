"""Relate actual mixer misses to observed packet gaps on each input separately."""

TRACKS = ("system", "microphone")


def period_for(row, name):
    if "secondary_period" in row and row["driver_mode"] == name:
        return row["secondary_period"]
    return row["period"]


def describe(traces, edges):
    from probe_pressure import locate_gap

    result = {}
    for name in TRACKS:
        raw = edges[name]
        cuts = {x for e in raw for x in (e["start"], e["start"] + e["frames"])}
        runs = result[name] = []
        for span in traces[name]["spans"]:
            start = span["start"]
            stop = start + span["frames"]
            # A raw jump may cover only part of a loss. Clock resets can also
            # put a second jump inside the first one.
            bounds = [start, *sorted(x for x in cuts if start < x < stop), stop]
            for left, right in zip(bounds, bounds[1:]):
                match = locate_gap(raw, left)
                if match["status"] == "unique":
                    edge = raw[match["index"]]
                    match["aligned"] = edge.get("aligned")
                runs.append(dict(start=left, end=right, **match))
    return result


def count(value):
    return type(value) is int and value >= 0


def reconcile(row):
    """Rebuild the mixer regions without counting a split packet's wait twice."""
    positions = {}
    if set(row["capture"]) != set(TRACKS):
        raise ValueError("missing capture track")
    for name, total in zip(TRACKS, row["xruns"], strict=True):
        covered = positions[name] = set()
        previous = 0
        gaps = {}
        for run in row["capture"][name]:
            left, right = run["start"], run["end"]
            if not (count(left) and count(right) and previous <= left < right <= 96000):
                raise ValueError("invalid capture loss interval")
            covered.update(range(left, right))
            previous = right
            if run["status"] in ("unmatched", "ambiguous"):
                if run.keys() != {"start", "end", "status"}:
                    raise ValueError("unattributed loss has packet data")
                continue
            wait, delta, aligned = run["wait_ns"], run["xrun_delta"], run["aligned"]
            i, offset, length, prior = (run[k] for k in ("index", "offset", "frames", "prior_frames"))
            if (run["status"] != "unique" or not all(map(count, (i, offset, length, prior))) or not prior
                    or offset + right - left > length or (wait is not None and not count(wait))
                    or (delta is not None and (not count(delta) or delta > total))
                    or (aligned is not None and type(aligned) is not bool)
                    or (aligned is True and prior != period_for(row, name))):
                raise ValueError("invalid packet evidence")
            long = None if wait is None else wait * 48000 >= prior * 1_000_000_000
            key = (left - offset, length, prior, wait, delta, aligned)
            if run["waited_period"] is not long or gaps.setdefault(i, key) != key:
                raise ValueError("inconsistent packet wait or gap")
    if "levels" in row:
        from native_levels import validate
        validate(row["levels"], positions["system"] & positions["microphone"], 96000)
    w = row["peak_work"]
    for region, left, right in ((w["before"], 0, w["start"]), (w, w["start"], w["end"]),
                                (w["after"], w["end"], 96000)):
        system, mic = ({i for i in positions[k] if left <= i < right} for k in TRACKS)
        if (len(system), len(mic), len(system & mic)) != (region["system"], region["microphone"], region["both"]):
            raise ValueError("capture positions disagree with mixer region")
