"""Verify the local Apple Silicon ZIP in temporary storage. No artifact upload."""
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import tempfile
import time

from native_idle import measure
from macos_idle import window


def main():
    if (os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted"
            or sys.platform != "darwin" or platform.machine() != "arm64"):
        raise RuntimeError("requires fresh hosted Apple Silicon Mac")
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "Lite.zip"
        build = subprocess.run([sys.executable, "-B", "packaging/macos/build.py", archive],
                               text=True, capture_output=True)
        if build.returncode:
            for line in build.stderr.splitlines()[-5:]:
                print("::error::" + line[:250])
            raise RuntimeError("failed to build app")
        report = json.loads(build.stdout)
        if (archive.stat().st_size != report["zip_bytes"] or report["zip_bytes"] >= 50000000
                or sha256(archive.read_bytes()).hexdigest() != report["sha256"]):
            raise ValueError("archive size or identity mismatch")
        unpack = Path(tmp) / "restored"
        subprocess.run(["ditto", "-x", "-k", archive, unpack], check=True)
        app = unpack / "RustStudio Lite.app"
        subprocess.run(["codesign", "--verify", "--strict", app], check=True)
        exe = app / "Contents/MacOS/RustStudio"
        report.update(macos=platform.mac_ver()[0], hardware=subprocess.check_output(
            ["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip(),
            logical_cpus=os.cpu_count(), ram_bytes=int(subprocess.check_output(["sysctl", "-n", "hw.memsize"])),
            program_bytes=exe.stat().st_size, program_sha256=sha256(exe.read_bytes()).hexdigest(),
            allocated_bytes=sum(p.stat().st_blocks * 512 for p in app.rglob("*") if p.is_file()))
        print("::notice::Package " + json.dumps(report, separators=(",", ":")), flush=True)
        log = Path(tmp) / "run.log"
        with log.open("wb") as stream:
            proc = subprocess.Popen([exe, "--benchmark"], stdout=stream, stderr=subprocess.STDOUT)
        try:
            for _ in range(75):
                if proc.poll() is not None:
                    raise RuntimeError("app exited before first frame")
                if b"RUSTSTUDIO_FIRST_FRAME" in log.read_bytes() and window(proc.pid):
                    break
                time.sleep(0.4)
            else:
                raise RuntimeError("no first frame or visible window")
            row = measure(proc.pid)
            print("::notice::Idle " + json.dumps(row, separators=(",", ":")))
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=15)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"::error::{type(error).__name__} {error}")
        raise
