"""Verify corrected loss ranges and both marker channels before and after AAC."""
import argparse
import json
import math
from pathlib import Path
import subprocess as sp
import tempfile

RATE = 48_000
LIMIT = 12
LEAD_IN = 1600  # voaacenc plus FFmpeg's ADTS decode, fixed independently of the markers.
SOURCES = ("system", "microphone")


def verify_coverage(row):
    seconds, inject = row["seconds"], row["inject"]
    result, ranges = {}, []
    for i, name in enumerate(SOURCES):
        track = row[name]
        spans = {}
        events = track["events"]
        groups = [g for g in range(seconds // 10) if inject and g % 3 in (0, i+1)]
        if [e[0] for e in events] != groups:
            raise ValueError(f"unexpected {name} changes")
        for group, length, start, end in events:
            if (length != (53 if group % 2 else 73) or not 1 <= end-start <= 96
                    or not (10*group+2)*RATE < start < end < (10*group+2.5)*RATE):
                raise ValueError(f"invalid {name} recovery at {group}")
            spans[group] = (start, end)
        ranges.append(spans)
        holes = sum(end-start for start, end in spans.values())
        sent = sum(track[key] for key in ("measured", "interrupted", "pending"))
        hz = (48006, 47991)[i]
        expected = (hz-RATE)*1e6/RATE
        if (track["hz"] != hz or track["ppm"] is None or not math.isfinite(track["ppm"])
                or abs(track["ppm"]-expected) > 2 or track["holes"] != holes
                or track["windows"] <= 0 or track["measured"] < track["windows"] * RATE
                or min(track["interrupted"], track["pending"]) < 0
                or sent + sum(e[1] for e in events) != track["device_frames"]):
            raise ValueError(f"invalid {name} clock or missing frames")
        result[name] = dict(holes=holes, events=len(events), ppm=round(track["ppm"], 3),
                            windows=track["windows"], measured=track["measured"])
    a, b = ranges
    overlap = [max(0, min(a[g][1], b[g][1]) - max(a[g][0], b[g][0])) for g in a.keys() & b.keys()]
    if sum(overlap) != row["shared"] or bool(sum(overlap)) != inject:
        raise ValueError("unexpected shared coverage")
    result.update(shared=sum(overlap), shared_events=sum(n > 0 for n in overlap),
                  either=sum(result[k]["holes"] for k in SOURCES)-sum(overlap))
    return result


def markers(path, seconds, leading):
    import numpy as np
    total = path.stat().st_size
    expected = seconds * RATE + leading
    if leading:
        expected += (-expected) % 1024
    if total != 8 * expected:
        raise ValueError(f"unexpected PCM length {total//8}")
    onsets = []
    with path.open("rb") as handle:
        handle.seek(leading*8)
        for second in range(seconds):
            block = np.fromfile(handle, dtype="<f4", count=2*RATE).reshape(RATE, 2)
            if not np.isfinite(block).all():
                raise ValueError("non-finite samples")
            pair = []
            for index, expected in enumerate((24000, 28800)):
                active = np.flatnonzero(np.abs(block[:, index]) > .35)
                if (not 420 <= len(active) <= 540 or abs(active[0]-expected) > LIMIT
                        or abs(active[-1]-expected-479) > LIMIT or np.diff(active).max() > 5):
                    raise ValueError(f"bad marker at {second}s on {index}: {len(active)}, "
                                     f"{active[:1]}, {active[-1:]}")
                pair.append(int(active[0]-expected))
            onsets.append(pair)
    return np.array(onsets, dtype=np.int64)


def transcode(pcm, encoded, decoded):
    # voaacenc drops a partial final frame. Cover the fixed codec delay
    # first and then round the full stream up to a whole AAC packet.
    frames = pcm.stat().st_size // 8
    padding = LEAD_IN + (-(frames + LEAD_IN)) % 1024
    with pcm.open("ab") as out:
        out.write(bytes(padding*8))
    sp.run(["gst-launch-1.0", "-q", "filesrc", f"location={pcm}", "!", "rawaudioparse",
            "format=pcm", "pcm-format=f32le", "sample-rate=48000", "num-channels=2", "!",
            "audioconvert", "dithering=none", "!", "audio/x-raw,format=S16LE", "!", "voaacenc",
            "bitrate=192000", "!", "aacparse", "!", "audio/mpeg,mpegversion=4,stream-format=adts",
            "!", "filesink", f"location={encoded}"], check=True)
    sp.run(["ffmpeg", "-loglevel", "error", "-xerror", "-nostdin", "-f", "aac", "-i", str(encoded),
            "-f", "f32le", str(decoded)], check=True)


def trial(binary, seconds, mode):
    import numpy as np
    with tempfile.TemporaryDirectory() as tmp:
        pcm, encoded, decoded = (Path(tmp)/n for n in ("mix.f32", "audio.aac", "decoded.f32"))
        row = json.loads(sp.check_output([binary, str(seconds), mode, pcm]))
        if (row["seconds"] != seconds or row["inject"] != (mode == "marked")
                or pcm.stat().st_size != seconds*RATE*8):
            raise ValueError("incomplete replay")
        result = verify_coverage(row)
        raw = markers(pcm, seconds, 0)
        transcode(pcm, encoded, decoded)
        after = markers(decoded, seconds, LEAD_IN)
        skew = after[:, 1] - after[:, 0]
        delta = np.abs(after - raw)
        if delta.max() > LIMIT or np.abs(skew).max() > LIMIT:
            raise ValueError("excessive marker shift")
        for i, name in enumerate(SOURCES):
            recoveries = [abs(int(after[g*10+2, i])) for g, *_ in row[name]["events"]]
            result[name].update(raw_peak=int(np.abs(raw[:, i]).max()),
                                decoded_peak=int(np.abs(after[:, i]).max()),
                                recovered_peak=max(recoveries, default=None),
                                codec_shift=int(delta[:, i].max()), markers=seconds)
        result.update(seconds=seconds, mode=mode, skew=int(np.abs(skew).max()),
                      frames=decoded.stat().st_size//8, aac_bytes=encoded.stat().st_size)
        print("::notice::PERIOD " + json.dumps(result, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("seconds", type=int, choices=(60, 3600))
    parser.add_argument("mode", choices=("control", "marked"))
    args = parser.parse_args()
    trial(args.binary.resolve(strict=True), args.seconds, args.mode)
