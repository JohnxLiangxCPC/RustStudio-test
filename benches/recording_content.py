"""Check all decoded pictures and tone windows of the private 30 fps fixture."""

from array import array
from contextlib import contextmanager
import math
from pathlib import Path
import subprocess
import sys
import tempfile

from media_probe import probe


def tone_level(samples, hz):
    coefficient = 2 * math.cos(2 * math.pi * hz / 48000)
    a = b = 0.0
    for value in samples:
        a, b = value + coefficient * a - b, a
    power = a * a + b * b - coefficient * a * b
    if not math.isfinite(power):
        raise ValueError("nonfinite decoded audio")
    return 2 * math.sqrt(max(0, power)) / len(samples)


def check_boundaries(segments, *, video_step=1600):
    """A packet starting before a cut stays in the preceding MP4."""
    audio_end = video_end = 0
    for index, segment in enumerate(segments, 1):
        video_end += segment["video_packets"] * video_step
        audio_end += segment["audio_packets"] * 1024
        # Cuts are made on IDR timestamps. Local track clocks restart at
        # zero, so the AAC remainder must carry across successive cuts.
        if not 0 <= audio_end - video_end < 1024:
            raise ValueError(f"AAC packet on wrong side of segment {index} boundary")


def check_timeline(info, segment, *, video_step=1600):
    if [track["time_base"] for track in info["streams"]] != ["1/48000", "1/48000"]:
        raise ValueError("unexpected MP4 time base")
    counts = [0, 0]
    for packet in info["packets"]:
        track = packet["stream_index"]
        if track not in (0, 1):
            raise ValueError("unexpected track")
        step = (video_step, 1024)[track]
        expected = counts[track] * step
        if (packet["pts"], packet["dts"], packet["duration"]) != (expected, expected, step):
            raise ValueError(f"unexpected track {track} timing at packet {counts[track]}")
        counts[track] += 1
    if counts != [segment["video_packets"], segment["audio_packets"]]:
        raise ValueError("incomplete MP4 timeline")


def check_video(data, frames, first):
    if len(data) != frames * 144:
        raise ValueError("unexpected decoded frame count")
    for index in range(frames):
        frame = data[index * 144:(index + 1) * 144]
        if first and index == 0:
            if max(frame) > 32:
                raise ValueError("missing black lead-in")
        elif max(frame) < 100 or max(frame) - min(frame) < 64:
            raise ValueError(f"lost test pattern at local frame {index}")


# A 10 ms block contains fractional cycles of both test tones. A periodic
# Hann taper suppresses leakage from the louder microphone into the monitor
# bin. Its mean is one to preserve the same amplitude threshold as at 100 ms.
SHORT = 480
LEAD_IN = 1600
HANN = tuple(1 - math.cos(2 * math.pi * i / SHORT) for i in range(SHORT))


def joint_tone_windows(pcm, start, frames, captured_frames):
    """Read complete 10 ms windows outwards from a shared mix gap, nearest first."""
    if len(pcm) % 2:
        raise ValueError("incomplete stereo frame")
    stop = min(captured_frames, len(pcm) // 2 - LEAD_IN)
    if start < 0 or frames <= 0 or start + frames > stop:
        raise ValueError("shared gap outside decoded audio")
    result = {}
    for side, offsets in (("before", range(start - SHORT, -1, -SHORT)),
                          ("after", range(start + frames, stop - SHORT + 1, SHORT))):
        result[side] = stereo_windows(pcm, offsets)
    return result


ORIGINAL_MIC = 440
ALTERNATE_MIC = 1160
MARKER_LIMIT = 0.02


def tone_window(pcm, offset, index):
    pos = (LEAD_IN + offset) * 2 + index
    return [x * w for x, w in zip(pcm[pos:pos + 2 * SHORT:2], HANN, strict=True)]


def marker_context(pcm, offset, index, frames, *, system_hz=660):
    """Three 10 ms windows on one channel. Do not read codec lead-in or padding."""
    levels = []
    for start in (offset-SHORT, offset, offset+SHORT):
        if start < 0 or start+SHORT > frames:
            levels.append(None)
        else:
            samples = tone_window(pcm, start, index)
            levels.append([round(tone_level(samples, hz), 6) for hz in (ORIGINAL_MIC, system_hz, ALTERNATE_MIC)])
    return levels


class MarkerExcess(ValueError):
    """Keep the exact channel and frame available to paired decode comparisons."""

    def __init__(self, hz, channel, offset):
        super().__init__(f"unexpected {hz} Hz microphone on {channel} at frame {offset}")
        self.channel = channel
        self.offset = offset


def stereo_windows(pcm, offsets, *, microphone_marker=None, presented_frames=None, system_hz=660):
    """Test both private tones in both speakers, using mix-relative offsets."""
    forbidden = None
    if microphone_marker is not None:
        if microphone_marker not in (ORIGINAL_MIC, ALTERNATE_MIC):
            raise ValueError("unknown private microphone marker")
        forbidden = ALTERNATE_MIC if microphone_marker == ORIGINAL_MIC else ORIGINAL_MIC
    channels = {}
    for index, channel in enumerate(("left", "right")):
        flags = {"system": [], "microphone": []}
        peak = None
        for offset in offsets:
            samples = tone_window(pcm, offset, index)
            if forbidden:
                level = tone_level(samples, forbidden)
                if level >= MARKER_LIMIT:
                    error = MarkerExcess(forbidden, channel, offset)
                    if presented_frames is not None:
                        values = marker_context(pcm, offset, index, presented_frames, system_hz=system_hz)
                        error.add_note(f"Adjacent 440/{system_hz}/1160 Hz levels: {values}")
                    raise error
                if peak is None or level > peak["level"]:
                    peak = dict(hz=forbidden, level=level, frame=offset)
            for name, hz in (("system", system_hz), ("microphone", microphone_marker or ORIGINAL_MIC)):
                flags[name].append("1" if tone_level(samples, hz) >= 0.02 else "0")
        channels[channel] = {key: "".join(bits) for key, bits in flags.items()}
        if peak is not None:
            channels[channel]["excluded_peak"] = peak
    return channels


def tone_recovery(channels):
    """First five strong windows per source and together, or None before confirmation."""
    signals = [channels[channel][name] for channel in ("left", "right") for name in ("system", "microphone")]
    if len(set(map(len, signals))) != 1 or any(set(bits) - {"0", "1"} for bits in signals):
        raise ValueError("inconsistent decoded tone windows")

    def first(inputs):
        flags = "".join("1" if all(bit == "1" for bit in window) else "0" for window in zip(*inputs, strict=True))
        position = flags.find("11111")
        return None if position < 0 else position * SHORT

    return dict(system=first(signals[::2]), microphone=first(signals[1::2]), both=first(signals))


def stable_tones(channels):
    recovery = tone_recovery(channels)
    if recovery["both"] is None:
        raise ValueError("missing 50 ms of simultaneous tones on left and right")
    return recovery


def decoded_recovery(pcm, start, frames, counts, *, microphone_marker=None, presentation=None):
    """Check whole 10 ms windows beginning exactly at the end of a mixer gap."""
    from audio_gaps import file_ranges

    if not 0 <= start <= frames:
        raise ValueError("gap end outside presented audio")
    flags = stereo_windows(pcm, range(start, frames - SHORT + 1, SHORT), microphone_marker=microphone_marker)
    delays = tone_recovery(flags)
    both = delays["both"]
    # Keep only the observations needed for replay, excluding AAC padding.
    checked = (frames - start) // SHORT if both is None else both // SHORT + 5
    evidence = {side: {name: row[name][:checked] for name in ("system", "microphone")}
                for side, row in flags.items()}
    lengths = presentation if presentation is not None else (n * 1024 for n in counts)
    files = None if both is None else file_ranges(lengths, LEAD_IN + start + both, 5 * SHORT)
    return dict(delay=delays, flags=evidence, files=files)


class ShortTone:
    def __init__(self, hz, coverage, retain_windows):
        self.hz = hz
        self.flags = bytearray() if retain_windows else None
        self.start = coverage["longest_gap_start"]
        self.end = None if self.start is None else self.start + coverage["longest_gap"]
        self.windows = self.weak = self.run = self.longest = 0
        self.longest_start = None
        self.inside = self.weak_inside = 0

    def add(self, tapered):
        offset = self.windows * SHORT
        level = tone_level(tapered, self.hz)
        weak = level < 0.02
        if self.flags is not None:
            self.flags.append(weak)
        self.windows += 1
        self.weak += weak
        self.run = self.run + 1 if weak else 0
        if self.run > self.longest:
            self.longest = self.run
            self.longest_start = offset + SHORT - self.run * SHORT
        if self.start is not None and self.start <= offset + SHORT // 2 < self.end:
            self.inside += 1
            self.weak_inside += weak

    def report(self):
        return dict(hz=self.hz, windows_10ms=self.windows, weak_windows=self.weak,
                    longest_weak_run=self.longest, longest_weak_start=self.longest_start,
                    windows_in_longest_gap=self.inside, weak_in_longest_gap=self.weak_inside)


class ToneWindows:
    """Carry partial windows across segment boundaries, skipping one AAC lead-in."""

    def __init__(self, seconds, coverage=None, *, retain_windows=False):
        self.short = {} if coverage is None else {
            "microphone": ShortTone(440, coverage["microphone"], retain_windows),
            "system": ShortTone(660, coverage["system"], retain_windows),
        }
        self.remaining = seconds * 48000
        self.skip = LEAD_IN
        self.pending = array("f")
        self.count = 0
        self.weak = {440: 0, 660: 0}
        self.longest = self.weak.copy()
        self.longest_start = dict.fromkeys(self.weak)
        self.current = self.weak.copy()

    def add(self, samples):
        offset = min(self.skip, len(samples))
        self.skip -= offset
        chunk = samples[offset:offset + self.remaining]
        self.remaining -= len(chunk)
        self.pending.extend(chunk)
        stop = len(self.pending) // 4800 * 4800
        for start in range(0, stop, 4800):
            window = self.pending[start:start + 4800]
            if self.short:
                for pos in range(0, len(window), SHORT):
                    tapered = [sample * weight for sample, weight in zip(window[pos:pos + SHORT], HANN)]
                    for check in self.short.values():
                        check.add(tapered)
            for hz in self.weak:
                level = tone_level(window, hz)
                if level < 0.02:
                    self.weak[hz] += 1
                    self.current[hz] += 1
                    if self.current[hz] > self.longest[hz]:
                        self.longest[hz] = self.current[hz]
                        self.longest_start[hz] = (self.count + 1 - self.current[hz]) * 4800
                else:
                    self.current[hz] = 0
            self.count += 1
        self.pending = self.pending[stop:]

    def report(self):
        if self.remaining or self.pending or self.count in self.weak.values():
            raise ValueError("incomplete audio or absent tone")
        return dict(windows_100ms=self.count, weak_windows=self.weak, longest_weak_run=self.longest,
                    longest_weak_start=self.longest_start,
                    short={name: check.report() for name, check in self.short.items()})


def read_pcm(stream, packets, tones):
    if stream.seek(0, 2) != packets * 1024 * 4:
        raise ValueError("unexpected decoded audio length")
    stream.seek(0)
    while data := stream.read(48000 * 4):
        pcm = array("f", data)
        if sys.byteorder != "little":
            pcm.byteswap()
        tones.add(pcm)


@contextmanager
def joined_aac(folder, segments, *, edited=False, timeout=15):
    """Pass the original packets through one AAC decoder without re-encoding."""
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error", "-xerror"]
    with tempfile.TemporaryFile() as packets:
        for index in range(1, len(segments) + 1):
            path = folder / f"{index:05d}.mp4"
            # For edited MP4s the caller has verified that the next three
            # preroll packets repeat the preceding suffix byte for byte.
            raw = ["-ignore_editlist", "1"] if edited else []
            history = ["-bsf:a", "noise=drop='lt(n,3)'"] if edited and index > 1 else []
            subprocess.run([*ffmpeg, *raw, "-i", path, "-map", "0:a:0", "-c:a", "copy", *history,
                            "-f", "adts", "pipe:1"], stdout=packets, check=True, timeout=timeout)
        packets.seek(0)
        yield packets


def weak_stereo_windows(pcm, frames, *, microphone_marker=None, system_hz=660):
    """Ignore the one-time AAC delay and final packet padding."""
    if frames < SHORT or len(pcm) != 2 * ((frames + LEAD_IN + 1023) // 1024) * 1024:
        raise ValueError("unexpected decoded stereo duration")
    flags = stereo_windows(pcm, range(0, frames - SHORT + 1, SHORT), microphone_marker=microphone_marker,
                           presented_frames=frames, system_hz=system_hz)
    result = {name: {channel: [i for i, bit in enumerate(values[name]) if bit == "0"]
                     for channel, values in flags.items()} for name in ("system", "microphone")}
    if microphone_marker is not None:
        result["excluded_peak"] = {channel: values["excluded_peak"] for channel, values in flags.items()}
        # The last presented samples may lie past the regular 10 ms grid.
        # Check the same full-length window ending exactly at the cut.
        # Keep it out of weak-run counts because it overlaps the last bin.
        if frames % SHORT:
            tail = stereo_windows(pcm, [frames - SHORT], microphone_marker=microphone_marker, presented_frames=frames, system_hz=system_hz)
            result["excluded_tail"] = {side: values["excluded_peak"] for side, values in tail.items()}
    return result


def decode_gap_windows(folder, seconds, segments):
    """Compare separate MP4 decoders with a continuous AAC decode of the same short recording."""
    if not 1 <= seconds <= 60:
        raise ValueError("expected a short private recording")
    return decode_stereo_frames(folder, seconds * 48000, segments)


def recovery_edges(pcm, frames, ends):
    """Measure the two fixture tones relative to their own mixer recovery frames."""
    result = {}
    hop = 48  # 1 ms between 10 ms Hann window centres
    # 41 consecutive windows cover 50 ms from first start to last end.
    required = 1 + 4 * SHORT // hop
    for name, end in ends.items():
        if name not in ("system", "microphone") or type(end) is not int or not 4*SHORT <= end <= frames-5*SHORT:
            raise ValueError("invalid tone recovery reference")
    # Anchor the quiet check inside the common outage. An abrupt return of
    # the earlier tone can also register in the second frequency bin.
    baseline = min(ends.values())
    quiet = stereo_windows(pcm, range(baseline - 3*SHORT, baseline - 2*SHORT, hop))
    for name, end in ends.items():
        if "1" in quiet["left"][name] + quiet["right"][name]:
            raise ValueError(f"expected quiet {name} before recovery")
        offsets = range(end - 2*SHORT - SHORT//2, min(end + 10*SHORT, frames) - SHORT + 1, hop)
        channels = stereo_windows(pcm, offsets)
        left, right = (channels[side][name] for side in ("left", "right"))
        strong = "".join("1" if a == b == "1" else "0" for a, b in zip(left, right, strict=True))
        def confirmation(bits):
            first = bits.find("1" * required)
            if first < 0:
                raise ValueError(f"no sustained stereo {name} recovery")
            # Non-overlapping windows beginning at the exact mix boundary.
            aligned = bits[(end-offsets.start)//hop::SHORT//hop].find("11111")
            if aligned < 0:
                raise ValueError(f"no aligned stereo {name} recovery")
            return dict(center_delta=offsets[first] + SHORT//2 - end, aligned_delay=aligned * SHORT)

        result[name] = dict(end=end, left=confirmation(left), right=confirmation(right), **confirmation(strong))
    return result


def decode_stereo_frames(folder, frames, segments, *, system_hz=660, recovery_ends=None, on_decode=None,
                         microphone_marker=None):
    """Decode the presented prefix, retaining only full analysis windows."""
    if type(frames) is not int or not SHORT <= frames <= 60 * 48000:
        raise ValueError("expected a short private audio prefix")
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error", "-xerror"]

    def decode(source, count, stream=None):
        pcm = array("f", subprocess.check_output(
            [*ffmpeg, *source, "-map", "0:a:0", "-ac", "2", "-f", "f32le", "pipe:1"],
            stdin=stream, timeout=30))
        if len(pcm) != count * 1024 * 2:
            raise ValueError("stereo decode disagrees with AAC packet count")
        if sys.byteorder != "little":
            pcm.byteswap()
        return pcm

    counts = [segment["audio_packets"] for segment in segments]
    if not all(n > 0 for n in counts) or sum(counts) != (frames + LEAD_IN + 1023) // 1024:
        raise ValueError("unexpected number of AAC packets")
    separate = array("f")
    for index, count in enumerate(counts, 1):
        separate.extend(decode(["-i", folder / f"{index:05d}.mp4"], count))
    def decode_joined():
        with joined_aac(folder, segments) as packets:
            return decode(["-f", "aac", "-i", "pipe:0"], sum(counts), packets)

    if on_decode is not None:
        continuous = decode_joined()
        on_decode(segments, [n*1024 for n in counts], separate, continuous)
    independent = weak_stereo_windows(separate, frames, microphone_marker=microphone_marker, system_hz=system_hz)
    if recovery_ends is not None:
        edges = recovery_edges(separate, frames, recovery_ends)
    del separate
    if on_decode is None:
        continuous = decode_joined()
    result = dict(windows=frames // SHORT, independent=independent, continuous=weak_stereo_windows(continuous, frames, microphone_marker=microphone_marker, system_hz=system_hz))
    if recovery_ends is not None:
        result["edges"] = dict(independent=edges, continuous=recovery_edges(continuous, frames, recovery_ends))
    return result


def continuous_decode(folder, seconds, segments, coverage):
    """Preserve AAC decoder state across cuts in the short restart fixture."""
    tones = ToneWindows(seconds, coverage, retain_windows=True)
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error", "-xerror"]
    with joined_aac(folder, segments) as packets, tempfile.TemporaryFile() as pcm:
        subprocess.run([*ffmpeg, "-f", "aac", "-i", "pipe:0", "-map", "0:a:0",
                        "-ac", "1", "-f", "f32le", "pipe:1"],
                       stdin=packets, stdout=pcm, check=True, timeout=15)
        read_pcm(pcm, sum(s["audio_packets"] for s in segments), tones)
    tones.report()
    return tones


def decoder_start_windows(segments):
    # A 10 ms window may straddle the first packet of a later file.
    at_cut = set()
    start = -LEAD_IN
    for segment in segments[:-1]:
        start += segment["audio_packets"] * 1024
        at_cut.update(range(start // SHORT, (start + 1023) // SHORT + 1))
    return at_cut


def compare_windows(independent, continuous, segments):
    at_cut = decoder_start_windows(segments)
    both = continuous_only = 0
    independent_only = []
    for i, (separate, joined) in enumerate(zip(independent, continuous, strict=True)):
        if separate and joined:
            both += 1
        elif separate:
            independent_only.append(i)
        elif joined:
            continuous_only += 1
    return dict(both=both, continuous_only=continuous_only, independent_only=len(independent_only),
                independent_only_at_cut=len(at_cut.intersection(independent_only)),
                first_independent_only=independent_only[0] * SHORT if independent_only else None)


def inspect(folder, seconds, segments, coverage, *, compare_continuous=False):
    check_boundaries(segments)
    tones = ToneWindows(seconds, coverage, retain_windows=compare_continuous)
    for index, segment in enumerate(segments, 1):
        path = folder / f"{index:05d}.mp4"
        info = probe(path, "-show_packets", "-show_entries",
                     "packet=stream_index,pts,dts,duration:stream=time_base")
        check_timeline(info, segment)
        # One independently started decoder per segment. Retain at most one
        # segment's 16x9 thumbnails and a small PCM block in memory.
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "audio.f32"
            video = subprocess.check_output([
                "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path,
                "-map", "0:v:0", "-fps_mode", "passthrough", "-vf", "scale=16:9:flags=area",
                "-pix_fmt", "gray", "-f", "rawvideo", "-",
                "-map", "0:a:0", "-ac", "1", "-f", "f32le", audio,
            ])
            check_video(video, segment["video_packets"], index == 1)
            with audio.open("rb") as stream:
                read_pcm(stream, segment["audio_packets"], tones)
    report = tones.report()
    if compare_continuous:
        continuous = continuous_decode(folder, seconds, segments, coverage)
        report["decoder_comparison"] = {
            name: compare_windows(check.flags, continuous.short[name].flags, segments)
            for name, check in tones.short.items()
        }
    return report
