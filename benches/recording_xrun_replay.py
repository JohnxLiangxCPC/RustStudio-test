"""Generate an hour of profiler records offline and check the windowed CLI."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time


PER_WINDOW = 28125  # 300 seconds at 48 kHz with a 512-frame quantum
WINDOWS = 12
CYCLES = WINDOWS * PER_WINDOW


def profile(path):
    with path.open("w", encoding="utf-8") as out:
        out.write("[\n")
        for i in range(CYCLES):
            stamp = 1_000_000_000 + i*512*1_000_000_000//48000
            out.write('{"type":"info"},\n')
            out.write('{"type":"clock","rate":"1/48000","duration":512,"id":1,"nsec":%d},\n' % stamp)
            out.write('{"type":"driver","id":1},\n')
            for index, node in enumerate(("ruststudio-system", "ruststudio-mic"), 2):
                if index == 3 and i == 200000:
                    continue
                count = 50 + i//PER_WINDOW + 2*(index == 3 and i > 200000)
                wake = stamp + 10 + (i % 100)
                out.write('{"type":"follower","name":"%s","id":%d,"xrun_count":%d,"status":"finished",'
                          '"signal":%d,"awake":%d,"finish":%d},\n' % (node, index, count, stamp+10, wake, wake+2))
        out.write("{}]\n")


def verify(result):
    # The driver's clock starts 256 frames before the mix. A single jump
    # therefore spans two mix windows, without increasing the counter twice.
    windows = result["mix_windows"]
    if len(windows) != WINDOWS:
        raise ValueError("wrong number of mix windows")
    for i, row in enumerate(windows):
        expected = 256 if i < 2 else 0
        groups = [dict(frames=expected, system=dict(match="unique", xrun="rise", wait="zero"),
                       microphone=dict(match="unique", xrun="rise", wait="unknown"))] if expected else []
        if row != dict(start=i*14400000, end=(i+1)*14400000, shared=expected,
                       system_only=0, microphone_only=0, groups=groups):
            raise ValueError("wrong mix-relative loss position")
    pulse = result["mix_loss"]["pulse_loss"]
    if (pulse["seconds"] != 3600 or not all(pulse["positions_checked"].values())
            or pulse["trace"] != "regular"):
        raise ValueError("incomplete pulse comparison")
    if (pulse["calibration"]["change_frames"] != 1799 or pulse["excursion"]["pair"] != 1200
            or pulse["excursion"]["change_frames"] != 2320):
        raise ValueError("wrong pulse excursion")
    for i, (row, check) in enumerate(zip(windows, pulse["windows"], strict=True)):
        expected = row["shared"]
        peak = dict(second=299+i, frames=256) if i < 2 else None
        peak_pair = 1200 if i == 4 else (i+1)*300-2
        peak_change = 2320 if i == 4 else peak_pair//2
        offsets = check["offset_frames"]
        if (check["first_pair"], check["pairs"], offsets["peak_pair"], offsets["peak_change"]) != (
                i*300, 300, peak_pair, peak_change):
            raise ValueError("wrong five-minute pulse offset")
        if (check["start"] != row["start"] or check["end"] != row["end"]
                or check["missing"] != dict(system=expected, microphone=expected, both=expected)
                or check["any_missing"] != expected or check["peak_shared_second"] != peak):
            raise ValueError("pulse and mixer loss windows disagree")
    for name in ("system", "microphone"):
        mic = name == "microphone"
        track = result[name]
        if (track["cycles"], track["visible"], track["xruns"], len(track["windows"])) != (
                CYCLES, CYCLES-mic, WINDOWS-1+2*mic, WINDOWS):
            raise ValueError("wrong cycle totals")
        for i, row in enumerate(track["windows"]):
            lost = int(mic and i == 200000//PER_WINDOW)
            start = i*PER_WINDOW*512
            if (row["index"], row["first_frame"], row["last_frame"], row["visible"],
                    row["absent_before"], row["xruns"], row["unpaired_xruns"]) != (
                    i, start, start+(PER_WINDOW-1)*512, PER_WINDOW-lost,
                    lost, int(i>0)+2*lost, 2*lost):
                raise ValueError("wrong driver window")
            stats = row["wake_stats"]
            for key, n in (("rise", int(i>0)), ("flat", PER_WINDOW-1-2*lost),
                           ("unpaired", int(i==0)+lost)):
                if (stats[key]["observations"], stats[key]["measured"]) != (n, n):
                    raise ValueError("wrong wake counts")
            if stats["flat"]["peak_ns"] != 99 or (i and stats["rise"]["p50_ns"] != i*PER_WINDOW % 100):
                raise ValueError("wrong wake delay")
        gap, = track["gaps"]
        if (gap["xrun_delta"], gap["wait_ns"], gap["window"]) != (1, 0 if not mic else None, "matched"):
            raise ValueError("wrong gap endpoint pairing")


def main():
    import resource  # Linux peak resident set in KiB

    with tempfile.TemporaryDirectory() as folder:
        raw = Path(folder)/"profile.json"
        log = Path(folder)/"take.log"
        before = 48000 + (PER_WINDOW-1)*512
        with log.open("w", encoding="utf-8") as out:
            for name, timing in (("system", "elapsed 21333333 ns, CPU 10 ns, runnable wait 0 ns, timeslices 1"),
                                 ("microphone", "unavailable")):
                print(f"{name} gap trace: 1 intervals, 0 omitted", file=out)
                print(f"{name} gap position: 0 starts 14399744 for 512 frames", file=out)
                print(f"{name} gap cycles: {before} to {before+1024}, missing 512 input frames", file=out)
                print(f"{name} gap dispatch: 0 {timing}", file=out)
                print(f"{name}: 172799488/172800000 aligned frames, missing 512", file=out)
                print(f"{name} mix losses: unavailable", file=out)
                print(f"{name} mix ranges: 1 spans", file=out)
                print(f"{name} mix range: 14399744 for 512 frames", file=out)
            print("Both inputs missing: 512 stereo frames", file=out)
            print("Longest shared gap: 512 stereo frames from 14399744 at 48000 Hz", file=out)
            print("Shared mix trace: 1 intervals, 0 omitted", file=out)
            print("Shared mix gap: 0 starts 14399744 for 512 frames", file=out)
            print("Input pulses: 3600 pairs at 48000 Hz, system 24000..172776000, "
                  "mic minus system first -120, last 1679, min -120, max 2200, change 1799 frames", file=out)
            for i in range(3600):
                system = i*48000 + 24000
                offset = 2200 if i == 1200 else i//2 - 120
                print(f"Pulse pair {i}: system {system}, microphone {system+offset}", file=out)
            for second in range(3600):
                n = 256 if second in (299, 300) else 0
                print(f"Pulse second {second}: system missing {n}, microphone missing {n}, both missing {n}", file=out)
        profile(raw)
        started = time.monotonic()
        result = json.loads(subprocess.check_output(
            [sys.executable, "-B", Path(__file__).with_name("recording_xrun_windows.py"), log, raw]))
        elapsed = time.monotonic() - started
        verify(result)
        print(json.dumps(dict(profile_bytes=raw.stat().st_size, seconds=round(elapsed, 3),
                              pulse_seconds=result["mix_loss"]["pulse_loss"]["seconds"],
                              peak=result["mix_loss"]["pulse_loss"]["excursion"],
                              peak_kib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
                              windows=WINDOWS, cycles=CYCLES, shared=[w["shared"] for w in result["mix_windows"]],
                              xruns=[result[n]["xruns"] for n in ("system", "microphone")])))


if __name__ == "__main__":
    main()
