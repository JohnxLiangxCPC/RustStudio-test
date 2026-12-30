"""Verify synthetic channel recovery inside the prior AAC packet's presented tail."""
from argparse import ArgumentParser
from array import array
import json
import math
from pathlib import Path

from aac_adts import packet_offsets
from full_hd_gst import play
from linux_cut_players import differences, mpv, peaks
from pipewire_retry_recording import decode_packets
from recording_content import LEAD_IN, joined_aac
from seek_frames import check
from video_modes import MODES
from windows_segments import check_edit, inspect_packets

CUT = 48000
CARRIED = 128


def rms(samples, start, end, side):
    values = samples[2 * start + side:2 * end:2]
    if len(values) != end - start or not all(map(math.isfinite, values)):
        raise ValueError("incomplete or nonfinite recovery samples")
    return math.sqrt(math.fsum(x * x for x in values) / len(values))


def measure(samples, reference, offset):
    if not 0 <= offset < CARRIED:
        raise ValueError("recovery must start inside the carried packet")
    end = CUT + offset
    ratios = []
    for side in (0, 1):
        baseline = rms(reference, end, end + CARRIED, side)
        if baseline <= .1 or rms(reference, end - 2048, end, side) >= .35 * baseline:
            raise ValueError("insufficient contrast at the encoded recovery")
        ratio = rms(samples, end, end + CARRIED, side) / baseline
        if not .95 <= ratio <= 1.05:
            raise ValueError("unexpected amplitude at the recovery position")
        ratios.append(ratio)
    carry = peaks(samples, reference, CUT, CARRIED)
    recovered = peaks(samples, reference, end, CARRIED)
    if max(carry + recovered) > .001:
        raise ValueError("changed waveform inside the carried or recovery window")
    return dict(ratio=ratios, carried_peak=carry, recovery_peak=recovered)


def trimmed_comparison(default, filtered, reference):
    length = len(reference) // 2
    if (not length or len(reference) != 2 * length or len(filtered) != len(reference)
            or len(default) % 2 or not length <= len(default) // 2 < length + 1024
            or not all(all(map(math.isfinite, samples)) for samples in (default, filtered, reference))):
        raise ValueError(f"invalid mpv coverage {len(default)//2}, {len(filtered)//2}, {length}")
    ordinary = default[:2 * length]
    result = dict(raw=len(default)//2, frames=length, default_peak=peaks(ordinary, reference, 0, length),
                  differences=differences(ordinary, reference), filtered_peak=peaks(filtered, reference, 0, length))
    if max(result["filtered_peak"]) > .001:
        raise ValueError(f"full track playback mismatch {result}")
    return result


def verify(folder, profile, frames, offset, *, silence=None):
    mode = MODES[profile]
    lengths = [CUT, frames + LEAD_IN - CUT]
    files = [folder / f"{i:05d}.mp4" for i in (1, 2)]
    counts = []
    leading = []
    padding = []
    previous = None
    seeks = 0
    for i, path in enumerate(files):
        part = inspect_packets(path, mode.fps, fps=mode.fps, linux_edits=True)
        if part.profile != profile or part.frames * mode.step != lengths[i]:
            raise ValueError("wrong presentation or profile")
        counts.append(check_edit(part, previous, linux_edits=True))
        seeks += len(check(path, part, edited=True))
        leading.append(part.leading)
        padding.append(part.padding)
        previous = part
    if counts[0] * 1024 != CUT + CARRIED or sum(counts) != (frames + LEAD_IN + 1023) // 1024:
        raise ValueError("unexpected AAC packet coverage")
    if padding != [CARRIED, sum(counts) * 1024 - sum(lengths)]:
        raise ValueError("wrong padding for the published samples")
    with joined_aac(folder, counts, edited=True) as stream:
        offsets = list(packet_offsets(stream, sum(counts)))
        offsets.append(stream.tell())
        reference = decode_packets(stream, offsets, 0, sum(counts))
    result = dict(profile=profile, offset=offset, seeks=seeks, packets=counts)
    if silence is not None:
        if offset != 0 or silence not in (0, 128, 512, 1024, 2048):
            raise ValueError("invalid silence control")
        result.update(silence=silence, files=[])
        start = 0
        for path, length, lead, pad in zip(files, lengths, leading, padding, strict=True):
            default = mpv(path)
            if len(default) > 2 * (length + pad):
                raise ValueError("unexpected mpv padding")
            filtered = mpv(path, edit=(lead, length))
            expected = reference[2 * start:2 * (start + length)]
            result["files"].append(dict(leading=lead, **trimmed_comparison(default, filtered, expected)))
            start += length
        return result
    for name, reader in (("mpv", mpv), ("gstreamer", play)):
        audio = array("f")
        sizes = []
        for path, length, pad in zip(files, lengths, padding, strict=True):
            raw = reader(path)
            if len(raw) % 2 or not length <= len(raw) // 2 <= length + pad:
                raise ValueError(f"unexpected {name} presentation length {len(raw)//2}")
            sizes.append(len(raw) // 2)
            audio.extend(raw[:2 * length])
        result[name] = dict(raw=sizes, **measure(audio, reference, offset))
    return result


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("profile", choices=MODES)
    parser.add_argument("frames", type=int)
    parser.add_argument("offset", type=int)
    parser.add_argument("--silence", type=int, help="measure mpv with explicit edits after decoding")
    args = parser.parse_args()
    print(json.dumps(verify(args.folder, args.profile, args.frames, args.offset, silence=args.silence), separators=(",", ":")))
