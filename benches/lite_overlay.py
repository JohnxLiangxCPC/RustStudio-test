"""Read two interior blocks of the Mint layer in decoded 720p and 1080p MP4s."""
import os
import subprocess


def image_trial(lite, portal, period):
    """Use a private, generated still with a unique interior red patch."""
    from pathlib import Path
    import struct
    import tempfile
    import zlib
    from unittest.mock import patch
    from pipewire_retry_recording import trial

    def chunk(tag, data):
        return struct.pack(">I", len(data))+tag+data+struct.pack(">I", zlib.crc32(tag+data))

    mint = bytes((88, 217, 186, 255))
    red = bytes((255, 0, 0, 255))
    normal = bytes(1)+mint*160
    marked = bytes(1)+mint*8+red*16+mint*136
    pixels = normal*60+marked*16+normal*14
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)/"圖章.png"
        path.write_bytes(bytes((137, 80, 78, 71, 13, 10, 26, 10))
                         +chunk(b"IHDR", struct.pack(">IIBBBBB", 160, 90, 8, 6, 0, 0, 0))
                         +chunk(b"IDAT", zlib.compress(pixels))+chunk(b"IEND", b""))
        row = dict(lite_steady=period, trace=True, tones=True, restart=False, draft=True)
        with patch.dict(os.environ, RUSTSTUDIO_PRIVATE_DRAFT_IMAGE=str(path)):
            trial(lite, portal, 30, row, profile=True)
        if row["overlay"][9] != [30, 30, 30]:
            raise ValueError("missing PNG marker")
        return row


def fade_trial(lite, portal, period, fps, *, height=720, replay=False, edited=False, players=False):
    """Exercise the same live scene edits with both output sizes and cadences."""
    from pipewire_retry_recording import trial

    if (any(type(flag) is not bool for flag in (replay, edited, players))
            or ((edited or players) and not replay)
            or fps not in (30, 60) or period not in (128, 512) or height not in (720, 1080)):
        raise ValueError("expected a private draft profile")
    row = dict(lite_steady=period, trace=True, restart=False, draft=True, draft_height=height,
               draft_replay=replay, aac_edits=edited, compare_players=players)
    trial(lite, portal, fps, row, profile=True)
    return row


def patch(x, y, height):
    """Project an interior draft coordinate from the 320 by 180 canvas."""
    if height not in (720, 1080):
        raise ValueError("unexpected overlay size")
    scale = height//180
    return f"crop=8:8:{x*scale}:{y*scale},format=yuv420p"


def check(folder, text="", *, fps=30, height=720):
    # Compare raw limited-range Y, U and V to avoid display conversion and
    # leave two seconds around each UI action for scheduling and rotation.
    r, g, b = 88, 217, 186
    target = (16+round(.1826*r+.6142*g+.0620*b),
              128+round(-.1006*r-.3386*g+.4392*b),
              128+round(.4392*r-.3989*g-.0403*b))
    observed = {}
    for number, active in [(4, False), (9, True), (13, True), (18, False)]:
        path = folder/f"{number:05d}.mp4"
        counts = []
        probes = [(100, 16, target), (128, 72, target)]
        if os.environ.get("RUSTSTUDIO_PRIVATE_DRAFT_IMAGE"):
            # BT.709 limited-range red at draft (16, 64), outside the Coral layer.
            probes.append((16, 64, (63, 102, 240)))
        for x, y, expected in probes:
            raw = subprocess.check_output([
                "ffmpeg", "-v", "error", "-nostdin", "-xerror", "-i", path, "-map", "0:v:0",
                "-vf", patch(x, y, height), "-fps_mode", "passthrough",
                "-f", "rawvideo", "-"], timeout=20)
            if len(raw) != fps*96:
                raise ValueError("expected one second of decoded overlay blocks")
            hits = 0
            for start in range(0, len(raw), 96):
                block = raw[start:start+96]
                values = sum(block[:64])/64, sum(block[64:80])/16, sum(block[80:])/16
                hits += all(abs(v-t) <= 8 for v, t in zip(values, expected, strict=True))
            counts.append(hits)
        if counts != [fps if active else 0]*len(probes):
            raise ValueError(f"unexpected overlay in segment {number}: {counts}")
        observed[number] = counts
    if os.environ.get("RUSTSTUDIO_PRIVATE_CAPTION"):
        observed["caption"] = caption_match(folder, text, fps=fps)
    observed["fade"] = decoded_fade(folder, fps=fps, height=height)
    return observed


def caption_match(folder, text, *, fps=30):
    """Check the glyph shape rather than accepting any white rectangle."""
    import json
    import re

    if text.splitlines().count("Lite edited caption and kept the placement") != 1:
        raise ValueError("missing live text edit")
    reference, = re.findall(r"^Lite synthetic caption luma (.*)$", text, re.M)
    expected = json.loads(reference)
    if (len(expected) != 384 or not all(type(v) is int and 16 <= v <= 235 for v in expected)
            or max(expected) <= 215 or min(expected) >= 140):
        raise ValueError("expected both ink and shadow over the test layer")
    result = {}
    for number in (9, 13):
        raw = subprocess.check_output([
            "ffmpeg", "-v", "error", "-nostdin", "-xerror", "-i", folder/f"{number:05d}.mp4",
            "-map", "0:v:0", "-vf", "crop=128:48:512:312,extractplanes=y",
            "-fps_mode", "passthrough", "-f", "rawvideo", "-"], timeout=20)
        if len(raw) != fps*128*48:
            raise ValueError("unexpected caption patch count")
        errors = []
        for start in range(0, len(raw), 128*48):
            error = 0.0
            for i, target in enumerate(expected):
                at = start + (i//32)*4*128 + (i%32)*4
                actual = sum(sum(raw[at+j:at+j+4]) for j in range(0, 512, 128))/16
                error += abs(actual-target)
            errors.append(error/len(expected))
        if max(errors) > 6:
            raise ValueError(f"caption does not match draft in {number}: {max(errors):.3f}")
        result[number] = round(max(errors), 3)
    return result


def decoded_fade(folder, *, fps=30, height=720):
    # At draft (32, 16) the opaque Coral placement replaces opaque Mint.
    values = []
    for part in (10, 11, 12):
        raw = subprocess.check_output([
            "ffmpeg", "-v", "error", "-nostdin", "-xerror", "-i", folder/f"{part:05d}.mp4",
            "-map", "0:v:0", "-vf", patch(32, 16, height), "-fps_mode", "passthrough",
            "-f", "rawvideo", "-"], timeout=20)
        if len(raw) != fps*96:
            raise ValueError("expected a full second of transition samples")
        for start in range(0, len(raw), 96):
            block = raw[start:start+96]
            values.append(round(sum(block[80:])/16))
    return verify_fade(values, fps=fps)


def verify_fade(values, *, fps=30):
    """Check a 300 ms V-plane trajectory, allowing an unknown UI dispatch offset."""
    def v(r, g, b):
        return 128+round(.4392*r-.3989*g-.0403*b)
    a, b = v(88, 217, 186), v(249, 121, 109)
    if fps not in (30, 60) or len(values) != 3*fps:
        raise ValueError("incomplete transition")
    steps, margin = fps*3//10, fps//6

    def error(start):
        return max(abs(value-round(a+(b-a)*min(steps, max(0, i-start))/steps))
                   for i, value in enumerate(values))

    deviation, start = min((error(k), k) for k in range(margin, len(values)-steps-margin))
    if deviation > (8 if fps == 30 else 5):
        raise ValueError(f"unexpected transition curve at {start} with error {deviation}")
    return dict(first=start, maximum_error=deviation, v=values[start:start+steps+1])


def costs(text, frames):
    """Validate the whole successful take. Include no preview-only slots."""
    import re
    rows = re.findall(r"^program cost (\w+) slots=(\d+) total_ns=(\d+) peak_ns=(\d+) ge_ms=(\d+)/(\d+)/(\d+)$",
                      text, re.M)
    if [row[0] for row in rows] != ["direct", "overlay"]:
        raise ValueError("missing or repeated program cost group")
    groups = {}
    for kind, *values in rows:
        count, total, peak, one, two, four = map(int, values)
        if (not 0 < count < frames or not 0 < peak <= total <= peak*count
                or not count >= one >= two >= four or total < (one+two+2*four)*1_000_000
                or any(bool(hits) != (peak >= limit*1_000_000)
                       for limit, hits in zip((1, 2, 4), (one, two, four)))):
            raise ValueError("inconsistent program cost measurements")
        groups[kind] = dict(slots=count, total_ns=total, peak_ns=peak, ge_ms=[one, two, four])
    if sum(item["slots"] for item in groups.values()) != frames:
        raise ValueError("program sample count does not match saved frames")
    return groups
