"""Check saved native follower evidence against counter totals and packet matches."""

from native_capture import TRACKS, count
from native_cycles import RADIUS
from native_signals import signal_summary


def check_cycles(row):
    if set(row["cycles"]) != set(TRACKS):
        raise ValueError("missing driver evidence")
    for name, total in zip(TRACKS, row["xruns"], strict=True):
        track = row["cycles"][name]
        size, flat, events = track["cycles"], track["flat"], track["events"]
        n, measured = flat["observations"], flat["measured"]
        quantiles = [flat[k] for k in ("p50_ns", "p95_ns", "peak_ns")]
        if (not all(map(count, (size, n, measured))) or size < 2 or measured > n or n + len(events) >= size
                or (measured and (not all(map(count, quantiles)) or sorted(quantiles) != quantiles))
                or (not measured and quantiles != [None]*3)):
            raise ValueError("invalid flat driver timing")
        aligned = {r["index"] for r in row["capture"][name] if r["status"] == "unique" and r["aligned"] is True}
        end, observed = 0, 0
        controls = {}
        for event in events:
            a, b, delta = (event[k] for k in ("start", "end", "delta"))
            if not all(map(count, (a, b, delta))) or not end <= a < b < size or not delta:
                raise ValueError("invalid xrun transition")
            observed += delta
            end = b
            relation = event["relation"]
            fields = {"start", "end", "delta", "relation"}
            if relation == "unpaired":
                if set(event) != fields:
                    raise ValueError("unpaired increase cannot own a cycle")
                continue
            if b != a+1 or relation not in ("inside", "following", "outside", "ambiguous"):
                raise ValueError("invalid xrun attribution")
            if relation in ("inside", "following"):
                fields.update(("gap", "mixer_loss"))
                if not count(event["gap"]) or event["mixer_loss"] is not (event["gap"] in aligned):
                    raise ValueError("inconsistent packet attribution")
            fields.update(("signal", "state", "wake_ns", "before", "after"))
            if set(event) != fields or event["signal"] not in (
                    "unknown", "early", "late", "current", "previous", "repeated", "reversed"):
                raise ValueError("invalid driver signal")
            state = event["state"]
            timed = event["signal"] in ("previous", "current") and state in ("ordered", "finish_before_wake")
            if (state not in ("not_triggered", "unknown", "wake_before_signal", "finish_before_wake", "ordered")
                    or (timed and not count(event["wake_ns"])) or (not timed and event["wake_ns"] is not None)):
                raise ValueError("unqualified capture wake")
            for side, direction in (("before", -1), ("after", 1)):
                if event[side] is None:
                    continue
                index, wake = event[side]
                if (not count(index) or not 0 < index < size or not 1 <= (index-b)*direction <= RADIUS
                        or not count(wake) or not measured or wake > flat["peak_ns"]
                        or controls.setdefault(index, wake) != wake):
                    raise ValueError("invalid nearby wake")
        if "signals" in track:
            signal_summary(row, name)
        if observed != total:
            raise ValueError("inconsistent xrun total")
        if len(controls) > measured or any(event["end"] in controls for event in events):
            raise ValueError("control is not a flat observation")


def return_comparisons(events, runs):
    """Compare an observed return with controls outside a complete run of rises."""
    totals = {r["index"]: r["xrun_delta"] for r in runs
              if r["status"] == "unique" and r["aligned"] is True}
    result = []
    for i, event in enumerate(events):
        if event["relation"] != "following" or not event["mixer_loss"]:
            continue
        gap = event["gap"]
        first = i
        while first > 0:
            previous = events[first-1]
            if (previous["relation"] != "inside" or previous["gap"] != gap
                    or previous["end"] != events[first]["start"]):
                break
            first -= 1
        # A missing or disjoint rise cannot borrow the control of a later one.
        if first == i or sum(e["delta"] for e in events[first:i]) != totals[gap]:
            continue
        before, after = events[first]["before"], event["after"]
        wake = event["wake_ns"]
        higher = None
        if before is not None and after is not None and wake is not None:
            higher = wake > max(before[1], after[1])
        result.append(dict(gap=gap, first=events[first]["end"], returned=event["end"],
                           before=before, after=after, wake_ns=wake, above_both=higher))
    return result


def wake_summary(rows):
    """Summarize validated recordings, retaining failed and zero-increment takes."""
    result = []
    for row in rows:
        item = dict(number=row["number"], fps=row["fps"], period=row["period"], nice=row["nice"])
        result.append(item)
        for field in ("reference_ms", "driver_mode", "secondary_period"):
            if field in row:
                item[field] = row[field]
        if "error" in row:
            item["error"] = row["error"]
            continue
        if "dispatch" in row:
            from native_dispatch import summarize
            item["dispatch"] = summarize(row)
        if "cycles" not in row:
            raise ValueError("recording predates driver wake observations")
        for source in TRACKS:
            track = row["cycles"][source]
            groups = {}
            for event in track["events"]:
                key = event["relation"]
                if "mixer_loss" in event:
                    key += "_loss" if event["mixer_loss"] else "_unconfirmed"
                group = groups.setdefault(key, dict(changes=0, increments=0, measured=0,
                                                    peak_ns=None, paired=0, above_both=0))
                group["changes"] += 1
                group["increments"] += event["delta"]
                wake = event.get("wake_ns")
                if wake is None:
                    continue
                group["measured"] += 1
                group["peak_ns"] = max(group["peak_ns"] or 0, wake)
                if event["before"] is not None and event["after"] is not None:
                    group["paired"] += 1
                    group["above_both"] += wake > max(event["before"][1], event["after"][1])
            item[source] = dict(missing=row[source], flat=track["flat"], groups=groups,
                                returns=return_comparisons(track["events"], row["capture"][source]))
            if "signals" in track:
                item[source]["signals"] = signal_summary(row, source)
    return result
