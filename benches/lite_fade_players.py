"""Compare player joins to the exact recorded timeline of a private Studio take."""
from array import array
import math

from full_hd_gst import play
from linux_cut_players import mpv
from recording_content import LEAD_IN, SHORT, stereo_windows


def weak(pcm, frames):
    """Keep the exact speaker, route and 10 ms bin even when comparing raw joins."""
    flags = stereo_windows(pcm, range(0, frames, SHORT))
    return {(side, name, index) for side, routes in flags.items()
            for name, bits in routes.items() for index, bit in enumerate(bits) if bit == "0"}


def compare(parts, frames, lengths, allowances, separate, continuous):
    """Never shift a part to improve its match. Only trim the reported tail."""
    size = sum(lengths)
    if (type(frames) is not int or frames < SHORT or frames % SHORT or len(lengths) < 2
            or any(type(n) is not int or n < 1024 for n in lengths)
            or not 0 <= size - LEAD_IN - frames < 1024 or len(separate) != 2*size
            or not 2*size <= len(continuous) < 2*size+2048 or len(continuous) % 2
            or not all(map(math.isfinite, separate)) or not all(map(math.isfinite, continuous))):
        raise ValueError("invalid Studio playback reference")
    raw, aligned = array("f"), array("f")
    extras = []
    peaks = [0., 0.]
    separate_peak = 0.
    for i, (part, n, limit) in enumerate(zip(parts, lengths, allowances, strict=True), 1):
        extra = len(part)//2 - n
        if (type(limit) is not int or not 0 <= limit < 1024 or len(part) % 2
                or not 0 <= extra <= limit or not all(map(math.isfinite, part))):
            raise ValueError(f"invalid player output at {i}, extra {extra}, allowance {limit}")
        start = len(aligned)
        extras.append(extra)
        raw.extend(part)
        aligned.extend(part[:2*n])
        for j, (left, right) in enumerate(((0, 2048), (2048, 2*n))):
            peaks[j] = max(peaks[j], max((abs(a-b) for a, b in zip(
                part[left:right], continuous[start+left:start+right], strict=True)), default=0.))
        separate_peak = max(separate_peak, max(abs(a-b) for a, b in zip(
            part[:2*n], separate[start:start+2*n], strict=True)))
    reference = weak(continuous, frames)
    expected = weak(separate, frames)
    actual = weak(aligned, frames)
    joined = weak(raw, frames) if any(extras[:-1]) else actual
    return dict(extra=extras, final_offset=sum(extras[:-1]), first_peak=peaks[0], rest_peak=peaks[1],
                vs_independent_peak=separate_peak, continuous=len(reference), raw=len(joined),
                presented=len(actual), lost=len(expected-actual), added=len(actual-expected),
                fresh=len(actual-reference), examples=sorted(actual-reference)[:16])


def assess(parts, frames, lengths, allowances, separate, continuous):
    """Report incompatible durations separately, never hide them by trimming."""
    parts = list(parts)
    rejected = []
    extras = []
    for i, (part, n, limit) in enumerate(zip(parts, lengths, allowances, strict=True), 1):
        if len(part) % 2 or not part or not all(map(math.isfinite, part)):
            raise ValueError(f"invalid player PCM at {i}")
        extra = len(part)//2 - n
        extras.append(extra)
        if not 0 <= extra <= limit:
            rejected.append(dict(file=i, extra=extra, limit=limit))
    if rejected:
        return dict(extra=extras, rejected=rejected, final_offset=sum(extras[:-1]))
    return compare(parts, frames, lengths, allowances, separate, continuous)


def locate_window(actual, edited):
    """Find a unique byte-exact stereo window, independently of the MP4 edit."""
    if (not actual or not edited or len(actual) % 2 or len(edited) % 2
            or actual.typecode != "f" or edited.typecode != "f"):
        raise ValueError("invalid stereo window")
    data, window = actual.tobytes(), edited.tobytes()
    stride = 2 * edited.itemsize
    start = 0
    match = None
    while (pos := data.find(window, start)) != -1:
        # Skip byte matches inside a sample or on the right channel. Do
        # not assign a delay to repeated content like a silent segment.
        start = (pos//stride + 1)*stride
        if pos % stride == 0:
            if match is not None:
                return dict(status="ambiguous")
            match = pos//stride
    if match is None:
        return dict(status="unmatched")
    return dict(status="unique", prefix=match, tail=(len(actual)-len(edited))//2-match)


def packet_window(actual, edited, leading):
    """Keep exact matches separate from a different first AAC packet."""
    full = locate_window(actual, edited)
    if full["status"] != "unmatched":
        return full
    # Compare the entire remainder after the first presented access unit.
    # At an aligned cut this consumes exactly one full unit.
    cut = 1024-leading % 1024
    if min(len(actual), len(edited)) <= 2*cut:
        return full
    suffix = locate_window(actual[2*cut:], edited[2*cut:])
    if suffix["status"] != "unique":
        return full
    start = 2*suffix["prefix"]
    left = actual[start:start+2*cut]
    right = edited[:2*cut]
    diff = [abs(a-b) for a, b in zip(left, right, strict=True)]
    return dict(status="suffix", prefix=suffix["prefix"], tail=suffix["tail"],
                first_frames=cut, peak=max(diff), changed=sum(
                    bool(x or y) for x, y in zip(diff[::2], diff[1::2], strict=True)))


def playback(folder, frames, segments, lengths, separate, continuous):
    if len(lengths) != len(segments):
        raise ValueError("missing playback segment")
    outputs = {}
    default_mpv = []
    for name, player in (("gst", play), ("mpv", mpv)):
        parts = (player(folder / f"{i:05d}.mp4") for i in range(1, len(lengths)+1))
        # qtdemux may round an edit up by one frame. mpv can expose every
        # remaining sample of the final packet. Neither may drop a sample.
        allowances = [max(int(name == "gst" and "padding" in s), s.get("padding", 0))
                      for s in segments]
        if name == "mpv" and any("leading" in s for s in segments):
            default_mpv = list(parts)
            parts = default_mpv
        outputs[name] = assess(parts, frames, lengths, allowances, separate, continuous)
    if any("leading" in s for s in segments):
        # Control: decode every physical AAC packet before applying the edit.
        parts = (mpv(folder / f"{i:05d}.mp4", edit=(segment["leading"], length))
                 for i, (segment, length) in enumerate(zip(segments, lengths, strict=True), 1))
        edited = list(parts)
        control = compare(edited, frames, lengths, [0]*len(lengths), separate, continuous)
        if max(control["first_peak"], control["rest_peak"]) > .001:
            raise ValueError("full track edit disagrees with continuous audio")
        outputs["mpv_edit"] = control
        outputs["mpv_windows"] = [
            dict(file=i, leading=s["leading"], padding=s["padding"], **packet_window(raw, reference, s["leading"]))
            for i, (s, raw, reference) in enumerate(zip(segments, default_mpv, edited, strict=True), 1)]
    return outputs
