"""Bound capture scheduling between observed MP4 openings without pausing the recorder."""
from recording_xruns import profiles
from worker_trace_pair import frame_count, sample


def load_config(row, audio, trial, period):
    if (row.get("profile") != "720p30" or row.get("stop_cut") != 2 or audio != "observe"
            or type(trial) is not int or not 1 <= trial <= 6
            or type(period) is not int or period not in (128, 512)):
        raise ValueError("encoder load requires 720p30, cut 2, observe, trial 1..6 and period 128 or 512")
    modes = ("idle", "separate", "shared")
    return dict(attempt=trial, period=period, mode=(modes + modes[::-1])[trial - 1], placement_block_size=3)


def observe_cut(task, load, folder, wait):
    from pipewire_retry_recording import pressure_placement

    _, progress, encoder = load
    points = []
    pressure_placement(task, load, apply=True)
    with task.open("rb", buffering=0) as handle:
        for index in (1, 2, 3):
            path = folder / f"{index:05d}.partial.mp4"
            wait(path.is_file)
            points.append((sample(handle), frame_count(progress) if encoder else 0))
            pressure_placement(task, load)
    return points


def summarize(config, points, records):
    from pipewire_retry_recording import FOLLOWER, phase_counters, worker_intervals

    if len(points) != 3:
        raise ValueError("three file openings required")
    samples, progress = zip(*points)
    phases = worker_intervals(samples)
    bounds = {}
    results = {}
    for i, (elapsed, cpu, wait, slices) in enumerate(phases):
        label = ("first", "second")[i]
        frames = progress[i + 1] - progress[i]
        if frames < 0 or (frames == 0) != (config["mode"] == "idle"):
            raise ValueError("unexpected external encoder progress")
        bounds[label] = (samples[i][1], samples[i + 1][0])
        results[label] = dict(inner_ns=elapsed, outer_ns=samples[i + 1][1] - samples[i][0],
                              cpu_ns=cpu, wait_ns=wait, timeslices=slices, external_frames=frames)
    observed = profiles(records)
    counters = {}
    for name, node in FOLLOWER.items():
        cycles = observed[node]
        if any(c["duration"] != config["period"] for c in cycles):
            raise ValueError(f"unexpected {name} driver period")
        counters[name] = phase_counters(cycles, node, bounds)
        if any(counters[name][key]["xruns"] is None for key in bounds):
            raise ValueError(f"insufficient {name} counter observations")
    return dict(**config, worker=results, inputs=counters)
