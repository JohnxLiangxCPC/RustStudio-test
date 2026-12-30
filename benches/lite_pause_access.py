"""Check the pinned Lite microphone through a per-client visibility change."""
import re
import time

from audio_gaps import interrupted_coverage
from linux_cut_relink import interrupt
from lite_pause_report import LABELS
from lite_retry_visibility import REASON, hide_source
from pipewire_access import readable_graph
from pipewire_manual_recovery import active_client
from pipewire_retry_recording import capture_task
from worker_trace_pair import NODES, sample


def owner(graph, objects, env):
    client = active_client(objects, graph)
    serial, = [obj["info"]["props"]["object.serial"] for obj in objects
               if obj["type"] == "PipeWire:Interface:Client" and obj["id"] == client]
    readable_graph(env, str(client))
    task = capture_task(objects, graph)
    return (serial, task.parents[2]), task


def observe_link(row, graph, dump, link, source, mic_port, observations, *, first):
    delay = (row.get("first_delay_ms", 200) if first else row.get("retry_delay_ms", 300)) / 1000

    def change(handle=None):
        if source:
            key = "first_link" if first else "retry_link"
            row[key] = interrupt("relink-"+source, graph, dump, link, mic_port=mic_port)
            if row.get("repeat") in ("both", "first" if first else "retry"):
                # Leave at least five 10 ms bins for an independently decoded recovery.
                if handle is not None:
                    points.append(sample(handle))
                time.sleep(.15)
                if handle is not None:
                    points.append(sample(handle))
                row[key+"_again"] = interrupt("relink-"+source, graph, dump, link, mic_port=mic_port)
        else:
            time.sleep(.22)

    if observations is None:
        if source:
            time.sleep(delay)
            change()
        return

    task = capture_task(dump(), graph)
    with task.open("rb", buffering=0) as handle:
        points = [sample(handle)]
        time.sleep(delay)
        points.append(sample(handle))
        change(handle)
        points.append(sample(handle))
        time.sleep(.20)
        points.append(sample(handle))
    if task != capture_task(dump(), graph):
        raise ValueError("capture thread changed within one take")
    observations.append((graph, points))


def revoke(row, parent, wait, graph, dump, link, source, env, root, run, proc, portal, lite, observations):
    from lite_pause_retry import first_partial

    row["stage"] = "record-before-access-loss"
    folder = first_partial(parent, wait)
    observe_link(row, graph, dump, link, source, "tone-mic:capture", observations, first=True)
    wait(lambda: (folder/"00001.mp4").is_file() and (folder/"00002.partial.mp4").is_file())
    row["stage"] = "revoke"
    client, task = owner(graph, dump(), env)
    row["hold_ns"] = hide_source(env, root, run, graph, task, proc, portal, lite)
    row["stage"] = "wait-for-access-retry"
    return folder, client


def verify_session(original, replacement, before, after, new_mic=None):
    expected = before["tone-mic"] if new_mic is None else new_mic
    if (new_mic is not None and new_mic[1] == before["tone-mic"][1]) or after["tone-mic"] != expected:
        raise ValueError("unexpected microphone identity after retry")
    if (original[0] == replacement[0] or original[1] != replacement[1]
            or any(before[k] != after[k] for k in ("test-output", "pw-play"))
            or any(before[k][1] == after[k][1] for k in NODES)):
        raise ValueError("expected the same Lite process and playback with a new readable client and streams")


def verify_reopened(original, before, after, objects, env, new_mic=None):
    replacement, _ = owner(after, objects, env)
    verify_session(original, replacement, before, after, new_mic)


def read_clock(text, which, name):
    prefix = f"Lite {which} clock Clock estimate  ·  {LABELS[name]}  ·  "
    rows = [line[len(prefix):] for line in text.splitlines() if line.startswith(prefix)]
    pattern = (r"(unavailable|[+-]\d+\.\d{2} ppm)  ·  (\d+) of (\d+) accepted input frames measured "
               r"\((\d+) interrupted, (\d+) pending\)")
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError(f"missing or duplicate {which} {name} clock")
    measured, accepted, lost, pending = map(int, match.groups()[1:])
    if (accepted != measured+lost+pending or not 0 < accepted < 2**64
            or (match[1] == "unavailable") != (measured == 0)):
        raise ValueError(f"inconsistent {which} {name} clock coverage")
    return dict(rate=match[1], measured=measured, accepted=accepted, interrupted=lost, pending=pending)


FIXED = "Lite retried with the fixed microphone after source access loss."
SWITCH = "Lite requested the default input after source access loss by explicit choice."


def check_choice(text, switch):
    first, retry = text.split("Lite finished first attempt.")
    choice, other = (SWITCH, FIXED) if switch else (FIXED, SWITCH)
    if (first.splitlines().count("Lite first failure: "+REASON) != 1
            or retry.splitlines().count(choice) != 1 or choice in first or other in text
            or "Lite second failure:" in retry or "requested the default input by explicit choice" in text):
        raise ValueError("missing microphone access failure or wrong retry choice")
    return first, retry


def pause_width(text, name, row, *, archived):
    action = "archived" if archived else "copied"
    prefix = f"Lite {action} Pause-marked gaps  ·  {LABELS[name]}  ·  "
    values = [s[len(prefix):] for s in text.splitlines() if s.startswith(prefix)]
    if len(values) != int(row["marked"] > 0):
        raise ValueError(f"unexpected {action} pause widths for {name}")
    width = 0
    if values:
        matched = re.fullmatch(r"(\d+) raw frames before mixing \(full gap widths, may overlap EMPTY\)", values[0])
        if not matched:
            raise ValueError("invalid raw pause width")
        width = int(matched[1])
        if (not 96*row["marked"] < width <= row["marked"]*row["widest"]
                or (row["gaps"] == row["marked"] and width < row["widest"])):
            raise ValueError("pause widths disagree with raw gaps")
    if not archived:
        lines = [s for s in text.splitlines() if s.startswith(name+" pause gap frames:")]
        if lines != ([f"{name} pause gap frames: {width} raw frames before mixing"] if width else []):
            raise ValueError("saved pause widths disagree with capture")
    return width


def pause_empty(text, name, row, *, archived):
    action = "archived" if archived else "copied"
    prefix = f"Lite {action} Pause and EMPTY  ·  {LABELS[name]}  ·  "
    values = [s[len(prefix):] for s in text.splitlines() if s.startswith(prefix)]
    if not values:
        return None
    value, = values
    prefix = re.match(r"(\d+) of (\d+) pause-marked gaps also flagged EMPTY  ·  ", value)
    if not prefix or not 1 <= int(prefix[1]) <= int(prefix[2]) == row["marked"]:
        raise ValueError("unexpected shared pause and EMPTY markers")
    detail = value[prefix.end():]
    if detail == "EMPTY extent unknown":
        return dict(positioned=None, overlap=None)
    match = re.fullmatch(r"EMPTY overlaps (\d+) of (\d+) raw gap frames with known positions", detail)
    if (not match or not 0 < int(match[2]) <= row["pause_frames"] or int(match[1]) > int(match[2])
            or (row["marked"] == 1 and int(match[2]) != row["pause_frames"])):
        raise ValueError("invalid measured EMPTY overlap")
    return dict(positioned=int(match[2]), overlap=int(match[1]))


def routing_hint(text, name, row, action):
    """Check advice on the matching input and take without assuming a cause."""
    label = LABELS[name]
    prefix = f"Lite {action} PipeWire stream pause  ·  {label}  ·  "
    hints = [s[len(prefix):] for s in text.splitlines() if s.startswith(prefix)]
    route = "playback routing" if name == "system" else "microphone connection and routing"
    needed = bool(row["marked"] and row["missing"])
    if hints != ([f"Check the {route}."] if needed else []):
        raise ValueError(f"wrong {action} routing hint for {name}")
    prefix = f"Lite {action} Short PipeWire packets  ·  {label}  ·  "
    sizes = [s[len(prefix):] for s in text.splitlines() if s.startswith(prefix)]
    if not sizes:
        return dict(route=needed, packets=None)
    size, = sizes
    suffix = " All buffer gaps for this input were outside saved video."
    excluded = size.endswith(suffix)
    if excluded:
        size = size.removesuffix(suffix)
    match = re.fullmatch(r"Longest (\d+) frames, requested (\d+)\."
                         r"( Compare input gaps with other low-latency playback paused\.)?", size)
    if (not match or not 0 < int(match[1]) < int(match[2]) or not row["missing"] or not row["gaps"]
            or bool(match[3]) != (not excluded and row["marked"] < row["gaps"])):
        raise ValueError("inconsistent short packet comparison")
    result = dict(route=needed, packets=[int(match[1]), int(match[2])], compare=bool(match[3]))
    if excluded:
        result["outside"] = True
    return result


def compare_reports(text, before, after, switch):
    first, retry = check_choice(text, switch)
    mix = interrupted_coverage(first)
    for name in LABELS:
        old = before[name]
        old["pause_frames"] = pause_width(retry, name, old, archived=True)
        after[name]["pause_frames"] = pause_width(retry, name, after[name], archived=False)
        old["pause_empty"] = pause_empty(retry, name, old, archived=True)
        after[name]["pause_empty"] = pause_empty(retry, name, after[name], archived=False)
        old["clock"] = read_clock(retry, "prior", name)
        fresh = after[name]["clock"] = read_clock(retry, "saved", name)
        raw = re.findall(rf"^{name} clock coverage: (\d+) accepted frames, (\d+) measured, "
                         r"(\d+) interrupted, (\d+) pending$", retry, re.M)
        if len(raw) != 1 or list(map(int, raw[0])) != [fresh[k] for k in (
                "accepted", "measured", "interrupted", "pending")]:
            raise ValueError(f"retry clock disagrees with saved {name} coverage")
        label = name.title()
        old["missing"] = mix["missing"].get(label, 0) if mix else 0
        old["hint"] = routing_hint(retry, name, old, "archived")
        after[name]["hint"] = routing_hint(retry, name, after[name], "copied")
        if old["marked"]:
            # The first copy gives the longest position rounded down and duration rounded up.
            peak, = re.findall(rf"^{label} missing \d+ frames? \(\d+ ms\), longest (\d+) ms at "
                               r"(\d+):(\d{2}):(\d{2})\.(\d{3})$", first, re.M)
            width, h, m, s, ms = map(int, peak)
            old.update(width=width*48, start=(((h*60+m)*60+s)*1000+ms)*48)
