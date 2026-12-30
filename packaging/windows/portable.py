"""Build and verify an unsigned Windows x64 Lite ZIP without running the app."""
import hashlib
import os
from pathlib import Path
import tempfile
import zipfile

FILES = ("RustStudio.exe", "README.txt", "FONT-NOTICES.txt", "CARGO-NOTICES.txt")


def destination(output):
    if output.suffix.lower() != ".zip":
        raise ValueError("Choose a new .zip file")
    if output.is_symlink() or output.exists():
        raise FileExistsError(output)


def publish(output, files):
    destination(output)
    if set(files) != set(FILES) or not all(files.values()):
        raise ValueError("Expected the program, quick start and both notices")
    with tempfile.TemporaryDirectory(dir=output.parent) as name:
        archive = Path(name) / "Lite.zip"
        with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
            for filename in FILES:
                bundle.writestr(filename, files[filename])
        with zipfile.ZipFile(archive) as bundle:
            if bundle.namelist() != list(FILES) or any(bundle.read(f) != files[f] for f in FILES):
                raise ValueError("ZIP payload changed")
        result = dict(zip_bytes=archive.stat().st_size, sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                      exe_bytes=len(files[FILES[0]]), exe_sha256=hashlib.sha256(files[FILES[0]]).hexdigest())
        # A file created by another process while we compiled must survive.
        os.link(archive, output)
    return result
