"""Offline license evidence from the exact crates used by Lite packaging."""

from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tarfile
import tomllib
from urllib.parse import urlsplit

LEGAL = re.compile(r"(?:licen[cs]es?|copying|copyright|notices?|authors|patents?|unlicense|thirdpartynotices)"
                   r"(?:[-_.].*)?", re.I)


@dataclass
class Evidence:
    checksum: str
    license: str
    repository: str
    revision: str | None
    documents: dict[str, bytes]


def archives():
    home = Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo")
    return list((home / "registry/cache").glob("index.crates.io-*"))


def locked_bytes(caches, key, checksum):
    """Do not trust a modified unpacked source tree or cross-registry matches."""
    name, version = key
    if (not re.fullmatch(r"[A-Za-z0-9_-]+", name) or not re.fullmatch(r"[0-9A-Za-z.+-]+", version)
            or not re.fullmatch(r"[0-9a-f]{64}", checksum)):
        raise ValueError(f"invalid lockfile identity {key}")
    for cache in caches:
        path = cache / f"{name}-{version}.crate"
        if not path.is_file():
            continue
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != checksum:
            raise ValueError(f"archive checksum mismatch for {key}")
        return data
    raise ValueError(f"missing archive for {key}, run cargo fetch --locked")


def legal_file(path):
    # Source code implementing NSCopying is not a copyright statement.
    return not path.lower().endswith(".rs") and LEGAL.fullmatch(path.split("/")[-1]) is not None


def inspect_crate(data, key, checksum, declared):
    """Read text members in memory. Never extract an archive into the build tree."""
    root = "-".join(key)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            base, _, path = member.name.partition("/")
            if (base != root or not path or "\\" in path or any(part in ("", ".", "..") for part in path.split("/"))
                    or not member.isfile()):
                raise ValueError(f"invalid archive member for {key}")
            if path not in ("Cargo.toml", ".cargo_vcs_info.json") and not legal_file(path):
                continue
            if path in files or not 0 < member.size <= 2**20:
                raise ValueError(f"duplicate or invalid evidence for {key}")
            text = archive.extractfile(member).read()
            if not text.decode("utf-8").strip() or b"\0" in text:
                raise ValueError(f"invalid text in {key}")
            files[path] = text
    if "Cargo.toml" not in files:
        raise ValueError(f"missing manifest for {key}")
    package = tomllib.loads(files.pop("Cargo.toml").decode())["package"]
    if (package["name"], package["version"]) != key or package.get("license") != declared:
        raise ValueError(f"manifest disagrees with Cargo tree for {key}")
    git = json.loads(files.pop(".cargo_vcs_info.json", b"{}")).get("git", {})
    revision = git.get("sha1")
    if revision and not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError(f"invalid VCS revision for {key}")
    return Evidence(checksum, declared, package.get("repository", ""),
                    None if git.get("dirty") else revision, dict(sorted(files.items())))


def load_evidence(graphs, checksums, caches):
    declarations = {}
    for name, (normal, full) in graphs.items():
        if not normal.items() <= full.items():
            raise ValueError(f"invalid graph for {name}")
        for key, value in full.items():
            if declarations.setdefault(key, value) != value:
                raise ValueError(f"conflicting license declarations {key}")
    result = {}
    for key, value in sorted(declarations.items()):
        checksum = checksums[key]
        result[key] = inspect_crate(locked_bytes(caches, key, checksum), key, checksum, value)
    return result

SUPPLEMENTS = Path(__file__).resolve().parent / "upstream-licenses"


def repository_name(url):
    # Used only to match the checked-in source manifest. No network access.
    parsed = urlsplit(url)
    if parsed.scheme not in ("https", "http") or parsed.netloc != "github.com":
        raise ValueError("review non-GitHub repository for missing root license")
    match = re.fullmatch(r"/([A-Za-z0-9_-]+/[A-Za-z0-9_-]+)(?:/tree/main/crates/[A-Za-z0-9_-]+)?/?", parsed.path)
    if not match or parsed.query or parsed.fragment:
        raise ValueError("invalid repository for missing root license")
    return match[1]


def upstream_files(directory, key, item, manifest):
    """Never infer license text from another package or a different revision."""
    if any("/" not in p for p in item.documents):
        return "archive", {}
    repo = repository_name(item.repository)
    record = manifest.get(item.revision)
    if not record or record["repo"] != repo or list(key) not in record["packages"]:
        raise ValueError(f"review missing root license at this revision for {key}")
    status = record["status"]
    if status not in ("text", "guidance", "missing") or bool(record["files"]) == (status == "missing"):
        raise ValueError(f"inconsistent upstream document status for {key}")
    result = {}
    for name, blob in sorted(record["files"].items()):
        if not re.fullmatch(r"(?:LICENSES/)?[A-Za-z][A-Za-z0-9_.-]*", name):
            raise ValueError(f"invalid upstream document path for {key}")
        body = (directory / repo / name).read_bytes()
        header = f"blob {len(body)}\0".encode()
        if (hashlib.sha1(header + body, usedforsecurity=False).hexdigest() != blob
                or not body.decode().strip() or b"\0" in body):
            raise ValueError(f"upstream license bytes changed for {key}")
        result[name] = body
    return status, result


def reconcile(evidence, directory=SUPPLEMENTS, *, complete=True):
    manifest = json.loads((directory / "sources.json").read_bytes())
    reviewed = {}
    for key, item in evidence.items():
        reviewed[key] = upstream_files(directory, key, item, manifest)
    if complete:
        expected = [(rev, tuple(pkg)) for rev, row in manifest.items() for pkg in row["packages"]]
        actual = [(evidence[k].revision, k) for k, (status, _) in reviewed.items() if status != "archive"]
        if sorted(expected) != sorted(actual):
            raise ValueError("stale or duplicated upstream evidence")
    return reviewed
