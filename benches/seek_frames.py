"""Compare sampled MP4 playback with fresh input seeks, using the native 48 kHz clock."""

import re
import subprocess

from video_modes import MODES


def checkpoints(frames, fps=30):
    """Include the ends, inter pictures, and both five-second flash locations."""
    if frames <= 0:
        raise ValueError("empty segment")
    return sorted({i for i in (0, 1, fps, 5 * fps, frames // 2 + 1, frames - 5 * fps, frames - 1)
                   if 0 <= i < frames})


def audio_frame(frame, step, samples):
    # AAC packets follow their starts. The previous file can own up to 1023
    # samples across a cut, more than one 60 fps video interval. In that case
    # compare the final local PCM block while still seeking the last picture.
    if samples <= 0 or (frame + 1) * step - samples >= 1024:
        raise ValueError("missing audio at seek point")
    return min(frame, (samples - 1) // step)


def parse_hashes(text, profile, targets, samples):
    """Require original local timestamps even when all selected pictures are black."""
    mode = MODES[profile]
    step = mode.step
    sizes = {}
    for frame in targets:
        ticks = frame * step
        audio_ticks = audio_frame(frame, step, samples) * step
        audible = min(step, samples - audio_ticks)
        sizes[0, ticks] = (step, mode.width * mode.height * 3 // 2)
        sizes[1, audio_ticks] = (audible, audible * 4)
    clocks = {}
    hashes = {}
    for row in text.splitlines():
        if row.startswith("#tb "):
            index, rate = row[4:].split(":")
            if int(index) in clocks:
                raise ValueError("duplicate time base")
            clocks[int(index)] = rate.strip()
        if row.startswith("#") or not row.strip():
            continue
        track, dts, pts, duration, size, digest = (field.strip() for field in row.split(","))
        key = int(track), int(pts)
        if (int(dts) != key[1] or key in hashes
                or sizes.get(key) != (int(duration), int(size))
                or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ValueError(f"unexpected decoded track {track} at tick {pts}")
        hashes[key] = digest
    if clocks != {0: "1/48000", 1: "1/48000"} or hashes.keys() != sizes.keys():
        raise ValueError("incomplete seek evidence or incorrect clock")
    return hashes


def timestamp(frame, fps):
    # Avoid rounding up a repeating fraction past the desired video frame.
    return f"{frame * 1_000_000 // fps}us"


def decode(path, profile, samples, targets, *, seek=False, edited=False):
    mode = MODES[profile]
    step = mode.step
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-copyts"]
    if seek:
        target, = targets
        audio = audio_frame(target, step, samples)
        start = max(0, audio - mode.fps // 10)  # 100 ms covers AAC overlap history
        # Seek the video directly. Use a separate demuxer for audio so AAC
        # overlap can be reconstructed without changing the video seek.
        command += ["-ss", timestamp(target, mode.fps), "-i", path]
        # An explicit -ss 0 can skip negative-PTS AAC history in a file
        # with an edit list. Open that stream at its coded beginning.
        if start or not edited:
            command += ["-ss", timestamp(start, mode.fps)]
        command += ["-i", path, "-map", "0:v:0", "-map", "1:a:0"]
        skip = (audio - start) * step
        keep = min(step, samples - audio * step)
        command += ["-af", f"atrim=start_sample={skip}:end_sample={skip + keep},"
                    f"asetnsamples=n={step}:p=0", "-vf", "trim=end_frame=1"]
    else:
        select = "+".join(f"eq(n\\,{n})" for n in targets)
        audio_targets = sorted({audio_frame(n, step, samples) for n in targets})
        audio_select = "+".join(f"eq(n\\,{n})" for n in audio_targets)
        command += ["-i", path, "-map", "0:v:0", "-map", "0:a:0", "-vf", f"select={select}",
                    "-af", f"atrim=end_sample={samples},asetnsamples=n={step}:p=0,aselect={audio_select}"]
    command += ["-fps_mode", "passthrough", "-enc_time_base:v", "1/48000",
                "-c:v", "rawvideo", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le",
                "-f", "framehash", "-hash", "sha256", "-"]
    output = subprocess.check_output(command, timeout=60 if seek else max(60, samples // 48000 * 2),
                                     text=True)
    return parse_hashes(output, profile, targets, samples)


def investigate(path,frame):
    import array
    def pcm(preroll, decoder):
        cmd=["ffmpeg","-nostdin","-v","error","-xerror","-copyts","-c:a",decoder]
        start=max(0,frame-preroll)
        if start:
            cmd+=["-ss",timestamp(start,30)]
        offset=(frame-start)*1600
        cmd+=["-i",path,"-map","0:a:0","-af",f"atrim=start_sample={offset}:end_sample={offset+1600}", "-f","s16le","-"]
        out=array.array('h',subprocess.check_output(cmd,timeout=30))
        assert len(out)==3200
        return out
    def diff(ref,out):
        distance=[abs(x-y) for x,y in zip(ref,out)]
        error=lambda k: sum((ref[i]-out[i+2*k])**2 for i in range(16,3184))
        shift=min(range(-8,9),key=error)
        return f"{max(distance)}/{(sum(x*x for x in distance)/3200)**0.5:.4f}/{sum(bool(x) for x in distance)}/{shift}"
    data=[]
    for decoder in ("aac","aac_fixed"):
        ref=pcm(frame,decoder)
        data.append(decoder+" "+",".join(f"{pre}="+diff(ref,pcm(pre,decoder)) for pre in (3,15,30,90)))
    return f"frame {frame} peak/rms/n/offset "+" ".join(data)


def check(path, part, *, edited):
    mode = MODES[part.profile]
    step = mode.step
    targets = checkpoints(part.frames, mode.fps)
    samples = part.frames * step
    if not edited:
        samples = min(samples, part.packets * 1024)
    expected = decode(path, part.profile, samples, targets)
    for target in reversed(targets):
        actual = decode(path, part.profile, samples, [target], seek=True, edited=edited)
        for track, frame in enumerate((target, audio_frame(target, step, samples))):
            key = track, frame * step
            if actual[key] != expected[key]:
                kind = "video" if track == 0 else "audio"
                if kind == "audio":
                    raise ValueError(investigate(path,frame))
                raise ValueError(f"{kind} seek mismatch at frame {frame}")
    return targets
