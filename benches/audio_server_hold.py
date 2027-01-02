"""Control only the private Full HD fixture's audio server or playback child and retain relative times."""
import os
from pathlib import Path
import re
import signal
import time


def hold(daemon, config, milliseconds, *, sample=None):
    if daemon.args != ["pipewire", "-c", config]:
        raise ValueError("expected the live test audio server")
    return _hold(daemon, milliseconds, sample=sample)


def hold_player(player, tone, milliseconds):
    """Only the fixture's continuously playing 128-frame source is eligible."""
    if tone.name != "tone.wav" or player.args != ["pw-play", "--target", "0", "--latency", "128", tone]:
        raise ValueError("expected the private test player")
    return _hold(player, milliseconds)


def _hold(child, milliseconds, *, sample=None):
    if type(milliseconds) is not int or not 1 <= milliseconds <= 100:
        raise ValueError("test audio pause must be 1 to 100 ms")
    if child.poll() is not None:
        raise ValueError("expected a live test child")
    handle = os.pidfd_open(child.pid)
    try:
        # Keep the pidfd open across the stop and resume. An exited child
        # cannot cause either signal to be sent to a reused PID.
        if child.poll() is not None:
            raise RuntimeError("test child exited")
        status = Path("/proc") / str(child.pid) / "status"

        def stopped():
            return re.search(r"^State:\s+T\b", status.read_text(), re.M)

        sent = time.monotonic_ns()
        try:
            signal.pidfd_send_signal(handle, signal.SIGSTOP)
            while not stopped():
                if time.monotonic_ns()-sent > 50_000_000:
                    raise RuntimeError("test child did not stop")
                time.sleep(.0002)
            start = time.monotonic_ns()
            if sample is not None:
                sample()
            time.sleep(milliseconds/1000)
            if sample is not None:
                sample()
            end = time.monotonic_ns()
            if not stopped() or end-start < milliseconds*10**6:
                raise RuntimeError("unconfirmed test audio pause")
        finally:
            signal.pidfd_send_signal(handle, signal.SIGCONT)
        return sent, start, end, time.monotonic_ns()
    finally:
        os.close(handle)


def loaded_hold(daemon, config, milliseconds, encoder):
    """Bracket CPU consumed by the live auxiliary process inside the stop."""
    from encoder_activity import process_clock
    clock = process_clock(encoder)
    cpu = []

    def sample():
        cpu.append(time.clock_gettime_ns(clock))

    sample()
    stop = hold(daemon, config, milliseconds, sample=sample)
    sample()
    if encoder.poll() is not None or len(cpu) != 4 or cpu[0] < 0 or sorted(cpu) != cpu:
        raise ValueError("unverified encoder clock across private stop")
    return stop, dict(inner_ns=cpu[2]-cpu[1], outer_ns=cpu[3]-cpu[0])


def worker_windows(observed, timeline):
    """Compare wait accounting around a confirmed stop, even on a failed profile."""
    sent, start, end, resumed = observed
    if not sent <= start < end <= resumed:
        raise ValueError("inconsistent stop boundaries")

    def window(a, b):
        limits = timeline.bounds(a, a, b, b)
        if limits["outer"] is None:
            raise ValueError("private stop outside worker readings")
        # A starved sampler might have fewer than two interior readings.
        # In that case the lower bound remains unknown.
        return dict(duration_ns=b-a, **limits)

    width = 50_000_000
    return dict(before=window(sent-width, sent), during=window(start, end),
                after=window(resumed, resumed+width))


def describe(observed, origin, limit, text):
    """No assumption about clock continuity or one packet per interval."""
    from pipewire_cycles import ticks
    from recording_xruns import gap_history

    sent, start, end, resumed = observed
    if not origin <= sent <= start < end <= resumed <= limit:
        raise ValueError("test audio pause outside observation")
    a, b = ticks(start), ticks(end)
    gaps = {}
    for name in ("system", "microphone"):
        pairs, _ = gap_history(text, name)
        # Signed distances from the confirmed stop to the earlier packet
        # and from the end of that stop to the returning packet.
        gaps[name] = [[int(x)-a, int(y)-b] for x, y in pairs]
    return dict(offset_ns=start-origin, observed_ns=end-start, confirmed_ticks=b-a,
                confirmation_ns=start-sent, resume_ns=resumed-end, packet_offsets=gaps)
