"""Read two interior blocks of the Mint layer in decoded 720p30 MP4s."""
import subprocess


def check(folder):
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
        for x, y in [(400, 64), (512, 288)]:
            raw = subprocess.check_output([
                "ffmpeg", "-v", "error", "-nostdin", "-xerror", "-i", path, "-map", "0:v:0",
                "-vf", f"crop=8:8:{x}:{y},format=yuv420p", "-fps_mode", "passthrough",
                "-f", "rawvideo", "-"], timeout=20)
            if len(raw) != 30*96:
                raise ValueError("expected 30 decoded overlay blocks")
            hits = 0
            for start in range(0, len(raw), 96):
                block = raw[start:start+96]
                values = sum(block[:64])/64, sum(block[64:80])/16, sum(block[80:])/16
                hits += all(abs(v-t) <= 8 for v, t in zip(values, target, strict=True))
            counts.append(hits)
        if counts != ([30, 30] if active else [0, 0]):
            raise ValueError(f"unexpected overlay in segment {number}: {counts}")
        observed[number] = counts
    observed["fade"] = decoded_fade(folder)
    return observed


def decoded_fade(folder):
    # At (128, 64) the opaque Coral placement replaces opaque Mint.
    values = []
    for part in (10, 11, 12):
        raw = subprocess.check_output([
            "ffmpeg", "-v", "error", "-nostdin", "-xerror", "-i", folder/f"{part:05d}.mp4",
            "-map", "0:v:0", "-vf", "crop=8:8:128:64,format=yuv420p", "-fps_mode", "passthrough",
            "-f", "rawvideo", "-"], timeout=20)
        if len(raw) != 30*96:
            raise ValueError("expected a full second of transition samples")
        for start in range(0, len(raw), 96):
            block = raw[start:start+96]
            values.append(round(sum(block[80:])/16))
    return verify_fade(values)


def verify_fade(values):
    """Check the full 30 fps V-plane trajectory, allowing an unknown UI dispatch offset."""
    def v(r, g, b):
        return 128+round(.4392*r-.3989*g-.0403*b)
    a, b = v(88, 217, 186), v(249, 121, 109)
    if len(values) != 90:
        raise ValueError("incomplete transition")
    def error(start):
        return max(abs(value-round(a+(b-a)*min(9, max(0, i-start))/9))
                   for i, value in enumerate(values))
    deviation, start = min((error(k), k) for k in range(5, 76))
    if deviation > 8:
        raise ValueError(f"unexpected transition curve at {start} with error {deviation}")
    return dict(first=start, maximum_error=deviation, v=values[start:start+10])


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
