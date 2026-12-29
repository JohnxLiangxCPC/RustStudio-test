"""Compare 10 ms per-channel tone amplitudes on the private PipeWire fixture."""
import json
import math
import re
import statistics
import struct
import wave
import subprocess as sp

ROUTES = ("system-FL", "system-FR", "microphone-FL", "microphone-FR")
BLOCK = 480


def fixture(path, hz):
    # Repeat one integral period group to avoid per-trial generation jitter.
    block = b"".join(struct.pack("<hh", *([round(14000 * math.sin(math.tau * hz * i / 48000))] * 2))
                     for i in range(BLOCK))
    with wave.open(str(path), "wb") as out:
        out.setparams((2, 2, 48000, 0, "NONE", ""))
        out.writeframes(block * 1500)


def reference(text, frames):
    rows = re.findall(r"^channel-mix (\d+) (\d+) (\d+) (\d+) (\d+)$", text, re.M)
    if len(rows) * BLOCK != frames or any(int(row[0]) != i for i, row in enumerate(rows)):
        raise ValueError("incomplete reference timeline")
    return [tuple(map(int, row[1:])) for row in rows]


def amplitudes(pcm, frames):
    if len(pcm) % 8 or not frames <= len(pcm) // 8 < frames + 1024:
        raise ValueError("invalid MP4 length")
    samples = list(struct.iter_unpack("<ff", pcm[:8 * frames]))
    if not all(math.isfinite(x) for pair in samples for x in pair):
        raise ValueError("nonfinite MP4 audio")
    windows = []
    for cycles in (6, 16):
        windows.append([(1 - math.cos(t)) * complex(math.cos(t * cycles), math.sin(t * cycles))
                        for t in (math.tau * i / BLOCK for i in range(BLOCK))])
    def project(block, weights, side):
        value = sum(pair[side] * w for pair, w in zip(block, weights, strict=True))
        return round(abs(value) * 2e6 / BLOCK)

    result = []
    for start in range(0, frames, BLOCK):
        block = samples[start:start+BLOCK]
        result.append(tuple(project(block, window, c) for window in windows for c in (0, 1)))
    return result


def compare(raw, decoded, row):
    if len(raw) != len(decoded) or len(raw) < 250:
        raise ValueError("short or misaligned signals")
    cut = row["channel"]
    sustained = row.get("sustained", False)
    if sustained and not cut:
        raise ValueError("missing sustained cut target")
    if cut is not None and cut not in ROUTES:
        raise ValueError("unknown channel")
    row["base"] = base = [statistics.median_low(track[5:35]) for track in zip(*raw, strict=True)]
    if len(base) != 4 or min(base) < 10000:
        raise ValueError("missing reference signal")
    for key, blocks in (("before", raw), ("decoded", decoded)):
        row[key] = result = {}
        for name, scale, track in zip(ROUTES, base, zip(*blocks, strict=True), strict=True):
            # Ignore only the first and last transform edges, never an interior gap.
            weak = [i for i in range(2, len(track)-2) if track[i] < scale * .5]
            if name != cut:
                if weak:
                    result["unexpected"] = [name, weak[0], len(weak)]
                    raise ValueError("unexpected weak tone on an intact route")
                continue
            if not weak:
                raise ValueError("missing channel interruption")
            start, end = weak[0], weak[-1] + 1
            result.update(start=start, end=end, tail=len(track)-2-end)
            if weak != list(range(start, end)) or start < 35:
                raise ValueError("unexpected interruption boundaries")
            if sustained:
                if len(weak) < 150 or result["tail"]:
                    raise ValueError("sustained interruption did not reach observation end")
            elif not 8 <= len(weak) <= 18 or result["tail"] < 100:
                raise ValueError("unexpected recovery")
            result["center_permille"] = round(1000 * max(track[start+2:end-2]) / scale)
            if result["center_permille"] > 100:
                raise ValueError("tone still audible inside cut")
    if cut and any(abs(row["before"][k] - row["decoded"][k]) > 1 for k in ("start", "end")):
        raise ValueError("AAC boundary shifted by more than 10 ms")


def loss_blocks(text, mix, raw, decoded, *, offsets=None):
    """Cross-check mixer coverage and tone activity without rounding the gap edges."""
    start, = re.findall(r"^mix-start (\d+)$", text, re.M)
    start = int(start)
    if len(raw) < 250 or len(raw) != len(decoded) or len(raw) * BLOCK != mix["frames"]:
        raise ValueError("incomplete mixed timeline")
    result = {}
    for route, name in enumerate(("system", "microphone")):
        missing = [0] * len(raw)
        last = -1
        for a, b in re.findall(rf"^mix-gap {name} (\d+) (\d+)$", text, re.M):
            first, end = int(a) - start, int(b) - start
            if not last < first < end <= mix["frames"]:
                raise ValueError("invalid loss interval")
            for i in range(first // BLOCK, (end - 1) // BLOCK + 1):
                missing[i] += min(end, (i + 1) * BLOCK) - max(first, i * BLOCK)
            last = end
        if sum(missing) != mix[name]:
            raise ValueError("loss counts disagree")
        item = result[name] = dict(full=0, partial=0, weak_mix=0, weak_mp4=0,
                                   intact_weak_mix=0, intact_weak_mp4=0, changed=0)
        scales = [statistics.median_low([block[c] for block in raw[5:35]])
                  for c in (2 * route, 2 * route + 1)]
        if min(scales) < 10000:
            raise ValueError("missing tone before interruption")
        weak = set()
        for i in range(2, len(raw) - 2):
            item["full"] += int(missing[i] == BLOCK)
            item["partial"] += int(0 < missing[i] < BLOCK)
            weak_sides = 0
            for side, scale in enumerate(scales):
                c = 2 * route + side
                before = raw[i][c] < scale * .5
                after = decoded[i][c] < scale * .5
                if missing[i] == BLOCK and not (before and after):
                    raise ValueError("unexpected tone in fully missing block")
                item["weak_mix"] += before
                item["weak_mp4"] += after
                item["intact_weak_mix"] += not missing[i] and before
                item["intact_weak_mp4"] += not missing[i] and after
                item["changed"] += before != after
                weak_sides += after
            if weak_sides == 2:
                weak.add(i)
        if offsets is not None:
            # Only count a frame once even when both speakers were weak.
            rises, waited = offsets[name]
            item["rise_frames"] = len(rises)
            item["wait_frames"] = len(waited)
            item["weak_missing"] = sum(missing[i] for i in weak)
            item["weak_rise"] = sum(pos // BLOCK in weak for pos in rises)
            item["weak_wait"] = sum(pos // BLOCK in weak for pos in waited)
    return result


def verify_mp4(root, text, row, *, offsets=None):
    frames = row["mix"]["frames"]
    raw = reference(text, frames)

    def run(*args):
        return sp.check_output(args, cwd=root, timeout=12, stderr=sp.DEVNULL)

    # Reuse the generated AAC packets without another lossy conversion.
    run("ffmpeg", "-nostdin", "-v", "error", "-n", "-i", "generated-mix.m4a",
        "-f", "lavfi", "-i", "color=size=160x90:rate=30:duration=4", "-map", "1:v", "-map", "0:a",
        "-c:v", "libx264", "-preset", "ultrafast", "-bf", "0", "-c:a", "copy", "-shortest",
        "-movie_timescale", "48000", "check.mp4")
    streams = json.loads(run("ffprobe", "-v", "error", "-show_streams", "-of", "json", "check.mp4"))["streams"]
    video, audio = streams
    if (video["codec_name"] != "h264" or audio["codec_name"] != "aac" or audio["channels"] != 2
            or audio["sample_rate"] != "48000" or audio["time_base"] != "1/48000"
            or audio["start_pts"] != 0 or audio["duration_ts"] != frames):
        raise ValueError("unexpected MP4 tracks")
    data = run("ffmpeg", "-nostdin", "-v", "error", "-i", "check.mp4", "-map", "0:a:0", "-f", "f32le", "-")
    decoded = amplitudes(data, frames)
    if row.get("channel_loss"):
        row["tones"] = loss_blocks(text, row["mix"], raw, decoded, offsets=offsets)
    else:
        compare(raw, decoded, row)
