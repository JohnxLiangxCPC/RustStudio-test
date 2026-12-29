"""Paired synthetic idle runs on disposable native GitHub workers."""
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

from hosted_obs import install, WINDOWS
from native_idle import measure, platform_counters
from native_idle_pair import calibrate, summarize


def blank_profile(config):
    config.mkdir(parents=True, exist_ok=False)
    profile = config / "basic/profiles/Blank"
    profile.mkdir(parents=True)
    path = config / "basic/scenes/Blank.json"
    path.parent.mkdir()
    (config / "global.ini").write_text("""[General]
FirstRun=true
MacOSPermissionsDialogLastShown=10
EnableAutoUpdates=false
ConfirmOnExit=false
Language=en-US
LastVersion=503447555
[Basic]
Profile=Blank
ProfileDir=Blank
SceneCollection=Blank
SceneCollectionFile=Blank
[BasicWindow]
PreviewEnabled=true
SysTrayEnabled=false
geometry=AdnQywADAAAAAAAKAAAAHgAAA40AAAJ1AAAACgAAAB4AAAONAAACdQAAAAAAAAAABQAAAAAKAAAAHgAAA40AAAJ1
""", encoding="utf-8")
    (profile / "basic.ini").write_text("""[General]
Name=Blank
[Video]
BaseCX=1280
BaseCY=720
OutputCX=1280
OutputCY=720
FPSType=0
FPSCommon=30
[Audio]
SampleRate=48000
ChannelSetup=Stereo
""", encoding="utf-8")
    scene = dict(name="Blank", id="scene", versioned_id="scene", settings=dict(items=[]))
    path.write_text(json.dumps(dict(name="Blank", current_scene="Blank", current_program_scene="Blank",
                                    scene_order=[dict(name="Blank")], sources=[scene], groups=[],
                                    current_transition="Fade", transitions=[])), encoding="utf-8")
    return path


def verify_blank(path):
    data = json.loads(path.read_bytes())
    source, = data["sources"]
    if (source["id"] != "scene" or source["settings"].get("items") or data["groups"]
            or data["current_scene"] != "Blank" or source["prev_ver"] != 503447555
            or any(key.startswith(("DesktopAudioDevice", "AuxAudioDevice")) for key in data)):
        raise RuntimeError("OBS did not preserve the blank project")


def trial(index, app, exe, root, config, smoke):
    if app == "obs":
        scene = blank_profile(config)
        args = ["--collection", "Blank", "--profile", "Blank", "--disable-shutdown-check",
                "--disable-updater", "--disable-missing-files-check", "--only-bundled-plugins"]
        if WINDOWS:
            args.append("--portable")
    else:
        args = ["--benchmark"]
    log = root / f"{index}.log"
    counters, _ = platform_counters()
    with log.open("wb") as out:
        process = subprocess.Popen([exe, *args], cwd=exe.parent, stdout=out, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL)
    try:
        for _ in range(100):
            time.sleep(0.5)
            size = counters.window(process.pid)
            if process.poll() is not None:
                text = log.read_text(errors="replace").lower()
                hints = [k for k in ("opengl", "wgl", "glutin", "egl", "panic", "font", "unsupported") if k in text]
                raise RuntimeError(f"{app} exited {process.returncode}, markers={hints}")
            if app == "obs":
                ready = any("Loaded scenes:" in file.read_text(encoding="utf-8", errors="replace")
                            for file in (config / "logs").glob("*.txt"))
            else:
                ready = b"RUSTSTUDIO_FIRST_FRAME" in log.read_bytes()
            if ready and size and min(size) >= 400:
                break
        else:
            raise RuntimeError(f"{app} not ready, marker={ready} window={size}")
        row = measure(process.pid, 3, 5) if smoke else measure(process.pid)
        if WINDOWS:
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"if (!(Get-Process -Id {process.pid}).CloseMainWindow()) {{exit 1}}"], check=True)
        else:
            process.send_signal(signal.SIGINT if app == "obs" else signal.SIGTERM)
        status = process.wait(timeout=30)
        if status != (0 if WINDOWS or app == "obs" else -signal.SIGTERM):
            raise RuntimeError(f"unexpected {app} shutdown {status}")
        if app == "obs":
            verify_blank(scene)
            config.rename(config.with_name(f"bench-finished-{index}"))
        return dict(index=index, app=app, **row)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def main():
    if (os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted"
            or sys.platform not in ("win32", "darwin")):
        raise ValueError("requires disposable native GitHub worker")
    root = Path(tempfile.mkdtemp(dir=os.environ["RUNNER_TEMP"]))
    lite = Path("target/release", "desktop.exe" if WINDOWS else "desktop").resolve(strict=True)
    folder = Path(os.environ["LOCALAPPDATA"]) if WINDOWS else Path.home() / "Library/Application Support"
    if (folder / "RustStudio/lite.json").exists():
        raise RuntimeError("existing preferences")
    print("::notice::Host " + json.dumps(dict(system=platform.system(), release=platform.release(),
          machine=platform.machine(), version=platform.version(), binary=sha256(lite.read_bytes()).hexdigest())))
    obs, config = install(root, "30.2.3")
    binaries = {"obs": obs, "lite": lite}
    if sys.argv[1] != "paired" or platform.machine() != "arm64":
        raise RuntimeError("expected paired arm64 trial")
    if "arm64" not in subprocess.check_output(["lipo", "-archs", obs], text=True).split():
        raise RuntimeError("missing Apple Silicon OBS slice")
    os.environ.pop("LITE_IDLE_INNER", None)
    smoke = [trial(i, app, binaries[app], root, config, True)
             for i, app in enumerate(("lite", "obs"))]
    matched = calibrate(*smoke)
    print("::notice::Calibration " + json.dumps(matched), flush=True)
    os.environ["LITE_IDLE_INNER"] = matched["LITE_IDLE_INNER"]
    trials = []
    order = ["lite", "obs", "obs", "lite", "lite", "obs"]
    for i, app in enumerate(order, start=2):
        row = trial(i, app, binaries[app], root, config, False)
        trials.append(row)
        report = json.dumps(row, separators=(",", ":"))
        if len(report) > 4000:
            raise RuntimeError("oversize sample report")
        print("::notice::Idle " + report, flush=True)
    print("::notice::Medians " + json.dumps(summarize(trials)), flush=True)



if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"::error::{type(exc).__name__} {exc}")
        raise
