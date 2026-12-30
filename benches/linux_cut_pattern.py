"""Read a 720p30 private producer's moving stripe across independently decoded MP4s."""
import re
import socket
import subprocess
import tempfile


OMISSIONS = {None: [], "pair": [14, 29], "boundary": [29, 30, 31]}
MODES = {None: "marked-720p30", "pair": "omit-720p30", "boundary": "boundary-720p30"}


def marked_source(config, root, stack, server, start, nodes, wait_for, option):
    binary, omit = option
    lines = config.read_text().splitlines()
    keep = [line for line in lines if "videotestsrc" not in line]
    if len(lines) - len(keep) != 2 or any("studio-mock" in line for line in keep):
        raise ValueError("unexpected private test pattern")
    graph = root / "marked.conf"
    graph.write_text("\n".join(keep) + "\n")
    video = server(graph, root / "video", "pipewire-0")
    log = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
    with socket.socket(socket.AF_UNIX) as fd:
        fd.connect(str(root / "video/pipewire-0"))
        child = start([binary, MODES[omit]], video, log, stdin=fd)
    wait_for(child, lambda: nodes(video).get("studio-mock"))
    return video, child, log


def timing(text, submitted):
    def one(pattern):
        matches = re.findall("^" + pattern, text, re.M)
        if len(matches) != 1:
            raise ValueError("missing or duplicate " + pattern.split(":")[0])
        return matches[0]

    frames, drops = one(r"PipeWire 720p30: (\d+) output frames, \d+ repeated, (\d+) capture queue drops,")
    expired = one(r"Expired video frames discarded: (\d+)$")
    size, count = one(r"PipeWire source: (\d+x\d+) VideoFormat::(?:RGB|RGBA|RGBx|BGRA|BGRx), (\d+) conversions in ")
    wall, step = one(r"PipeWire receipt gap: peak (\d+\.\d{3}) ms at frame \d+ "
                     r"\(source PTS step (\d+\.\d{3}) ms,")
    slots, over, peak, slot = one(r"Playout wake: (\d+) slots, mean \d+\.\d{3} ms late, "
                                 r"(\d+) over 1/30 s, peak (\d+\.\d{3}) ms at slot (\d+) ")
    if not int(frames) == int(slots) == submitted or int(slot) >= submitted or int(over) > submitted:
        raise ValueError("playout timing disagrees with submitted slots")
    retries = re.findall(r"^Encoder queue recovered on (\d+) intervals,", text, re.M)
    if len(retries) > 1:
        raise ValueError("duplicate encoder queue report")
    return dict(source_size=size, conversions=int(count), dropped=int(drops), expired=int(expired),
                peak_receipt_us=int(wall.replace(".", "")), receipt_step_us=int(step.replace(".", "")),
                late_over_period=int(over), peak_wake_us=int(peak.replace(".", "")), wake_slot=int(slot),
                queue_retries=int(retries[0]) if retries else 0)


def stripes(raw, count, lead):
    # Area reduction maps each of eight bars and 90 possible stripe rows
    # to a pixel. A marker must be white across all eight bars.
    if count <= int(lead) or len(raw) != 720 * count or (lead and max(raw[:720]) > 32):
        raise ValueError("invalid stripe count or black lead")
    markers = []
    for i in range(int(lead), count):
        picture = raw[720 * i:720 * (i + 1)]
        hits = [y for y in range(90) if min(picture[y * 8:y * 8 + 8]) > 220]
        if len(hits) != 1:
            raise ValueError(f"expected one white stripe in picture {i}, found {hits}")
        markers.append(hits[0])
    return markers


def reconcile_markers(text, omit, ids, pictures, conversions):
    summary = re.findall(r"^slots=(\d+) frames=(\d+) busy=(\d+)$", text, re.M)
    tracks = re.findall(r"^markers=([TXB.]{1,90})$", text, re.M)
    if len(summary) != 1 or len(tracks) != 1:
        raise ValueError("expected one bounded producer report")
    slots, submitted, busy = map(int, summary[0])
    track = tracks[0]
    if (slots != len(track) or submitted != track.count("T") or busy != track.count("B")
            or [i for i, kind in enumerate(track) if kind == "X"] != OMISSIONS[omit]):
        raise ValueError("source counters or controlled omissions disagree")
    if (len(ids) != pictures["submitted"] or not ids or ids != sorted(ids)
            or any(not 0 <= n < slots or track[n] != "T" for n in ids)
            or not len(set(ids)) <= conversions <= submitted):
        raise ValueError("decoded stripe outside submitted source sequence")
    if omit and not ids[0] < OMISSIONS[omit][0] <= OMISSIONS[omit][-1] < ids[-1]:
        raise ValueError("recording did not bracket all omissions")
    repeats = [i for i in range(1, len(ids)) if ids[i] == ids[i - 1]]
    # With one black lead frame, source picture 29 opens the second file.
    if omit == "boundary" and (29 not in repeats or ids[29] != 28):
        raise ValueError("first picture in the second file did not repeat across rotation")
    if len(repeats) != pictures["repeats"]:
        raise ValueError("decoded repeats disagree with source picture count")
    if repeats:
        runs = []
        for i in repeats:
            if not runs or sum(runs[-1]) != i:
                runs.append([i, 1])
            else:
                runs[-1][1] += 1
        longest = pictures["longest"]
        if max(runs, key=lambda run: run[1]) != [longest["start"], longest["frames"]]:
            raise ValueError("first longest repeat disagrees with decoded stripes")
    selected = set(ids)
    return dict(source_slots=track, produced=submitted, decoded_ids=ids, repeat_slots=repeats,
                bypassed=[i for i in range(ids[0], ids[-1]) if track[i] == "T" and i not in selected])


def verify_pattern(row, folder, producer, report, omit):
    if producer.wait(timeout=5):
        raise ValueError("private pattern producer failed")
    report.seek(0)
    ids = []
    for index, count in enumerate(row["video_frames_by_file"], 1):
        path = folder / f"{index:05d}.mp4"
        raw = subprocess.check_output([
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path, "-map", "0:v:0",
            "-vf", "scale=8:90:flags=area,format=gray", "-fps_mode", "passthrough",
            "-f", "rawvideo", "-"], timeout=30)
        ids.extend(stripes(raw, count, index == 1))
    if row["capture"]["source_size"] != "1280x720":
        raise ValueError("unexpected source size for moving stripe")
    row["markers"] = reconcile_markers(report.read(), omit, ids, row["reported_source_pictures"],
                                       row["capture"]["conversions"])
