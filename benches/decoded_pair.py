"""Full-resolution checks for the native black and white flash diagnostic."""

from pathlib import Path
import re
import subprocess
import sys
import tempfile


def check_levels(lines, lead_in, *, fps=30, marker_shift=0, full_hd_lead=None):
    frames = []
    for line in lines:
        if line.startswith("frame:"):
            if int(line.split()[0].split(":")[1]) != len(frames):
                raise ValueError("discontinuous signal statistics")
            frames.append({})
        elif match := re.fullmatch(r"lavfi\.signalstats\.([YUV])(MIN|MAX)=(\d+)", line.strip()):
            frames[-1][match[1] + match[2]] = int(match[3])
    if len(frames) != 2 * fps + lead_in:
        raise ValueError("incomplete per-frame signal statistics")

    peak = [0, 0, 0]
    for index, stats in enumerate(frames):
        luma = 235 if index - lead_in - marker_shift in (0, fps) else 16
        for c, (channel, target) in enumerate(zip("YUV", (luma, 128, 128))):
            for suffix in ("MIN", "MAX"):
                level = stats.get(channel + suffix)
                # OpenH264 can undershoot black by one extra code value at
                # the very bottom of the 1080-line lead-in. Check the actual
                # plane before accepting this case, independently per file.
                if (index < lead_in and channel == "Y" and suffix == "MIN"
                        and level == 11 and full_hd_lead is not None):
                    plane = full_hd_lead(index)
                    if (len(plane) != 1920 * 1080 or min(plane) != 11
                            or min(plane[:-1920]) < 12 or max(plane) > 20):
                        raise ValueError("unexpected Full HD lead-in luma outside the last row")
                    print(f"Full HD black lead-in frame {index} has {plane.count(11)} pixels at Y=11 "
                          "on the last row.", file=sys.stderr)
                elif level is None or abs(level - target) > 4:
                    raise ValueError(f"unexpected {channel} level at frame {index}")
                peak[c] = max(peak[c], abs(level - target))
    return tuple(peak)


def decode(path, lead_in, *, fps=30, marker_shift=0, check_edge=False):
    def lead_luma(index):
        return subprocess.check_output([
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path.resolve(),
            "-map", "0:v:0", "-frames:v", "1",
            "-vf", rf"select=eq(n\,{index}),extractplanes=y",
            "-pix_fmt", "gray", "-f", "rawvideo", "-"
        ], timeout=30)

    # Use a fixed relative filter filename. No user path is parsed as a filter.
    with tempfile.TemporaryDirectory() as tmp:
        result = subprocess.check_output([
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path.resolve(),
            "-map", "0:v:0", "-map", "0:a:0", "-fps_mode", "passthrough",
            "-vf", "signalstats,metadata=print:file=levels.txt",
            "-c:v", "rawvideo", "-threads:v", "1", "-pix_fmt", "yuv420p",
            "-c:a", "pcm_f32le", "-f", "streamhash", "-hash", "sha256", "-"
        ], cwd=tmp, text=True, timeout=60)
        with (Path(tmp) / "levels.txt").open(encoding="utf-8") as lines:
            peak = check_levels(lines, lead_in, fps=fps, marker_shift=marker_shift,
                                full_hd_lead=lead_luma if check_edge else None)

    hashes = result.splitlines()
    if len(hashes) != 2 or any(not re.fullmatch(prefix + r"[0-9a-fA-F]{64}", line)
                               for prefix, line in zip(("0,v,SHA256=", "1,a,SHA256="), hashes)):
        raise ValueError("missing decoded video or audio digest")
    return hashes, peak


def compare_decoded(mp4, flv, lead_in, *, fps=30, marker_shift=0, check_edge=False):
    left, peak = decode(mp4, lead_in, fps=fps, marker_shift=marker_shift, check_edge=check_edge)
    right, _ = decode(flv, lead_in, fps=fps, marker_shift=marker_shift, check_edge=check_edge)
    for track, a, b in zip(("video", "audio"), left, right, strict=True):
        if a != b:
            raise ValueError(f"decoded {track} mismatch")
    return peak
