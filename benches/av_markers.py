"""Streaming detectors for controlled white flashes and 1 kHz stereo pulses."""

from array import array
import sys

RATE = 48_000
FRAME = RATE // 30
GRID = 16 * 9


class Flashes:
    """Keep one onset per white interval, even across adjacent files."""

    def __init__(self, expected, *, step=FRAME):
        self.step = step
        self.expected = expected
        self.frames = 0
        self.white = 0
        self.onsets = []

    def add(self, grid):
        if len(grid) != GRID:
            raise ValueError("incomplete 16x9 luminance grid")
        if min(grid) >= 200:
            if not self.white:
                if len(self.onsets) == self.expected:
                    raise ValueError("extra flash")
                self.onsets.append(self.frames * self.step)
            self.white += 1
            if self.white > 4:
                raise ValueError("flash exceeds four video frames")
        elif max(grid) <= 50:
            self.white = 0
        else:
            raise ValueError(f"ambiguous brightness at frame {self.frames}")
        self.frames += 1


class Pulses:
    """Detect a 10 ms bipolar pulse in a quiet, single-channel test track."""

    THRESHOLD = 3000  # signed 16-bit samples, about 9% of full scale
    GAP = RATE // 500  # tolerate at most 2 ms between active samples

    def __init__(self, expected):
        self.expected = expected
        self.onsets = []
        self.samples = 0
        self.first = None
        self.last = self.active = self.crossings = 0
        self.positive = False

    def _close(self):
        if self.first is None:
            return
        span = self.last - self.first + 1
        if not (240 <= span <= 960 and self.active >= 200 and 12 <= self.crossings <= 28):
            raise ValueError(f"unexpected pulse shape at sample {self.first}")
        if len(self.onsets) == self.expected:
            raise ValueError("extra audio pulse")
        self.onsets.append(self.first)
        self.first = None

    def add(self, pcm):
        # Skip entire silent blocks in C. Keep pending pulse state for the next
        # block, including when the input file ends in the middle of a pulse.
        if pcm and (max(pcm) >= self.THRESHOLD or min(pcm) <= -self.THRESHOLD):
            for index, value in enumerate(pcm, self.samples):
                if abs(value) < self.THRESHOLD:
                    continue
                if index - self.last > self.GAP:
                    self._close()
                if self.first is None:
                    self.first = index
                    self.active = self.crossings = 0
                elif self.positive != (value > 0):
                    self.crossings += 1
                self.positive = value > 0
                self.active += 1
                self.last = index
                if index - self.first >= 960:
                    raise ValueError(f"pulse exceeds 20 ms at sample {self.first}")
        self.samples += len(pcm)
        if self.samples - self.last > self.GAP:
            self._close()

    def finish(self):
        self._close()
        return self.onsets


def add_stereo(channels, data):
    """Feed one packed s16le block without downmixing the two onsets."""
    if len(data) % 4:
        raise ValueError("incomplete stereo sample")
    samples = array("h", data)
    if sys.byteorder != "little":
        samples.byteswap()
    for i, detector in enumerate(channels):
        detector.add(samples[i::2])


def schedule(seconds):
    """The existing two-second encoder probe or a capture with five-second handles."""
    if seconds == 2:
        return [0, RATE]
    if not 12 <= seconds <= 8 * 3600:
        raise ValueError("expected the 2 s diagnostic or 12 s to 8 h of capture")
    return [t * RATE for t in range(5, seconds - 5, 300)] + [(seconds - 5) * RATE]


def channel_metrics(offsets):
    # Compare exact sample counts. Milliseconds are display values only.
    peak = max(map(abs, offsets))
    change = offsets[-1] - offsets[0]
    return dict(offset_ticks=offsets,
                offset_ms=[round(value / 48, 3) for value in offsets],
                peak_abs_ms=round(peak / 48, 3), change_ms=round(change / 48, 3),
                within_80ms=peak <= 80 * 48, within_30ms_change=abs(change) <= 30 * 48)


def score(seconds, flashes, left, right, *, step=FRAME):
    expected = schedule(seconds)
    if not len(flashes) == len(left) == len(right) == len(expected):
        raise ValueError(f"expected {len(expected)} flash/pulse pairs, found "
                         f"{len(flashes)} flashes, {len(left)} left and {len(right)} right pulses")
    for track in (flashes, left, right):
        if track[0] < 0 or any(b <= a for a, b in zip(track, track[1:])):
            raise ValueError("unordered or negative markers")
    # Allow a common playback start offset, never subtract it from A/V error.
    origin = flashes[0] - expected[0]
    if abs(origin) > (FRAME if seconds == 2 else 4 * RATE):
        raise ValueError("first flash outside start window")
    if any(abs(actual - nominal - origin) > 2 * step
           for actual, nominal in zip(flashes, expected)):
        raise ValueError("unexpected flash cadence")
    result = dict(time_base="1/48000", flash_ticks=flashes)
    for name, onsets in (("left", left), ("right", right)):
        result[name] = channel_metrics([a - v for a, v in zip(onsets, flashes)])
    result["within_limits"] = all(result[ch]["within_80ms"] and result[ch]["within_30ms_change"]
                                  for ch in ("left", "right"))
    return result
