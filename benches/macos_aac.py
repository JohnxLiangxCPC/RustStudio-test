"""Check the offline macOS AudioToolbox probe with an independent decoder."""

import array
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile

RATE = 48_000
FRAMES = 2 * RATE


def check_stream(data, summary):
    match = re.fullmatch(
        r"AudioToolbox AAC-LC 48000 Hz stereo ADTS, input=96000 packets=(\d+) leading=(\d+) padding=(\d+)",
        summary.strip(),
    )
    if not match:
        raise ValueError("Unexpected AAC diagnostic summary")
    packets, leading, padding = map(int, match.groups())
    if (leading > 8192 or padding >= 1024
            or packets * 1024 != leading + FRAMES + padding):
        raise ValueError("AAC frame count does not match priming and padding")
    offset = 0
    for _ in range(packets):
        header = data[offset:offset + 7]
        if (len(header) != 7 or header[:3] != b"\xff\xf1\x4c"
                or header[3] & 0xfc != 0x80 or header[6] & 3):
            raise ValueError("Expected single-unit 48 kHz stereo AAC-LC ADTS")
        size = ((header[3] & 3) << 11) | (header[4] << 3) | (header[5] >> 5)
        if size <= 7 or offset + size > len(data):
            raise ValueError("Truncated or empty access unit")
        offset += size
    if offset != len(data):
        raise ValueError("Unexpected trailing data after AAC drain")
    return leading, padding


def check_pcm(samples, leading, padding, frames=FRAMES):
    if len(samples) != 2 * (leading + frames + padding):
        raise ValueError("Wrong decoded stereo frame count")
    # Measure each quarter second against the known phase after priming.
    # Test both channels separately so a swap or mono downmix cannot pass.
    for channel, (period, amplitude) in enumerate(((64, 0.4), (32, 0.2))):
        reference = [amplitude * math.sin(math.tau * i / period) for i in range(period)]
        window = RATE // 4
        for start in range(0, frames, window):
            squared = 0.0
            stop = min(start + window, frames)
            for i in range(start, stop):
                value = samples[(leading + i) * 2 + channel]
                if not math.isfinite(value):
                    raise ValueError("Non-finite decoded sample")
                squared += (value - reference[i % period]) ** 2
            if math.sqrt(squared / (stop - start)) > amplitude * 0.15:
                raise ValueError(f"Incorrect tone on channel {channel} at frame {start}")


def verify(path, summary):
    leading, padding = check_stream(path.read_bytes(), summary)
    decoded = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-f", "aac",
         "-i", str(path), "-map", "0:a:0", "-f", "f32le", "-"],
        stdout=subprocess.PIPE, check=True, timeout=30,
    )
    samples = array.array("f", decoded.stdout)
    if sys.byteorder != "little":
        samples.byteswap()
    check_pcm(samples, leading, padding)


def run(binary):
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "tones.aac"
        command = [str(binary), "test-aac-macos", str(output)]
        summary = subprocess.check_output(command, text=True, timeout=30)
        verify(output, summary)
        original = output.read_bytes()
        repeat = subprocess.run(command, capture_output=True, timeout=30)
        if repeat.returncode != 1 or repeat.stdout or output.read_bytes() != original:
            raise ValueError("AAC probe failed to protect the existing file")
        print(summary.strip())
        print("FFmpeg verified both tones and the decoded frame count.")


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve())
