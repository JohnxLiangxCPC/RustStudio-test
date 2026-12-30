"""Pause only the synthetic FFmpeg child during the steady capture comparison."""
from contextlib import contextmanager, ExitStack
from pathlib import Path
import signal

from worker_trace_pair import frame_count, group_delta, group_sample, wait_for


def stopped(tasks):
    threads = list(tasks.iterdir())
    return bool(threads) and all((t/"status").read_text().split("State:", 1)[1].split()[0] == "T"
                                 for t in threads)


@contextmanager
def hold_child(encoder, tasks, pause):
    if not pause:
        yield
        return
    encoder.send_signal(signal.SIGSTOP)
    try:
        wait_for(encoder, lambda: stopped(tasks))
        yield
        if not stopped(tasks):
            raise ValueError("external encoder resumed during measurement")
    finally:
        encoder.send_signal(signal.SIGCONT)


def check_progress(paused, frames, cpu_ns):
    if paused:
        if frames != 0 or cpu_ns != 0:
            raise ValueError("paused encoder made progress")
    elif frames <= 0 or cpu_ns <= 0:
        raise ValueError("active encoder did not advance")


@contextmanager
def observe_encoder(load, row):
    """Keep all schedstat handles open, with the capture interval inside both reads."""
    _, progress, encoder = load
    tasks = Path("/proc") / str(encoder.pid) / "task"
    paused = row["pause_encoder"]
    with hold_child(encoder, tasks, paused), ExitStack() as stack:
        handles = {t: stack.enter_context((t/"schedstat").open("rb", buffering=0)) for t in tasks.iterdir()}
        before = group_sample(tasks, handles)
        first = frame_count(progress)
        yield
        frames = frame_count(progress)-first
        counters = group_delta(before, group_sample(tasks, handles))
        check_progress(paused, frames, counters["cpu_ns"])
        row.update(encoder_frames=frames, encoder=counters)


def compare(attempt, takes):
    from lite_steady import pressure_case
    from lite_steady_placement import measurements

    plan = pressure_case(attempt)
    if len(takes) != 2 or takes[0]["capture_cpu"] != takes[1]["capture_cpu"]:
        raise ValueError("expected the same capture CPU for both takes")
    by_pause = {}
    for take in takes:
        paused = take["pause_encoder"]
        if (type(paused) is not bool or paused in by_pause or take["stage"] != "complete"
                or take["attempt"] != attempt or take["mode"] != "shared"
                or take["capture_cpu"] != take["encoder_cpu"] or take["worker_nice"] != plan["worker_nice"]
                or take["lite_steady"] != 512 or not take["trace"] or take["restart"] or not take["tones"]):
            raise ValueError("inconsistent paused encoder pair")
        check_progress(paused, take["encoder_frames"], take["encoder"]["cpu_ns"])
        sample = measurements(take)
        holes = take["shared"]["holes"]
        if not 0 <= holes <= min(sample["missing"]):
            raise ValueError("invalid shared hole count")
        by_pause[paused] = dict(sample, holes=holes)
    active, paused = by_pause[False], by_pause[True]
    delta = {k: [a-b for a, b in zip(active[k], paused[k], strict=True)] for k in ("xruns", "missing", "weak")}
    delta["wait_ms_per_s"] = round(active["wait_ms_per_s"]-paused["wait_ms_per_s"], 3)
    delta["holes"] = active["holes"]-paused["holes"]
    return delta


def run_pair(lite, portal, attempt, *, phases=False):
    from lite_steady import run

    # Reverse the order on the other CPU for each capture priority.
    order = (False, True) if attempt in (3, 5) else (True, False)
    takes = [run(lite, portal, 512, trace=True, pressure=attempt, tones=True, pause_encoder=paused, phases=phases)
             for paused in order]
    return dict(takes=takes, active_minus_paused=compare(attempt, takes))


def run_exit_pair(lite, portal, attempt, *, reverse=False):
    """Compare the same paused load released at two different points in a take."""
    from lite_steady import run

    if attempt not in (4, 5):
        raise ValueError("expected the two low-priority shared trials")
    order = (False, True) if (attempt == 4) != reverse else (True, False)
    takes = []
    for deferred in order:
        row = run(lite, portal, 512, trace=True, pressure=attempt, tones=True,
                  pause_encoder=True, phases=True, defer_exit=deferred)
        check_progress(True, row["encoder_frames"], row["encoder"]["cpu_ns"])
        duration = row["encoder"]["inner_ns"]
        if (row["stage"] != "complete" or row["worker_nice"] != 19
                or row["capture_cpu"] != row["encoder_cpu"]
                or row.get("defer_exit", False) != deferred
                or (duration < 18_000_000_000 if deferred else not 2_000_000_000 <= duration < 4_000_000_000)):
            raise ValueError("unexpected pause duration or placement")
        takes.append(row)
    if takes[0]["capture_cpu"] != takes[1]["capture_cpu"]:
        raise ValueError("capture CPU changed between exit trials")
    return takes
