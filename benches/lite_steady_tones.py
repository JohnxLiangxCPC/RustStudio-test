"""Relate weak decoded tones to the corresponding mixer reads and packet clocks."""
from collections import Counter
import re

from lite_input_marker import read_trace
from recording_content import SHORT


def _weak(channels, count):
    masks = [0]*count
    for side, bit in (("left", 1), ("right", 2)):
        previous = -1
        for index in channels[side]:
            if type(index) is not int or not previous < index < count:
                raise ValueError("invalid steady weak window")
            masks[index] |= bit
            previous = index
    return masks


def _candidate_group(row):
    low, high = row["capture_bounds"]
    return "all" if low else "some" if high else "none"


def _event_class(row):
    if "wait_class" in row:
        # Older compact traces did not carry the final SPA wait.
        return row.get("event_class", "U")
    poll = (row.get("packet") or {}).get("poll") or {}
    phases = poll.get("spa_phases")
    if not phases:
        return "U"
    wait = phases["wait"]["wall_ns"]
    return "L" if wait*48000 >= row["prior_frames"]*10**9 else "S"


def _peer_class(row):
    if "wait_class" in row:
        return row.get("peer_class", "U")
    poll = (row.get("packet") or {}).get("poll") or {}
    count = poll.get("intervening_polls")
    if count is None:
        return "U"
    if count == 0:
        return "N"
    if count != 1:
        return "M"
    from pipewire_cycles import earlier_polls
    earlier = earlier_polls(poll) or {}
    work = poll.get("intervening_work") or {}
    routes = poll.get("route_callbacks")
    if routes:
        if routes == ["peer"]:
            return "W"  # Older reports do not distinguish empty and valid PCM.
        code = "" if routes == ["peer_pcm"] else "E" if routes == ["peer_empty"] else "C"
        kind = "callback"
    elif work.get("timeouts") == 1:
        code, kind = "T", "timeout"
    elif work.get("with_callback") == 0 and "interrupted" in work:
        code, kind = ("I" if work["interrupted"] else "R"), "other"
    else:
        return "W"
    wait = earlier.get(kind, {}).get("wait_ns")
    if wait is None:
        return code+"U" if code else "D"
    return code+("L" if wait*48000 >= row["prior_frames"]*10**9 else "S")


def _gap_windows(rows, count, evidence=None, events=None):
    """Classify each touched bin once, retaining the original rise indicator."""
    labels = {}
    rises = {}
    for row in rows:
        label = row["scope"]
        if label == "matched":
            label = "rise" if row["xruns"] else "flat"
        elif label in ("irregular", "outside", "skipped", "nonforward", "unobserved"):
            # An endpoint outside the observation range still belongs to a
            # known gap. Keep it distinct from audio outside every gap.
            label = "driver_"+label
        elif label != "ambiguous":
            label = "unmatched"
        if label == "rise":
            wait = row.get("wait_ns")
            wait_class = row.get("wait_class")
            if wait_class is None:
                wait_class = ("U" if wait is None else
                              "L" if wait*48000 >= row["prior_frames"]*10**9 else "S")
        if events is not None and label == "rise" and wait_class == "S":
            event = (_event_class(row), _peer_class(row), row.get("direct_phase", "U"))
        start = max(0, row["start"])
        end = min(count*SHORT, row["start"]+row["frames"])
        if start < end:
            for i in range(start//SHORT, (end-1)//SHORT+1):
                labels[i] = "multiple" if i in labels else label
                if evidence is not None:
                    # A rise after return may be shared with the next gap.
                    # Describe it separately and never count it as in-range.
                    detail = label
                    if label == "flat" and row.get("next_xruns"):
                        detail = "flat_then_rise"
                    elif label == "ambiguous" and "capture_bounds" in row:
                        detail = "ambiguous_" + _candidate_group(row)
                    elif label == "rise":
                        detail = {"S": "short", "L": "long", "U": "unknown"}[wait_class]
                    evidence.setdefault(i, set()).add(detail)
                if label == "rise":
                    # A shared bin counts once. A confirmed long wait takes
                    # priority. A missing wait rules out a short-only claim.
                    rises.setdefault(i, set()).add(wait_class)
                    if events is not None and wait_class == "S":
                        events.setdefault(i, set()).add(event)
    return labels, rises


def _native_codes(text, count):
    lines = [line for line in text.splitlines() if line.startswith("Private native tones:")]
    if not lines:
        return None
    pattern = rf"Private native tones: {count} windows, system and microphone LR ([ZPHWUX]{{{count*4}}})"
    if len(lines) != 1 or not (match := re.fullmatch(pattern, lines[0])):
        raise ValueError("invalid native tone coverage")
    return match[1]


def _native_summary(codes, route, masks, labels, outside, joined, totals):
    """Count every native speaker independently at the matching mixer read."""
    groups = Counter()
    weak = Counter()
    decoded = {}
    for i, channels in enumerate(joined):
        source = int(masks[2*i], 16) >> (2*route)
        for side in range(2):
            code = codes[4*i+2*route+side]
            groups[code] += 1
            if source & (1 << side):
                weak[code] += 1
            if channels & (1 << side):
                label = labels.get(i, outside)
                decoded.setdefault(label, Counter())[code] += 1
    if (sum(groups.values()) != 2*len(joined) or sum(weak.values()) != totals["input"]
            or {k: sum(v.values()) for k, v in decoded.items()}
            != {k: v["channels"] for k, v in totals["aac_by_gap"].items()}):
        raise ValueError("inconsistent native tone totals")
    return dict(all=dict(groups), weak_input=dict(weak), weak_aac={k: dict(v) for k, v in decoded.items()})


def _correlation(rows, tail, count, masks, labels, rises):
    """Never add overlapping xrun deltas or double-count a speaker in a bin."""
    prefix, prefix_rises = _gap_windows(rows, count)
    counts = Counter()
    for i, mask in enumerate(masks):
        if not mask:
            continue
        channels = mask.bit_count()
        if i not in prefix and i in labels:
            counts["located"] += channels
        if i in rises:
            if i not in prefix_rises:
                counts["new_rise"] += channels
            waits = rises[i]
            key = "long" if "L" in waits else "unknown" if "U" in waits else "short"
            counts[key] += channels
    return dict(edges=len(tail["rows"]), omitted=tail["omitted"],
                **{key: counts[key] for key in ("located", "new_rise", "long", "short", "unknown")})


def _other_poll_name(codes):
    if len(codes) > 1:
        return "mixed"
    code, = codes
    if len(code) == 1:
        return {"O": "legacy", "M": "multiple", "W": "missing_route", "D": "peer_untimed"}[code]
    kind = {"E": "peer_empty", "C": "local_skip", "T": "timeout",
            "I": "interrupted", "R": "ready"}[code[0]]
    return kind+"_"+{"L": "long", "S": "short", "U": "untimed"}[code[1]]


def _short_events(missing, rises, events, joined, expected):
    """Classify incomplete bins with only short runnable waits on rising edges."""
    counts = Counter()
    weak = Counter()
    peers = Counter()
    other = Counter()
    direct = Counter()
    for i, gap in enumerate(missing):
        if not gap or rises.get(i) != {"S"}:
            continue
        waits = {pair[0] for pair in events[i]}
        key = "long" if "L" in waits else "unknown" if "U" in waits else "short"
        counts[key] += 1
        weak[key] += joined[i].bit_count()
        if key == "short":
            prior = {pair[1] for pair in events[i]}
            # A measured long peer wait is positive evidence even in a
            # mixed bin. Report short only with full earlier coverage.
            unresolved = prior - {"N", "S", "U", "L"}
            group = ("long" if "L" in prior else "unknown" if "U" in prior else
                     "other" if unresolved else "short" if "S" in prior else "none")
            peers[group] += 1
            if group == "other":
                other[_other_poll_name(unresolved)] += 1
            elif group == "none":
                codes = {pair[2] if len(pair) == 3 else "U" for pair in events[i]}
                code = "U" if "U" in codes else "X" if len(codes) > 1 else codes.pop()
                direct[{"B": "before_poll", "T": "transfer", "N": "notify", "R": "resume",
                        "P": "publication_sum", "F": "setup", "A": "after_wait",
                        "M": "multiple", "G": "sum", "S": "short", "U": "unknown",
                        "X": "mixed"}[code]] += 1
    if sum(counts.values()) != expected:
        raise ValueError("inconsistent short wait windows")
    result = dict(windows=dict(counts), weak_channels=dict(weak), other_polls=dict(other))
    if direct:
        result["direct"] = dict(direct)
    return result, dict(peers)


def _driver_windows(rows, missing, rises):
    """Describe anomalous clocks separately from strictly matched rises."""
    bins = {}
    examples = []
    total = 0
    for index, row in enumerate(rows):
        clock = row.get("driver_clock")
        if clock is None:
            continue
        start = max(0, row["start"])
        end = min(len(missing)*SHORT, row["start"]+row["frames"])
        if start >= end:
            continue
        touched = [i for i in range(start//SHORT, (end-1)//SHORT+1) if missing[i] and i not in rises]
        if not touched:
            continue
        low, high = clock["xruns"]
        signal = "all" if low else "some" if high else "none"
        key = clock["location"]+"_"+signal
        for i in touched:
            bins.setdefault(i, set()).add(key)
        total += 1
        if len(examples) < 6:
            examples.append(dict(index=index, first=touched[0], last=touched[-1],
                                 bins=len(touched), frames=row["frames"], **clock))
    counts = Counter(next(iter(v)) if len(v) == 1 else "mixed" for v in bins.values())
    return dict(windows=dict(counts), examples=examples, omitted=total-len(examples))


def _repeated_edges(rows):
    """Retain bounded numeric examples separately from the per-bin counts."""
    counts = Counter()
    samples = []
    for index, row in enumerate(rows):
        if "capture_bounds" not in row:
            continue
        counts[_candidate_group(row)] += 1
        if len(samples) < 4:
            samples.append(dict(index=index, start=row["start"], frames=row["frames"],
                                xruns=row["capture_bounds"], skipped=row["skip_bounds"]))
    return dict(counts=dict(counts), samples=samples)


def _exceptions(missing, evidence, outside, native, route, joined, partial):
    """Keep a disjoint histogram and a bounded set of examples on the mix clock."""
    counts = Counter()
    samples = []
    for i, gap in enumerate(missing):
        if not gap:
            continue
        tags = evidence.get(i, {outside})
        if "long" in tags:
            continue
        reason = "+".join(sorted(tags))
        counts[reason] += 1
        if len(samples) < 8:
            start = i*4+route*2
            codes = None if native is None else native[start:start+2]
            samples.append(dict(bin=i, reason=reason, native=codes, weak=joined[i]))
    if sum(counts.values()) != partial["short"]+partial["unknown"]+partial["without_rise"]:
        raise ValueError("inconsistent incomplete window evidence")
    return dict(counts=dict(counts), samples=samples)


def tone_path(text, returns, audio, frames):
    """One bit per speaker, one time bin per source. Exclude any partial final bin."""
    count = frames//SHORT
    if not 0 < count <= 6000 or audio["windows"] != count:
        raise ValueError("wrong number of steady tone windows")
    masks, activity = read_trace(text, frames)
    native = _native_codes(text, count)
    result = {}
    for route, name in enumerate(("system", "microphone")):
        separate = _weak(audio["independent"][name], count)
        joined = _weak(audio["continuous"][name], count)
        details = returns[name]
        tail = details.get("tone_tail")
        rows = details["rows"]
        if tail is not None:
            if len(tail["rows"])+tail["omitted"] != details["omitted"]:
                raise ValueError("private gap tail disagrees with omitted count")
            rows = rows+tail["rows"]
        evidence = {} if tail is not None else None
        events = {} if tail is not None else None
        labels, rises = _gap_windows(rows, count, evidence, events)
        outside = "unresolved" if (details if tail is None else tail).get("omitted") else "outside"
        by_gap = {}
        totals = Counter(partial_input=0, rise_window=0, aac_partial_input=0, aac_partial_rise=0)
        for i in range(count):
            source, limited = ((int(x, 16) >> (2*route)) & 3 for x in masks[2*i:2*i+2])
            gap = activity[2*i+route] == "G"
            if gap:
                totals["partial_input"] += 1
            if i in rises:
                totals["rise_window"] += 1
            for stage, value in (("input", source), ("limited", limited),
                                 ("mp4", separate[i]), ("aac", joined[i])):
                totals[stage] += value.bit_count()
            # A speaker can recover and become weak again. Group by the first
            # measured weak stage, even if the intermediate stage recovered.
            totals["aac_input"] += (joined[i] & source).bit_count()
            totals["aac_mix"] += (joined[i] & limited & ~source).bit_count()
            totals["aac_decode"] += (joined[i] & ~(source | limited)).bit_count()
            totals["mp4_only"] += (separate[i] & ~joined[i]).bit_count()
            if joined[i]:
                label = labels.get(i, outside)
                group = by_gap.setdefault(label, Counter())
                group["windows"] += 1
                group["channels"] += joined[i].bit_count()
                group["partial"] += joined[i].bit_count() if gap else 0
                group["input"] += (joined[i] & source).bit_count()
                group["mix"] += (joined[i] & limited & ~source).bit_count()
                group["decode"] += (joined[i] & ~(source | limited)).bit_count()
            if gap:
                totals["aac_partial_input"] += joined[i].bit_count()
                if i in rises:
                    totals["aac_partial_rise"] += joined[i].bit_count()
        for key, total in (("channels", "aac"), ("partial", "aac_partial_input"),
                           ("input", "aac_input"), ("mix", "aac_mix"), ("decode", "aac_decode")):
            if sum(group[key] for group in by_gap.values()) != totals[total]:
                raise ValueError("inconsistent weak window classification")
        result[name] = dict(totals, aac_by_gap={k: dict(v) for k, v in by_gap.items()})
        from lite_missing_runs import positions, summarize
        runs = positions(text, name, count*SHORT)
        if runs is not None:
            stages = [[(int(c, 16) >> (2*route)) & 3 for c in masks[k::2]] for k in (0, 1)]
            result[name]["loss_positions"] = summarize(runs, activity[route::2], *stages, joined)
        if tail is not None:
            result[name]["tail"] = _correlation(details["rows"], tail, count, joined, labels, rises)
            # Count the mixer's gap flag once per input and 10 ms, independent
            # of the two weak speaker bits. Equal marginal counts need not overlap.
            missing = [int(c == "G") for c in activity[route::2]]
            partial = _correlation(details["rows"], tail, count, missing, labels, rises)
            matched = partial["long"]+partial["short"]+partial["unknown"]
            partial["without_rise"] = totals["partial_input"]-matched
            partial["without_gap"] = totals["rise_window"]-matched
            result[name]["partial_wait"] = partial
            short, peers = _short_events(missing, rises, events, joined, partial["short"])
            result[name].update(short_events=short, short_peers=peers)
            result[name]["repeated_edges"] = _repeated_edges(rows)
            driver = _driver_windows(rows, missing, rises)
            if sum(driver["windows"].values()) > partial["without_rise"]:
                raise ValueError("driver windows exceed unmatched bins")
            result[name]["driver_windows"] = driver
            result[name]["exceptions"] = _exceptions(missing, evidence, outside, native, route,
                                                     joined, partial)
        if native is not None:
            result[name]["native"] = _native_summary(native, route, masks, labels, outside, joined, result[name])
    return result
