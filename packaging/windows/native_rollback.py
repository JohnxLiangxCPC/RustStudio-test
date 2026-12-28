"""Exercise the Lite MSI transaction with inert files on a disposable Windows runner."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid


NAME = "RustStudio Rollback Trial"
KEY = r"Software\RustStudio\RollbackTrial"
UPGRADE = uuid.UUID("328698a1-ccf4-4f0b-962e-6a0c6b977465")
FILES = ("RustStudio.exe", "FONT-NOTICES.txt", "CARGO-NOTICES.txt")
OLD, NEW = "0.1.0", "0.1.1"


def code(name):
    return str(uuid.uuid5(UPGRADE, name)).upper()


def payload(name, version):
    # Plain text only, including the executable placeholder. Never launch it.
    return f"Test fixture {name} for {version}\n".encode()


def template():
    source = Path(__file__).with_name("lite.wxs").read_text(encoding="utf-8")
    source = source.replace("RustStudio Lite", NAME).replace(r"Software\RustStudio\Lite", KEY)
    return re.sub(r'Guid="([A-F0-9-]{36})"', lambda m: f'Guid="{code(m[1])}"', source)


def build(output):
    output = output.resolve()
    output.mkdir()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "lite.wxs").write_text(template(), encoding="utf-8")
        for name, version in (("old", OLD), ("new", NEW), ("interrupt", NEW)):
            for filename in FILES:
                (work / filename).write_bytes(payload(filename, version))
            msi = output / (name + ".msi")
            subprocess.run(["wixl", "-a", "x64", "-D", f"Version={version}", "-D",
                            f"ProductCode={code(version)}", "-D", f"UpgradeCode={str(UPGRADE).upper()}",
                            "-o", msi, "lite.wxs"], cwd=work, check=True)
            if name == "interrupt":
                interrupt(msi)


def interrupt(msi):
    text = subprocess.check_output(["msiinfo", "export", msi, "InstallExecuteSequence"], text=True)
    order = {action: int(sequence) for action, _, sequence in
             (line.split("\t") for line in text.splitlines()[3:])}
    position = order["InstallFinalize"] - 1
    if not order["RemoveExistingProducts"] < order["InstallFiles"] < position or position in order.values():
        raise ValueError("Unexpected MSI transaction order")
    subprocess.run(["msibuild", msi, "-q",
                    "INSERT INTO `CustomAction` (`Action`, `Type`, `Target`) "
                    "VALUES ('LiteTrialError', 19, 'Deliberate Lite upgrade interruption')",
                    "INSERT INTO `InstallExecuteSequence` (`Action`, `Sequence`) "
                    f"VALUES ('LiteTrialError', {position})"], check=True)


def verify_failure(status, log):
    removed = re.findall(r"^Action ended .*?: RemoveExistingProducts\. Return value 1\.", log, re.M)
    errors = re.findall(r"^Action start .*?: LiteTrialError\.", log, re.M)
    # The nested uninstall can finish InstallFinalize before RemoveExistingProducts
    # returns to the outer transaction. Only the outer install must not finalize.
    complete = ": InstallFinalize. Return value 1."
    after_removal = log.partition(removed[0])[2] if removed else ""
    if (status != 1603 or len(removed) != 1 or len(errors) != 1 or errors[0] not in after_removal
            or code(OLD) not in log or "WIX_UPGRADE_DETECTED" not in log or complete in after_removal):
        raise ValueError(f"Unexpected interruption log. Status {status}, removals {len(removed)}, "
                         f"errors {len(errors)}, finalized after removal {complete in after_removal}, "
                         f"prior product {code(OLD) in log}, "
                         f"upgrade property {'WIX_UPGRADE_DETECTED' in log}")


def trial(directory):
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise ValueError("Use a disposable GitHub-hosted Windows runner")
    import winreg

    folder = Path(os.environ["LOCALAPPDATA"]) / "Programs" / NAME
    shortcut = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs" / (NAME + ".lnk")
    sentinel = folder / "recording.txt"

    def verify(version):
        values = {}
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as key:
                for index in range(winreg.QueryInfoKey(key)[1]):
                    name, value, _ = winreg.EnumValue(key, index)
                    values[name] = value
        except FileNotFoundError:
            pass
        expected = dict(Version=version, Shortcut=1, FontNotices=1, CargoNotices=1) if version else {}
        if values != expected or shortcut.is_file() != bool(version):
            mismatch = [k for k in set(values) | set(expected) if values.get(k) != expected.get(k)]
            raise ValueError(f"Expected version {version}, differing registry fields {sorted(mismatch)}, "
                             f"shortcut present {shortcut.is_file()}")
        for filename in FILES:
            path = folder / filename
            if path.exists() != bool(version) or (version and path.read_bytes() != payload(filename, version)):
                raise ValueError(f"Unexpected {filename} for {version}")

    def install(name, remove=False):
        log = directory / ("remove.log" if remove else name + ".log")
        result = subprocess.run(["msiexec.exe", "/x" if remove else "/i", directory / (name + ".msi"),
                                 "/qn", "/norestart", "/l*v", log], timeout=120)
        if name == "interrupt":
            data = log.read_bytes()
            verify_failure(result.returncode, data.decode("utf-16" if data.startswith(b"\xff\xfe") else "cp1252",
                                                          errors="replace"))
        else:
            if result.returncode:
                raise ValueError(f"MSI {name} removal={remove} returned {result.returncode}")

    if folder.exists() or shortcut.exists():
        raise FileExistsError("Pre-existing trial installation")
    verify(None)
    install("old")
    verify(OLD)
    print("Fresh installation verified")
    with sentinel.open("xb") as marker:
        marker.write(b"user data")
    for name, version, remove in (("interrupt", OLD, False), ("new", NEW, False), ("new", None, True)):
        install(name, remove)
        verify(version)
        if sentinel.read_bytes() != b"user data":
            raise ValueError("User data changed")
        print("Verified", "removal" if remove else name, "and user data")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("build", "trial"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        (build if args.mode == "build" else trial)(args.directory.resolve())
    except Exception as error:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            import traceback
            location = traceback.extract_tb(error.__traceback__)[-1]
            detail = str(error) if isinstance(error, ValueError) else type(error).__name__
            print(f"::error::{location.name} line {location.lineno} - {detail}")
        raise
