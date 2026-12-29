"""Save the synthetic layers fixture on a fresh GitHub-hosted desktop only."""
from hashlib import sha256
import json
import os
import platform
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

HASHES = {
    ("30.2.3", "arm64"): "6714f8fcbc8dc1f6b92ac1da58e2c7570dc65fefb819d68536375711973be0fb",
    ("30.2.3", "win32"): "c5bf721258f6d8b2342ed39f04e65cdd3a07a9d1300654471d4be91d87fee65b",
    ("31.0.3", "win32"): "b7086a6b6162d5122eedf7773e96c723e455ad1a931b59d1097f020ee7ff145e",
    ("30.2.3", "darwin"): "656e7b06bf6060e6bee101e7917ca50701656fb6fe9788bceb3376f24595e9d3",
    ("31.0.3", "darwin"): "1a91c95a05b7cfde6573b5d7c10aa00ef8f7a961e60fb38dd3167ac577657977",
}
WINDOWS = sys.platform == "win32"
SEED = Path("tests/fixtures/obs-native/seed.json")


def install(root, version):
    suffix = "Windows.zip" if WINDOWS else "macOS-Intel.dmg"
    apple = sys.platform == "darwin" and platform.machine() == "arm64"
    if apple:
        suffix = "macOS-Apple.dmg"
    asset = f"OBS-Studio-{version}-{suffix}"
    url = f"https://github.com/obsproject/obs-studio/releases/download/{version}/{asset}"
    package = root / asset
    subprocess.run(["curl", "-fsSL", "--retry", "2", "-o", package, url], check=True)
    with package.open("rb") as stream:
        digest = sha256()
        for block in iter(lambda: stream.read(1048576), b""):
            digest.update(block)
    if digest.hexdigest() != HASHES[version, "arm64" if apple else sys.platform]:
        raise ValueError("unexpected OBS archive hash")
    print("::notice::Verified official archive SHA-256")
    if WINDOWS:
        subprocess.run(["tar", "-xf", package, "-C", root], check=True)
        exe, = root.glob("**/bin/64bit/obs64.exe")
        return exe, exe.parents[2] / "config/obs-studio"
    mount = root / "mount"
    subprocess.run(["hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", mount, package], check=True)
    try:
        subprocess.run(["ditto", mount / "OBS.app", root / "OBS.app"], check=True)
    finally:
        subprocess.run(["hdiutil", "detach", mount], check=True)
    return root / "OBS.app/Contents/MacOS/OBS", Path.home() / "Library/Application Support/obs-studio"


def prepare(config):
    config.mkdir(parents=True, exist_ok=False)
    profile = config / "basic/profiles/Prototype"
    profile.mkdir(parents=True)
    scene = config / "basic/scenes/Prototype.json"
    scene.parent.mkdir()
    scene.write_bytes(SEED.read_bytes())
    # OBS 31 migrates global.ini to user.ini on first launch.
    (config / "global.ini").write_text("""[General]
FirstRun=true
MacOSPermissionsDialogLastShown=10
EnableAutoUpdates=false
ConfirmOnExit=false

[Basic]
Profile=Prototype
ProfileDir=Prototype
SceneCollection=Prototype
SceneCollectionFile=Prototype
""", encoding="utf-8")
    (profile / "basic.ini").write_text("""[General]
Name=Prototype

[Video]
BaseCX=1280
BaseCY=720
OutputCX=1280
OutputCY=720
FPSType=0
FPSCommon=30
""", encoding="utf-8")
    return scene


def run(exe, config):
    args = ["--collection", "Prototype", "--profile", "Prototype", "--disable-shutdown-check",
            "--disable-updater", "--disable-missing-files-check"]
    if WINDOWS:
        args.append("--portable")
    proc = subprocess.Popen([exe, *args], cwd=exe.parent, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(90):
            time.sleep(1)
            log = "".join(p.read_text(encoding="utf-8", errors="replace") for p in (config / "logs").glob("*.txt"))
            if proc.poll() is not None or "Loaded scenes:" in log:
                break
        markers = ["OBS ", "video settings reset", "Failed to initialize video", "Loading up D3D11",
                   "OpenGL", "Startup complete", "Loaded scenes:", "Failed to create"]
        print("::notice::Startup markers " + str([m for m in markers if m in log]))
        if "Loaded scenes:" not in log or proc.poll() is not None:
            raise RuntimeError(f"OBS did not load the scene, status {proc.poll()}")
        time.sleep(3)
        if WINDOWS:
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"if (!(Get-Process -Id {proc.pid}).CloseMainWindow()) {{exit 1}}"], check=True)
        else:
            proc.send_signal(signal.SIGINT)
        if proc.wait(timeout=45) != 0:
            raise RuntimeError("abnormal OBS exit")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def verify(scene, version):
    raw = scene.read_bytes()
    obj = json.loads(raw)
    seed = json.loads(SEED.read_bytes())
    expected = sum(int(n) << shift for n, shift in zip(version.split("."), [24, 16, 0]))
    for key in ("sources", "groups"):
        def identities(data):
            return sorted((t["id"], t["uuid"], t["name"]) for t in data[key])
        if identities(obj) != identities(seed) or any(t["prev_ver"] != expected for t in obj[key]):
            raise ValueError("unexpected source identity or version")
    if obj["name"] != "Prototype" or any(k.startswith(("DesktopAudioDevice", "AuxAudioDevice")) for k in obj):
        raise ValueError("unexpected scene or device")
    if any(token in raw for token in (b":/", b":\\", b"/Users/", b"/home/", b"/private/", b"/Volumes/")):
        raise ValueError("unexpected path or URL")
    print(f"::notice::Verified saved collection {len(raw)} bytes, SHA-256 {sha256(raw).hexdigest()}")
    # Preserve formatting and exact byte identity for comparison via Checks.
    # Each Checks annotation is limited to 4096 bytes. Escape line breaks
    # as JSON string content so CRLF is preserved across platforms.
    text = raw.decode("utf-8")
    for offset in range(0, len(text), 2700):
        part = json.dumps(text[offset:offset + 2700], ensure_ascii=False)
        if len(part.encode("utf-8")) > 4000:
            raise ValueError("oversize synthetic report")
        print(f"::notice::Synthetic OBS offset {offset} " + part.replace("%", "%25"))
    Path("synthetic.json").write_bytes(raw)


def main(version):
    if (os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted"
            or (version, sys.platform) not in HASHES):
        raise ValueError("requires a fresh hosted worker and pinned OBS version")
    root = Path(tempfile.mkdtemp(dir=os.environ["RUNNER_TEMP"]))
    exe, config = install(root, version)
    scene = prepare(config)
    run(exe, config)
    verify(scene, version)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        print(f"::error::{type(exc).__name__} {exc}")
        raise
