"""Exercise dpkg's rollback of a file conflict in a disposable, unprivileged root."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

import build

NAME = build.NAME
OWNER = "ruststudio-test-notice-owner"
EXE = f"usr/bin/{NAME}"
ENTRY = f"usr/share/applications/{NAME}.desktop"
FONT = f"usr/share/doc/{NAME}/FONT-NOTICES.txt"
CARGO = f"usr/share/doc/{NAME}/CARGO-NOTICES.txt"
COPYRIGHT = f"usr/share/doc/{NAME}/copyright"
OLD = {EXE: b"old executable fixture", ENTRY: b"old launcher", FONT: b"old font notice"}
CONFLICT = {CARGO: b"another package owns this file"}
USER = {"home/test/.config/ruststudio/preferences": b"recording settings",
        "home/test/Videos/recording.mp4": b"existing recording"}


def fixture(work, name, version, files):
    """Build script-free inert packages. No external package is accepted."""
    tree = work / name
    (tree / "DEBIAN").mkdir(parents=True)
    (tree / "DEBIAN/control").write_text(
        f"Package: {name}\nVersion: {version}\nArchitecture: amd64\n"
        "Maintainer: RustStudio test <root@localhost>\nDescription: Inert test fixture\n")
    for path, data in files.items():
        target = tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for member in [tree, *tree.rglob("*")]:
        member.chmod(0o755 if member.is_dir() or member == tree / EXE else 0o644)
    archive = work / (name + ".deb")
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", tree, archive],
                   stdout=subprocess.DEVNULL, check=True)
    return archive


def validate(root, expected):
    payload = {str(path.relative_to(root)) for path in (root / "usr").rglob("*")
               if path.is_symlink() or not path.is_dir()}
    if payload != expected.keys():
        raise ValueError(f"unexpected installed files or leftover upgrade artifacts: {sorted(payload ^ expected.keys())}")
    files = {}
    for path, data in (USER | expected).items():
        target = root / path
        if target.is_symlink() or not target.is_file() or target.read_bytes() != data:
            raise ValueError(f"changed or missing data at {path}")
        if path not in expected:
            continue
        info = target.stat()
        if info.st_nlink != 1:
            raise ValueError(f"unexpected hard link at {path}")
        if (info.st_mode & 0o7777) != (0o755 if path == EXE else 0o644):
            raise ValueError(f"changed mode at {path}")
        files[path] = dict(logical=info.st_size, allocated=info.st_blocks * 512,
                           sha256=hashlib.sha256(data).hexdigest())
    return dict(files=files, file_bytes=sum(row["logical"] for row in files.values()),
                allocated_bytes=sum(row["allocated"] for row in files.values()))


def check_installed_size(payload, declared_kib):
    """Compare the full package with Debian's per-file and directory rounding."""
    dirs = {parent for name in payload["files"] for parent in Path(name).parents
            if parent != Path(".")}
    kib = len(dirs) + sum((row["logical"] + 1023) // 1024 for row in payload["files"].values())
    if declared_kib != kib:
        raise ValueError(f"Installed-Size {declared_kib} differs from full payload {kib} KiB")


def exercise(binary, version, epoch):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        root = work / "root"
        admin = root / "var/lib/dpkg"
        admin.mkdir(parents=True)
        (admin / "status").touch()
        for path, data in USER.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        baseline = fixture(work, NAME, "0~fixture", OLD)
        owner = fixture(work, OWNER, "1", CONFLICT)
        candidate = work / "candidate.deb"
        build.package(binary, version, candidate, epoch)
        contents = {EXE: binary.read_bytes(), ENTRY: (build.HERE / Path(ENTRY).name).read_bytes(),
                    FONT: build.NOTICES.read_bytes(), CARGO: build.cargo_notices()}
        contents[COPYRIGHT] = build.third_party_notices(contents[FONT], contents[CARGO])
        env = dict(PATH="/usr/sbin:/usr/bin:/sbin:/bin", HOME=str(work), LC_ALL="C")
        stages = []

        def apply(*args, conflict=False, minimal=False):
            # Minimal Debian images may drop /usr/share/doc by default.
            # Test the entire Lite payload, including the conflicting notice.
            filters = (["--path-exclude=/usr/share/doc/*", "--path-include=/usr/share/doc/*/copyright"]
                       if minimal else [f"--path-include=/usr/share/doc/{NAME}",
                                        f"--path-include=/usr/share/doc/{NAME}/*"])
            cmd = ["dpkg", f"--root={root}", f"--log={work}/dpkg.log",
                   "--force-not-root", "--no-triggers", *filters, *args]
            result = subprocess.run(cmd, env=env, text=True, capture_output=True)
            if conflict:
                if (result.returncode != 1 or "trying to overwrite" not in result.stderr
                        or CARGO not in result.stderr or OWNER not in result.stderr):
                    raise ValueError(f"expected a notice ownership conflict: {result.stderr}")
            elif result.returncode:
                raise ValueError(f"dpkg failed: {result.stderr}")

        def check(stage, expected, versions):
            data = subprocess.check_output(
                ["dpkg-query", f"--admindir={admin}", "--show",
                 "--showformat=${Package} ${Version} ${Status}\\n"], env=env, text=True)
            if sorted(data.splitlines()) != sorted(f"{k} {v} install ok installed" for k, v in versions.items()):
                raise ValueError(f"unexpected dpkg state after {stage}: {data}")
            measurements = validate(root, expected)
            stages.append(stage)
            return measurements

        apply("--install", baseline, owner)
        check("baseline", OLD | CONFLICT, {NAME: "0~fixture", OWNER: "1"})
        apply("--unpack", candidate, conflict=True)
        check("rollback", OLD | CONFLICT, {NAME: "0~fixture", OWNER: "1"})
        apply("--purge", OWNER)
        check("conflict_removed", OLD, {NAME: "0~fixture"})
        # No system libraries are installed in this root. Exercise file and
        # database transitions only, without launching the installed binary.
        apply("--force-depends", "--install", candidate)
        full = check("upgrade", contents, {NAME: version + "~prototype1"})
        declared_kib = int(subprocess.check_output(
            ["dpkg-query", f"--admindir={admin}", "--show", "--showformat=${Installed-Size}", NAME],
            env=env, text=True))
        check_installed_size(full, declared_kib)
        apply("--purge", NAME)
        check("purge", {}, {})
        apply("--force-depends", "--install", candidate, minimal=True)
        minimal = check("minimal", {key: contents[key] for key in (EXE, ENTRY, COPYRIGHT)},
                        {NAME: version + "~prototype1"})
        apply("--purge", NAME, minimal=True)
        check("minimal_purge", {}, {})
        return dict(version=version + "~prototype1", stages=stages, verified_files=len(contents),
                    full=full, minimal=minimal, installed_size_kib=declared_kib,
                    preserved_user_files=len(USER), dependencies_checked=False,
                    copyright_bytes=len(contents[COPYRIGHT]),
                    copyright_sha256=hashlib.sha256(contents[COPYRIGHT]).hexdigest(),
                    bytes=candidate.stat().st_size, sha256=hashlib.sha256(candidate.read_bytes()).hexdigest())


if __name__ == "__main__":
    binary, version = build.build()
    epoch = int(os.getenv("SOURCE_DATE_EPOCH") or subprocess.check_output(
        ["git", "log", "-1", "--format=%ct"], cwd=build.ROOT))
    with build.payload(binary) as program:
        print(json.dumps(exercise(program, version, epoch)))
