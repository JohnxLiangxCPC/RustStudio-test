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
                print(f"{name} gap position: 0 starts 14400000 for 512 frames", file=out)
                print(f"{name} gap cycles: {before} to {before+1024}, missing 512 input frames", file=out)
                print(f"{name} gap dispatch: 0 {timing}", file=out)
        profile(raw)
        started = time.monotonic()
        result = json.loads(subprocess.check_output(
            [sys.executable, "-B", Path(__file__).with_name("recording_xrun_windows.py"), log, raw]))
        elapsed = time.monotonic() - started
        verify(result)
        print(json.dumps(dict(profile_bytes=raw.stat().st_size, seconds=round(elapsed, 3),
                              peak_kib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
                              windows=WINDOWS, cycles=CYCLES,
                              xruns=[result[n]["xruns"] for n in ("system", "microphone")])))


if __name__ == "__main__":
    main()
