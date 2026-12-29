"""Inventory the system GnuTLS candidate on Debian 13 amd64 without a network call."""

import ctypes as c
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess


LIB = Path("/usr/lib/x86_64-linux-gnu")
SONAME = "libgnutls.so.30"
PACKAGE = "libgnutls30t64:amd64"


def run(*args):
    return subprocess.check_output(args, text=True, env={**os.environ, "LC_ALL": "C"}).strip()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def package(name):
    fmt = "\t".join("${%s}" % x for x in (
        "db:Status-Status", "binary:Package", "Version", "source:Package", "source:Version"))
    status, actual, version, source, revision = run("dpkg-query", "-W", "-f=" + fmt, name).split("\t")
    if status != "installed" or actual != name or not all([version, source, revision]):
        raise ValueError(f"missing package metadata for {name}")
    notice = Path("/usr/share/doc") / name.split(":")[0] / "copyright"
    return dict(version=version, source=source, source_version=revision,
                copyright=str(notice), copyright_sha256=digest(notice))


def locate(name):
    if not re.fullmatch(r"[a-zA-Z0-9_+-][a-zA-Z0-9_.+-]*", name):
        raise ValueError("invalid ELF library name")
    path = (LIB / name).resolve(strict=True)
    if path.parent != LIB:
        raise ValueError(f"unexpected library path for {name}")
    owner, filename = run("dpkg-query", "-S", path).split(": ")
    if filename != str(path) or not owner.endswith(":amd64"):
        raise ValueError(f"unknown library owner for {name}")
    return path, owner


def probe(path):
    lib = c.CDLL(str(path))
    lib.gnutls_check_version.argtypes = [c.c_char_p]
    lib.gnutls_check_version.restype = c.c_char_p
    credentials = c.c_void_p()
    lib.gnutls_certificate_allocate_credentials.argtypes = [c.POINTER(c.c_void_p)]
    lib.gnutls_certificate_set_x509_system_trust.argtypes = [c.c_void_p]
    lib.gnutls_certificate_free_credentials.argtypes = [c.c_void_p]
    lib.gnutls_certificate_free_credentials.restype = None
    if lib.gnutls_certificate_allocate_credentials(c.byref(credentials)) != 0:
        raise RuntimeError("could not allocate GnuTLS credentials")
    try:
        count = lib.gnutls_certificate_set_x509_system_trust(credentials)
        if count <= 0:
            raise RuntimeError(f"no system trust anchors loaded ({count})")
        return lib.gnutls_check_version(None).decode("ascii"), count
    finally:
        lib.gnutls_certificate_free_credentials(credentials)


def inventory():
    os_info = platform.freedesktop_os_release()
    if (os_info["ID"], os_info["VERSION_ID"], run("dpkg", "--print-architecture")) != (
            "debian", "13", "amd64"):
        raise ValueError("expected Debian 13 amd64")
    path, owner = locate(SONAME)
    if owner != PACKAGE:
        raise ValueError("unexpected TLS package")
    elf = run("readelf", "-d", path)
    names = sorted(re.findall(r"\(NEEDED\).*?\[([^\]]+)\]", elf))
    if re.findall(r"\(SONAME\).*?\[([^\]]+)\]", elf) != [SONAME] or not names:
        raise ValueError("unexpected ELF identity or empty dependency list")
    direct = {name: locate(name)[1] for name in names}
    packages = {name: package(name) for name in sorted({owner, "ca-certificates", *direct.values()})}
    version, count = probe(path)
    if packages[owner]["version"].split("-", 1)[0] != version:
        raise ValueError("GnuTLS package and library versions differ")
    return dict(os=os_info["PRETTY_NAME"], architecture="amd64", library=path.name,
                soname=SONAME, package=owner, sha256=digest(path), version=version,
                system_trust_loaded=count, direct=direct, packages=packages)


if __name__ == "__main__":
    print(json.dumps(inventory(), sort_keys=True))
