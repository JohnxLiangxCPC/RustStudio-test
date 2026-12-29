"""Check microphone pin reuse across successive streams on disposable PipeWire graphs."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import signal
import subprocess as sp
import tempfile
import time

from worker_trace_pair import NODES, PORTS, REMOTE, counters, sample, stop, wait_for


def compare(records, trace, totals, graph):
    """Match only cycles inside this open stream, never across a restart."""
    if len(trace) != 2 or any(len(channel) < 2 for channel in trace):
        raise ValueError("incomplete retry trace")
    first = max(channel[0][0] for channel in trace)
    last = min(channel[-1][0] for channel in trace)
    if first >= last:
        raise ValueError("no common graph interval")
    # Invert the nearest-frame rounding used by GraphTime and tick_index.
    lower = (first * 10**9 - 500_000_000 + 47999) // 48000
    upper = ((last + 1) * 10**9 - 500_000_001) // 48000
    for item in records:
        if (item.get("type") == "follower" and item["name"] in NODES
                and item["id"] != graph[item["name"]][0]):
            raise ValueError("unexpected follower identity")
    matched = {}
    profile = counters(records, lower, upper, matched=matched)
    result = {}
    for name, channel, total in zip(("system", "microphone"), trace, totals, strict=True):
        if (channel[0][3] is not None or sum(row[2] for row in channel) != total
                or any(n <= 0 for _, _, n, _ in channel)):
            raise ValueError("inconsistent startup packets")
        ticks = matched[name]
        waits, missing, edges, jumps = [], 0, 0, []
        for (before, start, size, _), (after, actual, _, wait) in zip(channel, channel[1:]):
            a, b = ticks.get(before), ticks.get(after)
            paired = a is not None and b is not None and before < after
            if paired:
                edges += 1
                if wait is not None:
                    waits.append(wait)
            length = actual - (start + size)
            if length > 0:
                missing += length
                jumps.append([length, b - a if paired else None, wait])
        if not edges:
            raise ValueError("no paired startup packets")
        result[name] = dict(xruns=profile[name], edges=edges, unpaired=len(channel)-1-edges,
                            waits=len(waits), peak_ns=max(waits, default=None), missing=missing,
                            jumps=jumps)
    return result


def compare_mix(trace, coverage):
    """Compare positions, not just counts. Never publish absolute graph time."""
    first, end, ranges, both = coverage
    if (len(trace) != 2 or first != max(channel[0][1] for channel in trace)
            or not 0 < end-first <= 5*48000 or (end-first) % 480):
        raise ValueError("invalid mix extent")
    losses = []
    for channel, intervals in zip(trace, ranges, strict=True):
        raw = set()
        for before, after in zip(channel, channel[1:]):
            raw.update(range(max(first, before[1]+before[2]), min(end, after[1])))
        mixed = set()
        previous = first-1
        for a, b in intervals:
            if not previous < a < b <= end:
                raise ValueError("invalid mix gap")
            mixed.update(range(a, b))
            previous = b
        losses.append((raw, mixed))

    def counts(raw, mixed):
        return [len(raw & mixed), len(raw - mixed), len(mixed - raw)]

    (sa, sm), (ma, mm) = losses
    if len(sm & mm) != both:
        raise ValueError("incorrect simultaneous loss")
    # Rows are system, microphone, intersection. Columns are matched, raw only, mix only.
    return [end-first, counts(sa, sm), counts(ma, mm), counts(sa & ma, sm & mm)]


def check_published_tracks(root, policy, rate, edited):
    from fractions import Fraction

    count = 1 if policy == "hide" else 2
    audio = video = 0
    for index in range(1, count + 1):
        path = root / "take" / f"{index:05}.mp4"
        info = json.loads(sp.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", path], timeout=5))
        tracks = {stream["codec_type"]: stream for stream in info["streams"]}
        if len(info["streams"]) != 2 or tracks["video"]["codec_name"] != "h264" or tracks["audio"]["codec_name"] != "aac":
            raise ValueError("missing H.264 or AAC track")
        if int(tracks["video"]["nb_frames"]) != rate or tracks["audio"]["channels"] != 2:
            raise ValueError("unexpected frame count or channel layout")
        video += tracks["video"]["duration_ts"] * Fraction(tracks["video"]["time_base"]) * 48000
        audio += tracks["audio"]["duration_ts"] * Fraction(tracks["audio"]["time_base"]) * 48000
        expected = index * 48000
        if video != expected or audio != (expected if edited else (expected+1023)//1024*1024):
            raise ValueError(f"unexpected track ends at cut {index}: {video}, {audio}")
    return audio-video


def cut_profile(records, graph, first, last, output, *, quantum=None):
    """Keep mixed frames, packet discontinuities and xrun deltas separate."""
    row, = [line for line in output.splitlines() if line.startswith("BEFORE ")]
    start, end, system, mic, sg, mg, sm, mm, both = map(int, row.split()[1:])
    if start < 0 or start >= end or (end-start) % 480 or min(system, mic) < 2:
        raise ValueError("empty mix or capture")
    if (not 0 <= sg < system or not 0 <= mg < mic or not 0 <= both <= min(sm, mm)
            or sm + mm - both > end-start):
        raise ValueError("invalid gap counts")
    for item in records:
        if (item.get("type") == "follower" and item["name"] in NODES
                and item["id"] != graph[item["name"]][0]):
            raise ValueError("capture follower changed")
    # Only count graph cycles wholly inside the observed mix timeline.
    lower = (start * 10**9 + 47999) // 48000
    upper = (end * 10**9 - 1) // 48000
    if not first[1] <= lower < upper <= last[0]:
        raise ValueError("mix lies outside the thread observation")
    ticks = counters(records, lower, upper)
    if quantum is not None:
        periods = [item.get("duration") for item in records
                   if item.get("type") == "clock" and lower <= item["nsec"] <= upper]
        if len(periods) != ticks["cycles"] or any(q != quantum for q in periods):
            raise ValueError("inconsistent PipeWire quantum in measured mix")
    cpu, wait, slices = (b-a for a, b in zip(first[2], last[2], strict=True))
    if min(cpu, wait, slices) < 0 or not slices:
        raise ValueError("invalid audio thread sample")
    return (f"mix={end-start} packets={system}/{mic} jumps={sg}/{mg} missing={sm}/{mm}/{both} "
            f"cycles={ticks['cycles']} xruns={ticks['system']}/{ticks['microphone']} "
            f"wall_us={(last[0]-first[1])//1000} cpu_us={cpu//1000} wait_us={wait//1000} slices={slices}")


def trial(binary, policy, mode, *, rate=None, edited=False, profile_cuts=False, load=None):
    mixing = mode == "mix"
    profile = mode in ("mix", "profile", "interrupt-channel")
    hold = mode == "hold-consumer"
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        env = dict(os.environ, XDG_RUNTIME_DIR=str(root), PIPEWIRE_RUNTIME_DIR=str(root),
                   PIPEWIRE_REMOTE=REMOTE, LC_ALL="C")
        config = Path(__file__).with_name("pipewire-audio.conf").resolve()

        if profile or profile_cuts:
            marker = "{ name = libpipewire-module-metadata }"
            text = config.read_text()
            config = root / "profile.conf"
            config.write_text(text.replace(marker, marker + "\n    { name = libpipewire-module-profiler }"))

        def run(*args):
            return sp.check_output(args, cwd=root, env=env, timeout=3, stderr=sp.DEVNULL)

        def nodes():
            return {v["info"]["props"]["node.name"]: (v["id"], v["info"]["props"]["object.serial"])
                    for v in json.loads(run("pw-dump")) if v["type"] == "PipeWire:Interface:Node"}

        def link(source, target):
            for side in ("FL", "FR"):
                run("pw-link", source + "_" + side, target + "_" + side)

        def start():
            daemon = sp.Popen(["pipewire", "-c", config], cwd=root, env=env, stdout=sp.DEVNULL,
                              stderr=sp.DEVNULL)
            stack.callback(stop, daemon)
            wait_for(daemon, (root / REMOTE).is_socket)
            if load is not None and load.quantum is not None:
                run("pw-metadata", "-r", REMOTE, "-n", "settings", "0",
                    "clock.force-quantum", str(load.quantum))
            wait_for(daemon, lambda: "tone-mic" in nodes())
            link("tone-player:capture", "test-output:playback")
            return daemon

        daemon = start()
        def client_id():
            client, = [v["id"] for v in json.loads(run("pw-dump"))
                       if v["type"] == "PipeWire:Interface:Client"
                       and v["info"]["props"].get("pipewire.sec.pid") == cli.pid]
            return str(client)

        def hide_mic(graph, client):
            run("pw-cli", "--", "permissions", client, str(graph["tone-mic"][0]), "-----")

        def worker_task():
            worker, = [path.parent for path in Path(f"/proc/{cli.pid}/task").glob("*/comm")
                       if path.read_bytes().strip() == b"pipewire-audio"]
            return worker

        def connect():
            wait_for(cli, lambda: set(NODES).issubset(nodes()))
            graph = nodes()
            for name in NODES:
                run("pw-cli", "set-param", str(graph[name][0]), "PortConfig", PORTS)
            link("test-output:monitor", "ruststudio-system:input")
            return graph

        if mode in ("covered-read", "interrupted-mp4", "queued-mp4"):
            recording = mode != "covered-read"
            if recording:
                name = "linux_record::short_rotation::withdrawal::last_published_audio"
                env["TEST_PROFILE_CUTS"] = str(int(profile_cuts))
                env.update(TEST_EVENT=policy, TEST_RATE=str(rate), TEST_EDITS=str(int(edited)),
                           TEST_BACKLOG="1" if mode == "queued-mp4" else "0")
            else:
                name = "audio_probe::covered_read_reports_worker_exit"
            if profile_cuts:
                raw = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
                profiler = sp.Popen(["pw-profiler", "-J", "-r", REMOTE], env=env, cwd=root,
                                    stdout=raw, stderr=sp.DEVNULL)
                stack.callback(stop, profiler)
            cli = sp.Popen([binary, "--ignored", "--exact", name, "--nocapture"], env=env,
                           cwd=root, stdout=sp.PIPE, text=True)
            stack.callback(stop, cli)
            if profile_cuts:
                wait_for(cli, lambda: set(NODES).issubset(nodes()))
                task = worker_task()
                if load is not None:
                    load.begin(cli, task)
                handle = stack.enter_context((task / "schedstat").open("rb"))
                first = sample(handle)
            graph = connect()
            link("tone-mic:capture", "ruststudio-mic:input")
            marker = root / ("interrupt" if recording else "covered")
            deadline = time.monotonic() + 12
            while not marker.is_file():
                if cli.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"{mode} did not reach the interruption")
                time.sleep(.01)
            if profile_cuts:
                last = sample(handle)
            worker = worker_task()
            if load is not None:
                load.end(cli, worker)
            if policy == "hide":
                hide_mic(graph, client_id())
            else:
                run("pw-cli", "destroy", str(graph["tone-mic"][0]))
            wait_for(cli, lambda: not worker.exists() and not set(NODES).intersection(nodes()))
            (root / "worker-exited").touch(exist_ok=False)
            output, _ = cli.communicate(timeout=6)
            if cli.returncode or "test result: ok. 1 passed" not in output:
                raise ValueError(f"{mode} missed the microphone failure")
            if recording:
                row, = [line for line in output.splitlines() if line.startswith("WITHDRAW ")]
                tail = check_published_tracks(root, policy, rate, edited)
                if profile_cuts:
                    time.sleep(.35)
                    profiler.send_signal(signal.SIGINT)
                    if profiler.wait(timeout=3):
                        raise RuntimeError("profiler exit")
                    raw.seek(0)
                    metrics = cut_profile(json.load(raw), graph, first, last, output,
                                          quantum=load.quantum if load is not None else None)
                    if load is not None:
                        jumps = [line for line in output.splitlines() if line.startswith("JUMP ")]
                        media, = [line.removeprefix("MEDIA ") for line in output.splitlines()
                                  if line.startswith("MEDIA ")]
                        return row, metrics+" "+media, jumps
                    print(f"::notice::CUT {rate} {policy} {int(edited)} {metrics}", flush=True)
                print(f"::notice::{row} event={policy} tail={tail}", flush=True)
            else:
                print(f"::notice::covered read passed before and after {policy}", flush=True)
            return

        args = [binary, "--mix" if mixing else "--profile"] if profile else [binary]
        if hold:
            args.append("--hold-consumer")
        cli = sp.Popen(args, cwd=root, env=env, stdin=sp.PIPE, stdout=sp.PIPE, text=True)
        stack.callback(stop, cli)
        rows = []

        def queue_conflicts(graph, event, side):
            # Queue both events while the client cannot dispatch the first.
            # Keep the daemon and the external graph controller running.
            def stopped():
                tasks = list(Path(f"/proc/{cli.pid}/task").glob("*/status"))
                return tasks and all(path.read_text().split("State:", 1)[1].split()[0] == "T"
                                     for path in tasks)

            # A full pw-dump can wait for parameter replies from the stopped
            # client. Resolve its identity first and query only live links.
            client = client_id()
            target = "ruststudio-mic:input_" + side
            if target in run("pw-link", "-l").decode():
                raise ValueError("test port still connected")
            competitor = None

            def compete():
                nonlocal competitor
                competitor = sp.Popen(["pw-link", "tone-player:capture_" + side, target],
                                      cwd=root, env=env, stdout=sp.DEVNULL, stderr=sp.PIPE)
                stack.callback(stop, competitor)
                wait_for(daemon, lambda: target in run("pw-link", "-l").decode())

            cli.send_signal(signal.SIGSTOP)
            try:
                wait_for(cli, stopped)
                if event == "route-first":
                    compete()
                    hide_mic(graph, client)
                else:
                    hide_mic(graph, client)
                    other = "FR" if side == "FL" else "FL"
                    run("pw-link", "-d", "tone-mic:capture_" + other, "ruststudio-mic:input_" + other)
                    compete()
                if not stopped():
                    raise ValueError("client resumed during conflict")
            finally:
                cli.send_signal(signal.SIGCONT)
            _, error = competitor.communicate(timeout=3)
            if competitor.returncode and (competitor.returncode != 255 or
                                          error.strip() != b"failed to link ports: Invalid argument"):
                raise sp.CalledProcessError(competitor.returncode, competitor.args, stderr=error)

        def replace_mic(original):
            properties = ('{ factory.name = audiotestsrc node.name = tone-mic media.class = Audio/Source '
                          'node.group = pipewire.dummy node.driver = false object.linger = true '
                          'audio.channels = 2 audio.rate = 48000 audio.position = "FL,FR" '
                          'node.param.Props = { live = false frequency = 440.0 volume = 0.5 } '
                          'node.param.PortConfig = ' + PORTS.replace("direction: Input", "direction: Output") + ' }')
            run("pw-cli", "create-node", "adapter", properties)
            new = wait_for(daemon, lambda: nodes().get("tone-mic"))
            if new[1] == original[1]:
                raise ValueError("replacement did not get a fresh serial")

        def reply():
            if not select.select([cli.stdout], [], [], 7)[0]:
                raise RuntimeError("private retry did not finish")
            return cli.stdout.readline().strip()

        def attempt(command, expected="active", side=None, pause_ms=0, event=None):
            partial = None
            measure = profile and expected == "active"
            if measure:
                raw = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
                profiler = sp.Popen(["pw-profiler", "-J", "-r", REMOTE], env=env, cwd=root,
                                    stdout=raw, stderr=sp.DEVNULL)
                stack.callback(stop, profiler)
            before = nodes()
            cli.stdin.write(command + "\n")
            cli.stdin.flush()
            if expected not in ("removed", "server"):
                graph = connect()
                if expected == "route" and not event:
                    # The worker may shut down while pw-link awaits its reply.
                    result = sp.run(["pw-link", f"tone-player:capture_{side}", f"ruststudio-mic:input_{side}"],
                                    cwd=root, env=env, capture_output=True, timeout=3)
                    if result.returncode and (result.returncode != 255 or
                                              result.stderr.strip() != b"failed to link ports: Invalid argument"):
                        result.check_returncode()
                elif event:
                    link("tone-mic:capture", "ruststudio-mic:input")
                    if reply() != "stereo":
                        raise ValueError("missing stereo control")
                    run("pw-link", "-d", "tone-mic:capture_" + side, "ruststudio-mic:input_" + side)
                    label, count = reply().split()
                    partial = int(count)
                    if label != "partial" or partial < 4096 or nodes() != graph:
                        raise ValueError("missing partial delivery on the original graph")
                    if hold:
                        worker = worker_task()
                        # Leave at least two periods queued on the live worker.
                        time.sleep(.045)
                    if event in ("route-first", "hide-first"):
                        queue_conflicts(graph, event, side)
                    elif event == "hide":
                        hide_mic(graph, client_id())
                    elif event == "destroy":
                        run("pw-cli", "destroy", str(before.pop("tone-mic")[0]))
                    else:
                        raise ValueError("unknown interruption")
                    if hold:
                        wait_for(cli, lambda: not worker.exists() and not set(NODES).intersection(nodes()))
                        cli.stdin.write("refresh\n")
                        cli.stdin.flush()
                elif expected == "unverified":
                    hide_mic(graph, client_id())
                else:
                    link("tone-mic:capture", "ruststudio-mic:input")
            if pause_ms:
                time.sleep(.35)
                cli.send_signal(signal.SIGSTOP)
                try:
                    time.sleep(pause_ms / 1000)
                finally:
                    cli.send_signal(signal.SIGCONT)
            response = reply()
            queued = None
            if hold and event:
                label, a, b, response = response.split(" ", 3)
                queued = [int(a), int(b)]
                if label != "queued" or min(queued) <= 480:
                    raise ValueError("missing terminal queue evidence")
            state, bound, (system, mic), trace, coverage = json.loads(response)
            if (coverage is not None) != (mixing and measure):
                raise ValueError("unexpected mix on a rejected or unmeasured stream")
            if state != expected or bound is not True:
                raise ValueError(f"{event or command} {side}: expected {expected} with retained pin, got {state} {bound}")
            minimum = 48000 if measure else 4096
            if event:
                if system < 4096 or mic < 4096 + partial or trace is not None:
                    raise ValueError("unconfirmed stereo or one-sided delivery")
            elif (expected == "active" and min(system, mic) < minimum) or (expected != "active" and mic):
                raise ValueError(f"unexpected delivery during {expected}: {system}, {mic}")
            wait_for(cli, lambda: not set(NODES).intersection(nodes()))
            if before != nodes():
                raise ValueError("unrelated change of synthetic sources")
            if measure:
                # Allow the profiler to publish its last batch before closing.
                time.sleep(.35)
                profiler.send_signal(signal.SIGINT)
                if profiler.wait(timeout=3):
                    raise RuntimeError("profiler exit")
                raw.seek(0)
                detail = compare(json.load(raw), trace, (system, mic), graph)
                raw.close()
                if mixing:
                    baseline, deadlines = coverage
                    detail["mix"] = compare_mix(trace, baseline)
                    detail["deadlines"] = deadlines
                print("::notice::START " + json.dumps(dict(policy=policy, index=len(rows),
                      pause_ms=pause_ms, **detail), separators=(",", ":")), flush=True)
            rows.append(dict(command=command, state=expected, side=side, system=system, mic=mic))

            if event:
                rows[-1].update(event=event, partial=partial)
                if queued is not None:
                    rows[-1]["queued"] = queued

        if mode == "conflicts":
            attempt(policy)
            for side in ("FL", "FR"):
                for event, failure in (("route-first", "route"), ("hide-first", "unverified")):
                    attempt("cut-" + side, failure, side, event=event)
                    attempt("retry")
        elif hold or mode == "interrupt-channel":
            attempt(policy)
            for side in ("FL", "FR"):
                attempt("cut-" + side, "unverified", side, event="hide")
                attempt("retry")
                original = nodes()["tone-mic"]
                attempt("cut-" + side, "unverified", side, event="destroy")
                attempt("retry", "removed")
                replace_mic(original)
                attempt("retry", "removed")
                attempt(policy)
        else:
            attempt(policy)
            attempt("retry")
            for side in ("FL", "FR"):
                attempt("retry", "route", side)
                attempt("retry")
            if policy == "continuous":
                attempt("retry", "unverified")
                attempt("retry")

            if mixing:
                attempt("retry", pause_ms=55)
            if profile:
                attempt("retry", pause_ms=95)
            original = nodes()["tone-mic"]
            run("pw-cli", "destroy", str(original[0]))
            wait_for(daemon, lambda: "tone-mic" not in nodes())
            attempt("retry", "removed")
            replace_mic(original)
            attempt("retry", "removed")
            attempt(policy)
            stop(daemon)
            start()
            attempt("retry", "server")
            attempt(policy)
        cli.stdin.close()
        if cli.wait(timeout=5):
            raise RuntimeError("private test process failed")
        print("::notice::PIN " + json.dumps(dict(policy=policy, attempts=rows), separators=(",", ":")),
              flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mix", dest="mode", action="store_const", const="mix", help="profile coverage in a new mixer for each retry")
    mode.add_argument("--profile", dest="mode", action="store_const", const="profile", help="sample one second per recovery and add a stopped-process control")
    mode.add_argument("--interrupt-channel", dest="mode", action="store_const", const="interrupt-channel",
                      help="withdraw visibility or remove the mic during one-sided delivery")
    mode.add_argument("--conflicts", dest="mode", action="store_const", const="conflicts",
                      help="queue a foreign route and loss of visibility in both orders")
    mode.add_argument("--hold-consumer", dest="mode", action="store_const", const="hold-consumer",
                      help="refresh a loaded queue only after the capture worker has exited")
    mode.add_argument("--covered-read", dest="mode", action="store_const", const="covered-read",
                      help="use the studio_recorder test executable with a fully buffered read")
    mode.add_argument("--interrupted-mp4", dest="mode", action="store_const", const="interrupted-mp4",
                      help="verify a published H.264 and AAC prefix after fixed microphone loss")
    mode.add_argument("--queued-mp4", dest="mode", action="store_const", const="queued-mp4",
                      help="hold the encoder across a cut until fixed microphone failure")
    parser.add_argument("--profile-cuts", action="store_true",
                        help="measure audio scheduling and xruns before an MP4 interruption")
    args = parser.parse_args()
    if args.profile_cuts and args.mode not in ("interrupted-mp4", "queued-mp4"):
        parser.error("--profile-cuts requires --queued-mp4 or --interrupted-mp4")
    binary = args.binary.resolve(strict=True)
    if args.mode in ("interrupted-mp4", "queued-mp4"):
        for rate in (30, 60):
            for policy in ("hide", "destroy"):
                for edited in (False, True):
                    trial(binary, policy, args.mode, rate=rate, edited=edited, profile_cuts=args.profile_cuts)
        policies = ()
    elif args.mode == "covered-read":
        policies = ("hide", "destroy")
    elif args.mode in ("hold-consumer", "conflicts", "interrupt-channel"):
        policies = ("continuous",)
    else:
        policies = ("fresh", "continuous")
    for policy in policies:
        trial(binary, policy, args.mode)
