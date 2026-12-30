"""Interrupt links in the isolated graph and verify the actual second MP4 boundary."""
import time

from probe_relink import ROUTES
from recording_content import SHORT, stable_tones, stereo_windows


MODES = {"relink-system": ("system",), "relink-microphone": ("microphone",),
         "relink-both": tuple(ROUTES), "disconnect-both": tuple(ROUTES)}
MIXED = {"mixed-" + key.removeprefix("relink-"): routes
         for key, routes in MODES.items() if key.startswith("relink-")}
MODES.update(MIXED)
DISCONNECT = ("disconnect-both", "disconnect-gaps")
MODES["disconnect-gaps"] = tuple(ROUTES)


def check_nodes(objects, graph):
    current = {o["id"]: o["info"]["props"]["object.serial"] for o in objects
               if o["type"] == "PipeWire:Interface:Node"}
    for pair in ROUTES.values():
        for port in pair:
            node, serial = graph[port.split(":")[0]]
            if current.get(node) != serial:
                raise ValueError("audio endpoint changed during the link trial")


def check_detached(objects, graph, initial, routes):
    check_nodes(objects, graph)
    for name, (_, target) in ROUTES.items():
        node = graph[target.split(":")[0]][0]
        incoming = [link["info"] for link in objects if link["type"] == "PipeWire:Interface:Link"
                    and link["info"]["input-node-id"] == node]
        expected = [] if name in routes else sorted(initial[name].values())
        if (any(link["state"] != "active" for link in incoming)
                or sorted(int(link["props"]["object.serial"]) for link in incoming) != expected):
            raise ValueError("unexpected capture links during disconnection")


def check_replaced(initial, final, routes):
    old = {s for pair in initial.values() for s in pair.values()}
    for name in ROUTES:
        if name in routes:
            if old.intersection(final[name].values()):
                raise ValueError("original link survived a requested disconnection")
        elif initial[name] != final[name]:
            raise ValueError("continuous input link changed")


def interrupt(mode, graph, dump, link, *, mic_port="tone-mic:capture"):
    from pipewire_retry_recording import capture_links

    ports = {**ROUTES, "microphone": (mic_port, ROUTES["microphone"][1])}
    routes = MODES[mode]
    before = dump()
    check_nodes(before, graph)
    initial = capture_links(before, graph, mic_port=mic_port)
    start = time.monotonic_ns()
    for name in routes:
        link(*ports[name], "-d")
    check_detached(dump(), graph, initial, routes)
    confirmed = time.monotonic_ns()
    if mode in DISCONNECT:
        return dict(routes=routes, disconnect_ns=confirmed-start)
    # Both streams stopped sharing a clock. Keep their simultaneous
    # outage below the 200 ms history, including control round trips.
    time.sleep(.10 if len(routes) == 2 else .16)
    check_detached(dump(), graph, initial, routes)
    restore = time.monotonic_ns()
    for name in routes:
        link(*ports[name])
    after = dump()
    check_nodes(after, graph)
    check_replaced(initial, capture_links(after, graph, mic_port=mic_port), routes)
    end = time.monotonic_ns()
    return dict(routes=routes, disconnect_ns=confirmed-start, detached_ns=restore-confirmed,
                reconnect_ns=end-restore)


def mixed_interrupt(mode, graph, dump, link, pause):
    """Hold the second link change at the usual offset from the first partial."""
    if mode not in MIXED:
        raise ValueError("expected a mixed interruption trial")
    start = time.monotonic()

    def until(offset):
        remaining = start + offset - time.monotonic()
        if remaining <= 0:
            raise ValueError("missed mixed interruption deadline")
        time.sleep(remaining)

    until(.4)
    first = interrupt(mode, graph, dump, link)
    until(1.15)
    stopped = pause()
    until(1.75)
    last = interrupt(mode, graph, dump, link)
    return dict(last, first=first), stopped


def mixed_recovery(audio, pcm, routes, returns):
    """Require two marked interruptions separated by a distinct unmarked loss."""
    cut, restart = audio["restarts"]
    runs = audio["recovery"]
    if (len(runs) != 3 or not (runs[0]["end"] < cut < runs[1]["start"]
            and runs[1]["end"] < runs[2]["start"] < restart < runs[2]["end"])):
        raise ValueError("expected separate losses before, between and across cuts")
    results = []
    for i, run in enumerate(runs):
        sources = set(ROUTES if i == 1 else routes)
        start, end = run["start"], run["end"]
        owners = {}
        for span in audio["ranges"]:
            if not start <= span["start"] < end:
                continue
            for name in ROUTES:
                if name not in span:
                    continue
                indices = span[name]["gaps"]
                if len(indices) != 1 or owners.setdefault(name, indices[0]) != indices[0]:
                    raise ValueError("expected one timestamp gap per interrupted input")
        if set(owners) != sources:
            raise ValueError("unexpected input loss in mixed trial")
        for name, index in owners.items():
            if ("pause" in returns[name][index]["reasons"]) != (i != 1):
                raise ValueError("stream pause does not match the link change")
        delay = run["independent"]["delay"]
        if delay["both"] is None or delay != run["continuous"]["delay"]:
            raise ValueError("missing or inconsistent mixed recovery")
        if end-start < SHORT:
            raise ValueError("missing full tone window in mixed trial")
        center = (start+end-SHORT)//2
        for mode in ("independent", "continuous"):
            for channel in stereo_windows(pcm[mode], [center]).values():
                for name in ROUTES:
                    if channel[name] != ("0" if name in sources else "1"):
                        raise ValueError("unexpected tone during mixed interruption")
        results.append(dict(start=start, end=end, owners=owners, recovery_frames=delay["both"]))
    for name in routes:
        if len({r["owners"][name] for r in results}) != 3:
            raise ValueError("timestamp gap reused across interruptions")
    return results


def verify(row, pcm):
    """Check each side of the cut independently, then require both tones for 50 ms."""
    audio = row["audio_trace"]
    routes = row["relink_check"]["routes"]
    if audio["restarts"] != [46400, 94400]:
        raise ValueError("unexpected second presentation boundary")
    restart = audio["restart"]
    limit = row["captured_frames"] * 1600
    results = {}
    for mode in ("independent", "continuous"):
        # The last 10 ms of file 2 and the first 10 ms of file 3.
        edges = stereo_windows(pcm[mode], [restart-SHORT, restart])
        for signals in edges.values():
            for name in ROUTES:
                if signals[name] != ("00" if name in routes else "11"):
                    raise ValueError(f"{mode} {name} signal does not match the interrupted links at the cut")
        flags = stereo_windows(pcm[mode], range(restart, limit-SHORT+1, SHORT))
        results[mode] = stable_tones(flags)
    if results["independent"] != results["continuous"]:
        raise ValueError("independent and continuous tone recovery differ")
    # Reconstruct per-file loss without attributing every missing frame to a link change.
    split = {name: [0, 0, 0] for name in ROUTES}
    for span in audio["ranges"]:
        for piece in span["files"]:
            index = ("00001.mp4", "00002.mp4", "00003.mp4").index(piece["file"])
            for name in ROUTES:
                if name in span:
                    split[name][index] += piece["frames"]
    if any(sum(sizes) != row["reported_missing_frames"][name] for name, sizes in split.items()):
        raise ValueError("per-file and whole-take input losses disagree")
    return dict(missing_by_file=split, recovery_from_cut=results)


def boundaries(text, audio):
    """Keep a returning buffer's discontinuity flags independent of the worker timing."""
    from recording_xrun_windows import returning_packets

    return {name: returning_packets(text, name, audio[name]["gaps"]) for name in ROUTES}


def pause_coverage(text, audio, returns):
    """Cross-check stderr against unique returning packets on the mix timeline."""
    expected = []
    summaries = []
    result = {}
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        result[name] = {}
        if audio[name].get("omitted_gaps"):
            continue
        by_gap = {}
        for kind in ("single-input", "shared"):
            total = marked = 0
            for span in audio["ranges"]:
                if name not in span or (kind == "shared") != all(s in span for s in ROUTES):
                    continue
                total += span["frames"]
                owners = span[name]["gaps"]
                if len(owners) == 1 and "pause" in returns[name][owners[0]]["reasons"]:
                    marked += span["frames"]
                    index = owners[0]
                    by_gap[index] = by_gap.get(index, 0) + span["frames"]
            if total:
                result[name][kind] = dict(marked=marked, total=total)
            if marked:
                expected.append(f"{label} PipeWire stream pauses marked gaps covering "
                                f"{marked} of {total} {kind} missing frames. "
                                "Check input routing and source availability.")
        if len(by_gap) > 1:
            best = min(by_gap, key=lambda index: (-by_gap[index], index))
            summaries.append(f"{label} pause markers on {len(by_gap)} distinct timestamp gaps. "
                             f"Largest mix loss {by_gap[best]} frames at gap {best}.")
    if [line for line in text.splitlines() if "pause markers on" in line] != summaries:
        raise ValueError("repeated pause summary disagrees with mix coverage")
    if [line for line in text.splitlines() if "PipeWire stream pauses" in line] != expected:
        raise ValueError("stream pause hints disagree with mix coverage")
    return result


def clock_failure(text, status):
    """Accept only the explicit positive video lead beyond the 200 ms guard."""
    import re

    messages = re.findall(r"PipeWire video and audio clocks outside 200 ms history: "
                          r"video PTS (\d+\.\d{3}) ms ahead of latest audio", text)
    pictures = re.findall(r"^Interrupted deliveries: (\d+) submitted pictures$", text, re.M)
    if (status != 1 or len(pictures) != 1 or not messages or len(set(messages)) != 1
            or int(messages[0].replace(".", "")) <= 200000):
        raise ValueError(f"expected clock protection, exit {status}, reports {len(messages)}, "
                         f"picture counts {len(pictures)}")
    return dict(status=status, video_lead_us=int(messages[0].replace(".", "")), submitted=int(pictures[0]))


def protected_stop(proc, log, folder, saved, inspect, *, gaps=False):
    from linux_cut_stop import prefix

    status = proc.wait(timeout=5)
    log.seek(0)
    text = log.read()
    result = clock_failure(text, status)
    count = len(list(folder.glob("[0-9][0-9][0-9][0-9][0-9].mp4")))
    if count not in (1, 2) or prefix(folder, count)[:1] != saved:
        raise ValueError("interruption changed or removed the published prefix")
    review = inspect(folder, 30, result["submitted"], interrupted=True, edited=True)
    edits = review["edits"]
    if len(edits) != count or any(e["frames"] != 48000 or e["seeks"] <= 0 for e in edits):
        raise ValueError("interrupted prefix is not independently playable")
    if gaps:
        result["buffers"] = interrupted_buffers(text, review["pictures"]*1600, check_reads=True)
    return dict(**result, published=count, edits=edits, weak_windows=review["weak"])


def buffer_split(lines, shared, missing, holes):
    """Bound simultaneous holes using measured loss classes and the two shared spans."""
    import re

    found = [s for s in lines if s.startswith("Simultaneous buffer gaps")]
    if len(found) != 1:
        raise ValueError("expected one interrupted buffer report")
    match = re.fullmatch(r"Simultaneous buffer gaps \(stereo frames\): (\d+) in published MP4s, (\d+) outside",
                         found[0])
    if not match:
        raise ValueError("expected known published buffer loss")
    counts = list(map(int, match.groups()))
    nonholes = sum(n-h for n, h in zip(missing, holes, strict=True))
    if (any(not 0 <= h <= n for h, n in zip(holes, missing))
            or not 0 < sum(shared) <= min(missing)
            or not 0 < sum(counts) <= min(holes)
            or not 0 <= sum(shared)-sum(counts) <= nonholes
            or any(not 0 <= n <= s for n, s in zip(counts, shared, strict=True))):
        raise ValueError("impossible shared buffer publication")
    return dict(holes=counts, shared=shared, per_input=holes, nonholes=nonholes)


def interrupted_buffers(text, saved, *, check_reads=False):
    from audio_gaps import interrupted_coverage, mix_losses, shared_publication

    mix = interrupted_coverage(text, require_classes=True)
    coverage = mix["coverage"]
    mixed = coverage["mixed_frames"]
    if coverage["preroll_frames"] or not 0 < saved < mixed:
        raise ValueError("expected a decoded prefix and an unconfirmed tail")
    names = ("system", "microphone")
    both = mix["missing"]["Both inputs"]
    inputs = {k: dict(missing=mix["missing"][k.title()]) for k in names}
    traces = mix_losses(text, inputs, both, mixed, check_longest=False, allow_unclassified=True)
    if not traces or not all(traces[k]["complete"] for k in names):
        raise ValueError("missing interrupted input positions")
    left, right = (traces[k]["spans"] for k in names)
    inside = sum(max(0, min(saved, a["start"]+a["frames"], b["start"]+b["frames"])
                     - max(a["start"], b["start"])) for a in left for b in right)
    lines = text.splitlines()
    if shared_publication(lines, both) != dict(minimum=inside, maximum=inside):
        raise ValueError("shared loss differs from decoded video cut")
    counts = buffer_split(lines, [inside, both-inside], [inputs[k]["missing"] for k in names],
                          [mix["breakdown"][k.title()]["holes"] for k in names])
    if check_reads:
        counts["input_split"] = input_buffer_split(lines, counts["per_input"])
        counts["read_spans"] = verify_buffer_reads(text, traces, mix["breakdown"], saved, counts["holes"],
                                                   published=counts["input_split"])
    return dict(**counts, saved=saved, mixed=mixed)


def input_buffer_split(lines, totals):
    import re

    result = {}
    for name, total in zip(("System", "Microphone"), totals, strict=True):
        prefix = f"{name} buffer gaps"
        rows = [s for s in lines if s.startswith(prefix)]
        if not total and not rows:
            result[name.lower()] = [0, 0]
            continue
        pattern = rf"{prefix} \(stereo frames\): (\d+) in published MP4s, (\d+) outside"
        if not total or len(rows) != 1 or not (m := re.fullmatch(pattern, rows[0])):
            raise ValueError("expected one published buffer gap split per affected input")
        pair = list(map(int, m.groups()))
        if sum(pair) != total:
            raise ValueError("published buffer split differs from whole input")
        result[name.lower()] = pair
    return result


def verify_buffer_reads(text, traces, breakdown, saved, expected, *, published=None):
    """Clip each retained missing region and its intersection independently."""
    from preview_delivery import read_losses, read_parts, refresh_totals

    ranges = []
    sizes = []
    for name in ("system", "microphone"):
        trace = traces[name]
        totals = refresh_totals(text, name, trace, scope="recording")
        reads = read_losses(text, name, trace, totals, scope="recording")
        classes = breakdown[name.title()]
        if not reads or any(sum(r[key] for r in reads) != classes[label]
                            for key, label in (("expired", "expired"), ("hole", "holes"), ("pending", "underrun"))):
            raise ValueError("missing or inconsistent read classifications")
        sizes.append(len(reads))
        holes = [(a, b) for a, b, _, kind in read_parts(reads) if kind == "hole"]
        if published is not None:
            before = sum(max(0, min(saved, b)-a) for a, b in holes)
            after = sum(max(0, b-max(saved, a)) for a, b in holes)
            if [before, after] != published[name]:
                raise ValueError("input buffer split disagrees with per-read hole positions")
        ranges.append(iter(holes))
    # The two inputs need not split the same missing run at the same frame.
    x, y = ranges
    a, b = next(x, None), next(y, None)
    inside = outside = 0
    while a and b:
        start, end = max(a[0], b[0]), min(a[1], b[1])
        inside += max(0, min(saved, end)-start)
        outside += max(0, end-max(saved, start))
        if a[1] < b[1]:
            a = next(x, None)
        else:
            b = next(y, None)
    if [inside, outside] != expected:
        raise ValueError("buffer report disagrees with per-read hole positions")
    return sizes
