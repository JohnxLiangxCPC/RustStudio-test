"""Inventory declared licenses for Lite packaging and native benchmark dependency graphs."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
PROFILES = {
    "Debian": ("x86_64-unknown-linux-gnu", "linux-recording"),
    "Windows": ("x86_64-pc-windows-gnu", None),
    "macOS": ("aarch64-apple-darwin", "macos-recording"),
}
BENCHMARK_TARGETS = {
    "Windows": "x86_64-pc-windows-msvc",
    "macOS": "x86_64-apple-darwin",
}
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"


def locked_sources(packages, workspace):
    sources = {}
    for package in packages:
        key = package["name"], package["version"]
        if key in sources:
            raise ValueError(f"ambiguous package identity {key}")
        source = package.get("source")
        if source is None and key not in workspace:
            raise ValueError(f"review path dependency outside workspace {key}")
        sources[key] = source
    return sources


def parse_tree(output, sources):
    """Match by version as well as name. Never publish a checkout path."""
    result = {}
    for line in output.splitlines():
        row = re.fullmatch(r"([\w-]+) v([0-9A-Za-z.+-]+)(?: \((.*)\))?\|([^|]*)", line.removesuffix(" (*)"))
        if not row:
            raise ValueError("unrecognized Cargo tree row")
        name, version, origin, license_text = row.groups()
        key = name, version
        if key not in sources:
            raise ValueError(f"package missing from lockfile {key}")
        if sources[key] is None:
            continue
        if sources[key] != REGISTRY or origin not in (None, "proc-macro"):
            raise ValueError(f"review non-registry dependency {key}")
        if not license_text.strip() or "`" in license_text:
            raise ValueError(f"review missing or unsupported license declaration {key}")
        if result.setdefault(key, license_text) != license_text:
            raise ValueError(f"conflicting license declarations {key}")
    if not result:
        raise ValueError("empty external dependency graph")
    return result


def tree(target, feature, edges, sources, *, all_features=False):
    args = ["cargo", "tree", "--locked", "--offline", "--color", "never", "-p", "desktop",
            "--target", target, "--edges", edges, "--prefix", "none", "--format", "{p}|{l}"]
    if all_features:
        args.append("--all-features")
    elif feature:
        args.extend(["--features", feature])
    return parse_tree(subprocess.check_output(args, cwd=ROOT, text=True), sources)


def benchmark_delta(graphs, benchmarks):
    """Keep test-only targets separate from the installable product inventory."""
    lines = ["", "## 原生待機測試與封裝組態的差異", "",
             "從 desktop 啟用全部功能，按測試目標重新解析。以下只列名稱、版本或用途不同的依賴。"
             "授權宣告相同不代表編譯功能或系統執行階段相同。"]
    for platform, target in BENCHMARK_TARGETS.items():
        normal, full = benchmarks[platform]
        if not normal.items() <= full.items():
            raise ValueError(f"inconsistent benchmark graph for {platform}")
        packaged, packages = graphs[platform]
        lines.extend(["", f"### {platform} · `{target}`", "",
                      f"一般 {len(normal)} 項，僅建置 {len(full) - len(normal)} 項。"
                      f"對照封裝目標 `{PROFILES[platform][0]}`。", ""])
        changes = []
        for key in sorted(packages.keys() | full.keys()):
            if key in packages and key in full and packages[key] != full[key]:
                raise ValueError(f"conflicting benchmark license for {key}")
            before = "一般" if key in packaged else "僅建置" if key in packages else "無"
            after = "一般" if key in normal else "僅建置" if key in full else "無"
            if before != after:
                license_text = full.get(key) or packages[key]
                changes.append(f"| `{key[0]}` | {key[1]} | `{license_text}` | {before} | {after} |")
        if changes:
            lines.extend(["| 套件 | 版本 | 授權宣告 | 封裝 | 待機測試 |", "| --- | --- | --- | --- | --- |", *changes])
        else:
            lines.append("套件名稱、版本、用途與授權宣告均相同。")
    return "\n".join(lines) + "\n"


def render(graphs):
    licenses = {}
    lines = ["# Lite 的 Rust 套件與授權宣告", "",
             "由 [cargo_inventory.py](../../packaging/cargo_inventory.py) 依 Cargo.lock 產生。"
             "重建步驟與範圍見[封裝說明](../../packaging/README.md#rust-套件授權盤點)。", "",
             "| 平台 | 目標 | 額外功能 | 一般 | 僅建置 |", "| --- | --- | --- | ---: | ---: |"]
    for platform, (target, feature) in PROFILES.items():
        normal, full = graphs[platform]
        if not normal.items() <= full.items():
            raise ValueError(f"inconsistent build graph for {platform}")
        for key, value in full.items():
            if licenses.setdefault(key, value) != value:
                raise ValueError(f"conflicting target licenses {key}")
        lines.append(f"| {platform} | `{target}` | {feature or '無'} | {len(normal)} | {len(full)-len(normal)} |")
    lines.extend(["", f"共 {len(licenses)} 組外部套件名稱與版本。一般依賴優先列入「一般」。"
                  "「僅建置」包含只透過建置腳本或程序巨集引入的套件。空白表示該目標未引入。"
                  "保留套件宣告的原文，未判定最終二進位的散布條款。", "",
                  "| 套件 | 版本 | 授權宣告 | Debian | Windows | macOS |",
                  "| --- | --- | --- | --- | --- | --- |"])
    for key, value in sorted(licenses.items()):
        columns = []
        for platform in PROFILES:
            normal, full = graphs[platform]
            columns.append("一般" if key in normal else "僅建置" if key in full else "")
        lines.append(f"| `{key[0]}` | {key[1]} | `{value}` | " + " | ".join(columns) + " |")
    return "\n".join(lines) + "\n"


def locked_graphs(*, benchmarks=False, profile=None):
    metadata = json.loads(subprocess.check_output(
        ["cargo", "metadata", "--locked", "--offline", "--no-deps", "--format-version=1"], cwd=ROOT))
    workspace = {(p["name"], p["version"]) for p in metadata["packages"] if p["id"] in metadata["workspace_members"]}
    lock = tomllib.loads((ROOT / "Cargo.lock").read_text(encoding="utf-8"))
    sources = locked_sources(lock["package"], workspace)
    checksums = {(p["name"], p["version"]): p["checksum"] for p in lock["package"] if p.get("source") == REGISTRY}

    def graph(target, feature=None, *, all_features=False):
        return tuple(tree(target, feature, edges, sources, all_features=all_features)
                     for edges in ("normal,no-proc-macro", "normal,build"))

    profiles = PROFILES if profile is None else {profile: PROFILES[profile]}
    graphs = {platform: graph(*args) for platform, args in profiles.items()}
    tests = {platform: graph(target, all_features=True)
             for platform, target in BENCHMARK_TARGETS.items()} if benchmarks else {}
    return graphs, checksums, tests


def inventory():
    graphs, _, benchmarks = locked_graphs(benchmarks=True)
    return render(graphs) + benchmark_delta(graphs, benchmarks)



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", type=Path, help="compare the resolved inventory with a saved Markdown file")
    args = parser.parse_args()
    try:
        report = inventory()
        if args.check:
            if args.check.read_text(encoding="utf-8") != report:
                parser.exit(1, "Cargo dependency inventory differs from the saved report\n")
        else:
            sys.stdout.buffer.write(report.encode("utf-8"))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
