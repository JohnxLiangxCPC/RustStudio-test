"""Compare each edited Lite MP4 with fresh starts on the same unique AAC packets."""
from aac_adts import packet_offsets
from recording_content import LEAD_IN, joined_aac, weak_stereo_windows
from retry_edits import presentation


def restart(stream, counts, frames, continuous, decode):
    from pipewire_retry_recording import replay_cuts

    offsets = list(packet_offsets(stream, sum(counts)))
    offsets.append(stream.tell())

    def read(start, end):
        return decode(stream, offsets, start, end)

    if read(0, sum(counts)) != continuous:
        raise ValueError("AAC reference changed during replay")
    return replay_cuts(counts, frames, 0, continuous, read)


def inspect_edited(inspect, path, fps, count):
    from pipewire_retry_recording import decode_packets

    control = {}

    def compare(segments, lengths, separate, continuous):
        frames = sum(lengths) - LEAD_IN
        counts = [s["audio_packets"] for s in segments]
        with joined_aac(path, segments, edited=True) as stream:
            fresh, cuts = restart(stream, counts, frames, continuous, decode_packets)
        # Compare the same 1024 frames on both paths. The first unique packet
        # can start after the MP4 edit boundary by the preceding padding.
        for cut in cuts:
            start = 2*(cut["start"] + LEAD_IN)
            end = start + 2*min(1024, cut["frames"])
            cut["edited_peak"] = max(abs(x-y) for x, y in zip(
                separate[start:end], continuous[start:end], strict=True))
        control.update(cuts=cuts, weak=weak_stereo_windows(fresh, frames))

    result = inspect(path, fps, count, expected_size=(1920, 1080), edited=True, on_decode=compare,
                     on_audio=lambda audio, _: {m: audio[m] for m in ("independent", "continuous")})
    if len(control["cuts"]) != result["segments"]-1:
        raise ValueError("incomplete AAC restart coverage")
    return dict(result, cold=control)


def verify_edits(text, takes):
    lines = [line for line in text.splitlines() if line.startswith("Linux AAC edits")]
    if len(lines) != 2:
        raise ValueError("expected two AAC reports")
    for line, take in zip(lines, takes, strict=True):
        report = presentation(line, take["decoded"]["edits"])
        if "last_window" not in report:
            raise ValueError("missing last AAC window")
        take["presentation"] = report
