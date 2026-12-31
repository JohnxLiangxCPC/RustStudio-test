"""Control only the private Full HD fixture's audio server and retain relative times."""
import os
from pathlib import Path
import re
import signal
import time


def hold(daemon, config, milliseconds):
    if type(milliseconds) is not int or not 1 <= milliseconds <= 100:
        raise ValueError("test audio pause must be 1 to 100 ms")
    if daemon.args != ["pipewire", "-c", config] or daemon.poll() is not None:
        raise ValueError("expected the live test audio server")
    handle = os.pidfd_open(daemon.pid)
    try:
        # Keep the pidfd open across the stop and resume. An exited child
        # cannot cause either signal to be sent to a reused PID.
        if daemon.poll() is not None:
            raise RuntimeError("test audio server exited")
        status = Path("/proc") / str(daemon.pid) / "status"

        def stopped():
            return re.search(r"^State:\s+T\b", status.read_text(), re.M)

        sent = time.monotonic_ns()
        try:
            signal.pidfd_send_signal(handle, signal.SIGSTOP)
            while not stopped():
                if time.monotonic_ns()-sent > 50_000_000:
                    raise RuntimeError("test audio server did not stop")
                time.sleep(.0002)
            start = time.monotonic_ns()
            time.sleep(milliseconds/1000)
            end = time.monotonic_ns()
            if not stopped() or end-start < milliseconds*10**6:
                raise RuntimeError("unconfirmed test audio pause")
        finally:
            signal.pidfd_send_signal(handle, signal.SIGCONT)
        return sent, start, end, time.monotonic_ns()
    finally:
        os.close(handle)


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
