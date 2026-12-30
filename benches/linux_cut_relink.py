"""Interrupt links in the isolated graph and verify the actual second MP4 boundary."""
import time

from probe_relink import ROUTES
from recording_content import SHORT, stable_tones, stereo_windows


MODES = {"relink-system": ("system",), "relink-microphone": ("microphone",),
         "relink-both": tuple(ROUTES)}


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
    time.sleep(.16)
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
