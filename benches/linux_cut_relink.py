"""Interrupt links in the isolated graph and verify the actual second MP4 boundary."""
import time

from probe_relink import ROUTES
from recording_content import SHORT, stable_tones, stereo_windows


MODES = {"relink-system": ("system",), "relink-microphone": ("microphone",),
         "relink-both": tuple(ROUTES), "disconnect-both": tuple(ROUTES)}
MIXED = {"mixed-" + key.removeprefix("relink-"): routes
         for key, routes in MODES.items() if key.startswith("relink-")}
MODES.update(MIXED)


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


def interrupt(mode, graph, dump, link):
    from pipewire_retry_recording import capture_links

    routes = MODES[mode]
    before = dump()
    check_nodes(before, graph)
    initial = capture_links(before, graph)
    start = time.monotonic_ns()
    for name in routes:
        link(*ROUTES[name], "-d")
    check_detached(dump(), graph, initial, routes)
    confirmed = time.monotonic_ns()
    if mode == "disconnect-both":
        return dict(routes=routes, disconnect_ns=confirmed-start)
    # Both streams stopped sharing a clock. Keep their simultaneous
    # outage below the 200 ms history, including control round trips.
    time.sleep(.10 if len(routes) == 2 else .16)
    check_detached(dump(), graph, initial, routes)
    restore = time.monotonic_ns()
    for name in routes:
        link(*ROUTES[name])
    after = dump()
    check_nodes(after, graph)
    check_replaced(initial, capture_links(after, graph), routes)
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
    import re
    from pipewire_cycles import packet_reasons

    result = {}
    for name in ROUTES:
        rows = re.findall(rf"^{name} gap native: (\d+) packet \d+ driver (unknown|\d+), "
                          r"available \d+ to \d+, discontinuity (?:true|false) to (true|false), "
                          r"reasons [a-z_+]+ to ([a-z_+]+), empty .*?$", text, re.M)
        result[name] = []
        for i, (item, gap) in enumerate(zip(rows, audio[name]["gaps"], strict=True)):
            index, step, marked, reasons = item
            if int(index) != i:
                raise ValueError("out-of-order link return")
            result[name].append(dict(start=gap["start"], driver=None if step == "unknown" else int(step),
                                     reasons=packet_reasons(reasons, marked == "true")))
    return result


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


def protected_stop(proc, log, folder, saved, inspect):
    from linux_cut_stop import prefix

    status = proc.wait(timeout=5)
    log.seek(0)
    result = clock_failure(log.read(), status)
    count = len(list(folder.glob("[0-9][0-9][0-9][0-9][0-9].mp4")))
    if count not in (1, 2) or prefix(folder, count)[:1] != saved:
        raise ValueError("interruption changed or removed the published prefix")
    review = inspect(folder, 30, result["submitted"], interrupted=True, edited=True)
    edits = review["edits"]
    if len(edits) != count or any(e["frames"] != 48000 or e["seeks"] <= 0 for e in edits):
        raise ValueError("interrupted prefix is not independently playable")
    return dict(**result, published=count, edits=edits, weak_windows=review["weak"])
