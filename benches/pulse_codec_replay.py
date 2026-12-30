"""Exercise the paired trend calculation across one hour of VisualOn AAC."""
import argparse
import json
import math
from pathlib import Path
import struct
import subprocess
import tempfile

from av_markers import RATE, Pulses
from av_sync import decode_audio
from pulse_pairs import decoded_windows, pulse_windows
from recording_content import LEAD_IN
from segment_tools import stream_output


SECONDS = 3600


def marker(second):
    # Reverse a six-level staircase every five minutes. Measure actual
    # threshold crossings in the PCM using the same detector as the decoder.
    local = second % 600
    delta = min(local, 599-local)//50
    return RATE//10 + delta


def reference(offset):
    data = bytearray(RATE*4)
    starts = []
    for channel, delay in enumerate((0, offset)):
        start = RATE//4 + delay
        signal = [round(16384*math.sin(math.tau*i/48)) for i in range(480)]
        for i, value in enumerate(signal):
            struct.pack_into("<h", data, 4*(start+i)+2*channel, value)
        detector = Pulses(1)
        detector.add(signal)
        first, = detector.finish()
        starts.append(start+first)
    return data, starts


def replay(path, *, boundary_steps=False):
    blocks = {}
    pairs = []
    command = ["gst-launch-1.0", "-q", "fdsrc", "fd=0", "!", "rawaudioparse",
               "pcm-format=s16le", "sample-rate=48000", "num-channels=2", "!",
               "voaacenc", "bitrate=128000", "!", "aacparse", "!",
               "audio/mpeg,mpegversion=4,stream-format=adts", "!", "filesink", f"location={path}"]
    total = SECONDS*RATE
    padded = ((total+LEAD_IN+1023)//1024)*1024
    with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
        for i in range(SECONDS):
            delay = marker(i)
            if boundary_steps and (i//300) % 2:
                delay += 48
            if delay not in blocks:
                blocks[delay] = reference(delay)
            block, (left, right) = blocks[delay]
            pairs.append(dict(system=i*RATE+left, microphone=i*RATE+right))
            encoder.stdin.write(block)
        encoder.stdin.write(bytes((padded-total)*4))
        encoder.stdin.close()
        if encoder.wait():
            raise ValueError("AAC encode failed")
    streams = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-f", "aac", "-count_packets", "-show_entries",
        "stream=codec_name,sample_rate,channels,nb_read_packets", "-of", "json", str(path)]))["streams"]
    if streams != [dict(codec_name="aac", sample_rate=str(RATE), channels=2,
                        nb_read_packets=str(padded//1024))]:
        raise ValueError("unexpected AAC format or packet count")
    channels = [Pulses(SECONDS), Pulses(SECONDS)]
    with stream_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-f", "aac",
                        "-i", str(path), "-f", "s16le", "-"], text=False) as stream:
        decode_audio(stream, channels, padded, 0)
    left, right = [c.finish() for c in channels]
    offsets = []
    for a, b, pair in zip(left, right, pairs, strict=True):
        if max(abs(a-LEAD_IN-pair["system"]), abs(b-LEAD_IN-pair["microphone"]),
               abs((b-a)-(pair["microphone"]-pair["system"]))) > 12:
            raise ValueError("marker position or separation exceeds 0.25 ms tolerance")
        offsets.append(b-a)
    trace = dict(pairs=pairs, missing_by_second=[dict(system=0, microphone=0, both=0)]*SECONDS)
    rows = decoded_windows(pulse_windows(trace, total), pairs, offsets)
    for i, row in enumerate(rows):
        before, after, change = [row[k]["slope_ppm"] for k in
                                 ("offset_trend", "decoded_offset_trend", "codec_shift_trend")]
        if (row["pairs"] != 300 or before*(-1)**i <= 0
                or not math.isclose(after-before, change, abs_tol=1e-12)):
            raise ValueError("inconsistent paired slopes")
        step = row["peak_decoded_step"]
        if step["steps"] != 300-int(i == 0):
            raise ValueError("missing or repeated adjacent pair")
        if boundary_steps and i:
            expected = 48 if i % 2 else -48
            if (step["pair"] != i*300 or step["corrected_frames"] != expected
                    or step["decoded_frames"] != expected+step["codec_frames"]):
                raise ValueError("incorrect attribution of the injected boundary step")
    return dict(packets=padded//1024, decoded_frames=padded, pairs=len(pairs), windows=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boundary-steps", action="store_true",
                        help="shift microphone pulses by one millisecond in alternating five-minute windows")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        result = replay(Path(folder)/"pulses.aac", boundary_steps=args.boundary_steps)
        print(json.dumps(result, separators=(",", ":")))
