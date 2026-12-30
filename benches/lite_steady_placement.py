"""Compare moving only the external encoder while recording both Lite inputs."""
from lite_steady import INPUTS, pressure_case, run


def order(attempt):
    pressure_case(attempt)
    # Reverse the order for each priority when switching capture CPUs.
    return ("shared", "separate") if attempt in (3, 5) else ("separate", "shared")


def measurements(row):
    worker = row["schedule"]["worker"]
    if worker["elapsed_ns"] <= 0 or worker["wait_ns"] < 0:
        raise ValueError("invalid scheduler interval")
    return dict(wait_ms_per_s=1000*worker["wait_ns"]/worker["elapsed_ns"],
                xruns=[sum(pair[i] for pair in row["schedule"]["xruns"].values()) for i in range(2)],
                missing=[row["inputs"][name]["missing"] for name in INPUTS],
                weak=[row["decoded"]["tone_path"][name]["aac"] for name in INPUTS])


def compare(attempt, takes):
    """Keep the direction shared minus separate, regardless of run order."""
    plan = pressure_case(attempt)
    if len(takes) != 2 or takes[0]["capture_cpu"] != takes[1]["capture_cpu"]:
        raise ValueError("expected two runs on the same capture CPU")
    if any(takes[0].get(key) != takes[1].get(key) for key in ("second_driver", "second_period", "wide")):
        raise ValueError("driver assignment changed between takes")
    samples = {}
    for mode, row in zip(order(attempt), takes, strict=True):
        capture, encoder = row["capture_cpu"], row["encoder_cpu"]
        if (row["stage"] != "complete" or row["mode"] != mode or row["attempt"] != attempt
                or row["worker_nice"] != plan["worker_nice"] or row["lite_steady"] != 512
                or not row["trace"] or not row.get("tones") or row["restart"]
                or any(type(i) is not int or i < 0 for i in (capture, encoder))
                or (capture == encoder) != (mode == "shared") or row["encoder_frames"] <= 0):
            raise ValueError("inconsistent steady placement or load")
        samples[mode] = measurements(row)
    shared, separate = samples["shared"], samples["separate"]
    delta = {k: [a-b for a, b in zip(shared[k], separate[k], strict=True)] for k in ("xruns", "missing", "weak")}
    delta["wait_ms_per_s"] = round(shared["wait_ms_per_s"]-separate["wait_ms_per_s"], 3)
    return delta


def run_pair(lite, portal, attempt, *, second_driver=None, second_period=None, wide=False):
    takes = [run(lite, portal, 512, trace=True, pressure=attempt, tones=True, second_driver=second_driver,
                 second_period=second_period, wide=wide, separate_encoder=mode == "separate")
             for mode in order(attempt)]
    return dict(takes=takes, shared_minus_separate=compare(attempt, takes))


def inherited_pair(lite, portal, attempt, second_driver, *, sustained=False):
    """Keep the recorder's default CPU set with and without an external encoder."""
    if attempt not in (3, 6) or second_driver not in INPUTS:
        raise ValueError("expected a normal-priority dual-driver trial")
    modes = ("active", "idle") if attempt == 3 else ("idle", "active")
    takes = []
    for mode in modes:
        row = run(lite, portal, 512, trace=True, pressure=attempt, tones=True, second_driver=second_driver,
                  second_period=128, wide=True, inherited_load=mode, sustained=sustained,
                  encoder_nice=0 if sustained and mode == "active" else None)
        if sustained:
            elapsed = row["schedule"]["worker"]["elapsed_ns"]
            if (not 18_000_000_000 <= elapsed < 19_000_000_000
                    or elapsed != row["phase_ns"]["sample"]
                    or (mode == "active") != (row["phase_ns"]["stop"] > 0)
                    or (mode == "active" and elapsed > row["encoder"]["inner_ns"])):
                raise ValueError("invalid inherited load sample")
            for name in INPUTS:
                result = row["returns"][name]
                phases = result["load"]
                if (sum(phases["xruns"].values()) != sum(result["wide"]["xruns"])
                        or sum(phases["mix"].values()) != row["inputs"][name]["missing"]
                        or sum(phases["gaps"].values()) != row["inputs"][name]["gaps"]):
                    raise ValueError("inconsistent load phase totals")
        allowed = row["capture_cpus"]
        if (row["stage"] != "complete" or row["mode"] != "inherited" or row["capture_cpu"] is not None
                or row["inherited_load"] != mode or row["worker_nice"] != 0 or row["attempt"] != attempt
                or row["second_driver"] != second_driver or row["second_period"] != 128
                or len(allowed) < 2 or sorted(set(allowed)) != allowed
                or any(type(cpu) is not int or cpu < 0 for cpu in allowed)
                or takes and takes[0]["capture_cpus"] != allowed):
            raise ValueError("inconsistent inherited placement")
        if mode == "active":
            if row["encoder_cpu"] != allowed[int(attempt == 6)] or row["encoder_frames"] <= 0:
                raise ValueError("external encoder not active on the selected CPU")
        elif row["encoder_cpu"] is not None or "encoder_frames" in row:
            raise ValueError("unexpected external load during control take")
        takes.append(row)
    return takes


def affinity_pair(lite, portal, attempt, second_driver):
    """Change only the capture mask while keeping FFmpeg busy on one CPU."""
    return _sustained_pair(lite, portal, attempt, second_driver, (("shared", 128), ("inherited", 128)))


def period_pair(lite, portal, attempt, second_driver, *, inherited=False):
    """Keep the two drivers and CPU placement fixed. Only change one quantum."""
    if type(inherited) is not bool:
        raise ValueError("expected explicit worker placement")
    mode = "inherited" if inherited else "shared"
    return _sustained_pair(lite, portal, attempt, second_driver, ((mode, 128), (mode, 512)))


def _sustained_pair(lite, portal, attempt, second_driver, conditions):
    from lite_steady_encoder import check_progress

    if attempt not in (3, 6) or second_driver not in INPUTS:
        raise ValueError("expected a normal-priority dual-driver trial")
    takes = []
    sequence = conditions if attempt == 3 else reversed(conditions)
    for mode, period in sequence:
        pinned = mode == "shared"
        row = run(lite, portal, 512, pressure=attempt, trace=True, tones=True,
                  second_driver=second_driver, second_period=period, wide=True, sustained=True,
                  encoder_nice=0, inherited_load=None if pinned else "active")
        allowed = row["allowed_cpus"]
        elapsed = row["schedule"]["worker"]["elapsed_ns"]
        if (row["stage"] != "complete" or row["mode"] != mode or row["attempt"] != attempt
                or row["second_driver"] != second_driver or row["second_period"] != period
                or row["lite_steady"] != 512 or not row["wide"] or not row["trace"] or not row["tones"]
                or row["worker_nice"] != 0 or row["encoder_nice"] != 0 or row["pause_encoder"]
                or not row["sustained"] or not 18_000_000_000 <= elapsed < 19_000_000_000
                or elapsed > row["encoder"]["inner_ns"]
                or len(allowed) < 2 or allowed != sorted(set(allowed))
                or row["encoder_cpu"] != allowed[int(attempt == 6)]
                or row["capture_cpu"] != (row["encoder_cpu"] if pinned else None)
                or (not pinned and row["capture_cpus"] != allowed)
                or (takes and takes[0]["allowed_cpus"] != allowed)):
            raise ValueError("mismatched sustained capture trial")
        check_progress(False, row["encoder_frames"], row["encoder"]["cpu_ns"])
        takes.append(row)
    return takes
