"""Expected NV12 dimensions and frame clocks for encoder diagnostics."""

from typing import NamedTuple


class Mode(NamedTuple):
    width: int
    height: int
    fps: int

    @property
    def step(self):
        return 48000 // self.fps

    @property
    def linux_lead(self):
        # The VisualOn delay stays at 1600 audio samples at both rates.
        return 1600 // self.step


MODES = {f"{height}p{fps}": Mode(width, height, fps)
         for width, height in [(1280, 720), (1920, 1080)] for fps in (30, 60)}
