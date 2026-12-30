"""Exercise a locally built GNU Lite payload on a disposable Windows runner."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid
import xml.etree.ElementTree as ET

import installed_size


NAME = "RustStudio Lite"
KEY = r"Software\RustStudio\Lite"
FILES = ("RustStudio.exe", "FONT-NOTICES.txt", "CARGO-NOTICES.txt")
HERE = Path(__file__).resolve().parent
NS = "http://schemas.microsoft.com/wix/2006/wi"


def check_directories(product):
    # ICE64 asks for cleanup of every profile directory, including the shared
    # LocalAppData/Programs. Only Lite owns its child, matching msi_checks.py.
    directories = product.findall(".//{*}Directory")
    parents = {child: parent for parent in directories for child in parent.findall("{*}Directory")}
    layout = {(node.get("Id"), parents[node].get("Id") if node in parents else None,
               node.get("Name")) for node in directories}
    expected = {("TARGETDIR", None, "SourceDir"), ("LocalAppDataFolder", "TARGETDIR", None),
                ("ProgramMenuFolder", "TARGETDIR", None),
                ("UserPrograms", "LocalAppDataFolder", "Programs"),
                ("INSTALLFOLDER", "UserPrograms", NAME)}
    if (layout != expected or len(directories) != len(expected)
            or product.findall(".//{*}RemoveFile") or product.findall(".//{*}DirectoryRef")):
        raise ValueError("Review the per-user directory layout")
    removals = product.findall(".//{*}RemoveFolder")
    own = product.findall(".//{*}Directory[@Id='INSTALLFOLDER']/{*}Component/{*}RemoveFolder")
    if (len(removals) != 1 or removals != own
            or removals[0].attrib != {"Id": "RemoveLiteFolder", "On": "uninstall"}):
        raise ValueError("Remove only the empty Lite directory")


def template():
    """Translate the wixl sequence into WiX 3's single scheduling instruction."""
    root = ET.parse(HERE / "lite.wxs").getroot()
    product, = root.findall(f"{{{NS}}}Product")
    check_directories(product)
    sequence, = product.findall(f"{{{NS}}}InstallExecuteSequence")
    removal, = sequence
    upgrade, = product.findall(f"{{{NS}}}MajorUpgrade")
    if (removal.tag != f"{{{NS}}}RemoveExistingProducts"
            or removal.attrib != {"After": "InstallInitialize"} or "Schedule" in upgrade.attrib
            or sequence.attrib or (removal.text or "").strip()):
        raise ValueError("Review the MSI removal schedule")
    product.remove(sequence)
    upgrade.set("Schedule", "afterInstallInitialize")
    ET.register_namespace("", NS)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def make_installer(work, program, notices, version):
    wix = Path(os.environ["WIX"]) / "bin"
    for source, filename in zip((program, HERE.parent / FILES[1], notices), FILES):
        shutil.copyfile(source, work / filename)
    (work / "trial.wxs").write_bytes(template())
    # Keep the trial's product and upgrade identities out of the release family.
    product = str(uuid.uuid4()).upper()
    subprocess.run([wix / "candle.exe", "-nologo", "-arch", "x64", f"-dVersion={version}",
                    f"-dProductCode={product}", f"-dUpgradeCode={uuid.uuid4()}",
                    "trial.wxs"], cwd=work, check=True)
    subprocess.run([wix / "light.exe", "-nologo", "-sice:ICE64", "-out", "trial.msi", "trial.wixobj"],
                   cwd=work, check=True)
    return work / "trial.msi", "{" + product + "}"


def registry():
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as key:
            return dict(winreg.EnumValue(key, i)[:2] for i in range(winreg.QueryInfoKey(key)[1]))
    except FileNotFoundError:
        return {}


def verify_program(work, folder, shortcut, version):
    expected = dict(Version=version, Shortcut=1, FontNotices=1, CargoNotices=1)
    if registry() != expected or not shortcut.is_file() or not shortcut.stat().st_size:
        raise ValueError("Unexpected installed Lite registry values or shortcut")
    for filename in FILES:
        path = folder / filename
        if path.is_symlink() or path.read_bytes() != (work / filename).read_bytes():
            raise ValueError(f"Changed installed payload {filename}")
    # Prevent the build tools on PATH from satisfying missing runtime imports.
    system = Path(os.environ["SystemRoot"])
    env = dict(os.environ, PATH=os.pathsep.join(map(str, (system / "System32", system))))
    result = subprocess.run([folder / FILES[0], "--version"], cwd=folder, env=env,
                            capture_output=True, check=True, timeout=10, text=True)
    expected = f"RustStudio Lite {version} (windows x86_64) recording=enabled\n"
    if result.stdout != expected or result.stderr:
        raise ValueError("The installed program did not report the expected recording build")
    return result.stdout.rstrip()


def transaction(msi, folder, shortcut, settings, version, product, *, with_user_data=True):
    if any(os.path.lexists(path) for path in (folder, shortcut, settings)) or registry():
        raise FileExistsError("Expected an unused Lite profile and installation directory")
    if installed_size.cached_package(product) is not None:
        raise FileExistsError("Product already registered")
    shared_existed = folder.parent.is_dir()
    args = [msi, "/qn", "/norestart"]
    subprocess.run(["msiexec.exe", "/i", *args], check=True, timeout=120)
    marker = folder / "使用者資料.txt"
    try:
        report = verify_program(msi.parent, folder, shortcut, version)
        if settings.exists():
            raise ValueError("Version query created preferences")
        cache = installed_size.cached_package(product)
        payload = {name: folder / name for name in FILES}
        footprint = installed_size.measure(msi, payload, shortcut, cache)
        if with_user_data:
            with marker.open("xb") as stream:
                stream.write(b"preserve")
    finally:
        subprocess.run(["msiexec.exe", "/x", *args], check=True, timeout=120)
    installed_size.check_removed(product, cache)
    if registry() or any(os.path.lexists(p) for p in (shortcut, settings, *(folder / n for n in FILES))):
        raise ValueError("Uninstallation left managed files or registration")
    if with_user_data:
        if marker.read_bytes() != b"preserve":
            raise ValueError("Uninstallation modified user data")
        marker.unlink()
        folder.rmdir()
    elif os.path.lexists(folder):
        raise ValueError("Expected removal of the empty Lite directory")
    if shared_existed and not folder.parent.is_dir():
        raise ValueError("Uninstallation removed a pre-existing Programs directory")
    return report, footprint


def cycles(msi, folder, shortcut, settings, version, product):
    # A fresh Windows profile may have no Programs directory. MSI can remove
    # that empty parent when it created it, but must keep an existing one.
    shared = folder.parent
    before = shared.is_dir()
    args = msi, folder, shortcut, settings, version, product
    report, first = transaction(*args, with_user_data=False)
    footprints = [first]
    after = shared.is_dir()
    shared.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=shared) as sibling:
        unrelated = Path(sibling) / "other.txt"
        unrelated.write_bytes(b"unrelated")
        for keep_user_file in (True, False):
            _, footprint = transaction(*args, with_user_data=keep_user_file)
            footprints.append(footprint)
            if unrelated.read_bytes() != b"unrelated":
                raise ValueError("Uninstallation changed an unrelated program")
    return dict(report=report, parent_before=before, parent_after_first_removal=after,
                installed_bytes=footprints, cache_removed=True,
                user_data_preserved=True, empty_lite_removed=True, sibling_preserved=True)


def trial(program, notices, version):
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise ValueError("Use a disposable GitHub-hosted Windows runner")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or not notices.stat().st_size:
        raise ValueError("Expected a numeric version and a nonempty notices file")
    local = Path(os.environ["LOCALAPPDATA"])
    menu = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs"
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        msi, product = make_installer(work, program, notices, version)
        paths = (local / "Programs" / NAME, menu / (NAME + ".lnk"), local / "RustStudio/lite.json")
        result = cycles(msi, *paths, version, product)
        staged = work / FILES[0]
        cargo = work / FILES[2]
        return dict(**result, msi_bytes=msi.stat().st_size, program_bytes=staged.stat().st_size,
                    program_sha256=hashlib.sha256(staged.read_bytes()).hexdigest(),
                    notices_bytes=cargo.stat().st_size,
                    notices_sha256=hashlib.sha256(cargo.read_bytes()).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path)
    parser.add_argument("notices", type=Path)
    parser.add_argument("version")
    args = parser.parse_args()
    print(json.dumps(trial(args.program, args.notices, args.version)))
