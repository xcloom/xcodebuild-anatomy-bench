#!/usr/bin/env python3
"""Shared Apple-only benchmark utilities for xcodebuild anatomy experiments (N1-N6).

All default paths and commands use only standard macOS/Xcode tools
(xcodebuild, xcrun, git, python3, swift, dwarfdump, otool, assetutil, codesign,
iostat, vm_stat, sysctl, pmset, ps). Optional XCLoom comparison columns stay
disabled unless --xcloom-bin is explicitly supplied.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import platform
import plistlib
import random
import re
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

TIMING_RE = re.compile(r"^(\w+) \((\d+) tasks?\) \| ([\d.]+) seconds$")
HEADER_RE = re.compile(r"^([A-Z][A-Za-z0-9]+) ")
TARGET_IN_LOG_RE = re.compile(r"\(in target '([^']+)' from project '([^']+)'\)")
SINGLE_TASK_NAMES = {
    "Ld", "Copy", "Touch", "Libtool", "Strip", "Lipo",
    "Validate", "Ditto", "Preprocess", "Analyze",
}
NON_TASK_PREFIXES = (
    "Build ", "Prepare ", "Resolve ", "Command ", "Cache ", "Writing ",
    "User ", "Showing ", "Computing ", "Fetching ", "Cloning ", "Resolved ",
    "Creating ", "Updating ", "Note ", "Run ", "Testing ", "Compute",
    "CreateBuild", "SendProject", "ClangStatCache ",
)
MODULE_TASKS = {"SwiftExplicitDependencyGeneratePcm", "PrecompileModule"}

COMMON_XCODEBUILD_SETTINGS = [
    "CODE_SIGNING_ALLOWED=NO",
    "ARCHS=arm64",
    "ONLY_ACTIVE_ARCH=YES",
]

TUNED_XCODEBUILD_EXTRA_SETTINGS = [
    "COMPILER_INDEX_STORE_ENABLE=NO",
    "ENABLE_DEBUG_DYLIB=NO",
]

DEFAULT_MAX_LOAD = 5.0
DEFAULT_IDLE_CPU_PCT = 5.0
DEFAULT_IDLE_SUSTAIN_S = 10.0

_HOST_PATH_USER_RE = re.compile(r"/" + "Users" + r"/[^/\s\"'\\]+")
_HOST_PATH_VOL_RE = re.compile(r"/" + "Volumes" + r"/[^/\s\"'\\]+")


def _runtime_redact_tokens() -> list[str]:
    """Return runtime host identifiers to scrub (hostname + BENCH_REDACT_TOKENS env), longest first."""
    tokens: set[str] = set()
    try:
        hn = socket.gethostname().strip()
        if hn and len(hn) >= 4 and hn.lower() not in ("localhost", "mac"):
            tokens.add(hn)
            short = hn.split(".")[0]
            if len(short) >= 4 and short.lower() not in ("localhost", "mac"):
                tokens.add(short)
    except Exception:
        pass
    extra = os.environ.get("BENCH_REDACT_TOKENS", "")
    for raw in extra.split(","):
        tok = raw.strip()
        if len(tok) >= 4:
            tokens.add(tok)
    return sorted(tokens, key=len, reverse=True)


def sanitize_host_paths(text: str) -> str:
    """Redact local macOS user/volume paths and runtime host/IP tokens from exported text."""
    out = _HOST_PATH_USER_RE.sub("/<redacted-user>", text)
    out = _HOST_PATH_VOL_RE.sub("/<redacted-volume>", out)
    for tok in _runtime_redact_tokens():
        if tok in out:
            out = out.replace(tok, "<redacted-host>")
    return out


def sanitize_obj_paths(obj: Any) -> Any:
    """Recursively sanitize host paths and strip transient local-only keys inside JSON structures."""
    if isinstance(obj, str):
        return sanitize_host_paths(obj)
    if isinstance(obj, list):
        return [sanitize_obj_paths(v) for v in obj]
    if isinstance(obj, dict):
        return {k: sanitize_obj_paths(v) for k, v in obj.items() if k != "app_path_local"}
    return obj


def sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 16):
            h.update(chunk)
    return h.hexdigest()


def compute_provenance(
    script_dir: Path | None = None,
    presets_file: str | Path | None = None,
    xcloom_bin: str | None = None,
) -> dict[str, Any]:
    """Record SHA-256 hashes of harness scripts, presets, and optional xcloom binary."""
    base = (script_dir or Path(__file__).resolve().parent).resolve()
    script_hashes: dict[str, str] = {}
    for p in sorted(base.glob("*.py")):
        digest = sha256_file(p)
        if digest:
            script_hashes[p.name] = digest
    data_hashes: dict[str, str] = {}
    for name in ("presets.json", "presets_wide_n1.json", "real_prs.json"):
        digest = sha256_file(base / name)
        if digest:
            data_hashes[name] = digest

    active_presets_path = resolve_presets_path(base, presets_file)
    prov: dict[str, Any] = {
        "presets_file": active_presets_path.name,
        "presets_sha256": sha256_file(active_presets_path),
        "script_sha256": script_hashes,
        "data_sha256": data_hashes,
        "xcloom_sha256": sha256_file(Path(xcloom_bin)) if xcloom_bin else None,
    }
    try:
        prov["xcode_select_path"] = subprocess.check_output(
            ["xcode-select", "-p"], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        prov["xcode_select_path"] = None
    try:
        prov["git_head"] = subprocess.check_output(
            ["git", "-C", str(base), "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        prov["git_head"] = None
    return prov


def check_resume_provenance(prev_report: dict[str, Any], cur_prov: dict[str, Any]) -> None:
    """Fail closed if --resume is invoked after scripts, presets, or xcloom binary changed."""
    prev_prov = prev_report.get("provenance")
    if not isinstance(prev_prov, dict):
        raise RuntimeError(
            "Refusing --resume: existing results JSON has no provenance block (written by older harness)"
        )
    for key in ("presets_file", "presets_sha256", "script_sha256", "xcloom_sha256"):
        if prev_prov.get(key) != cur_prov.get(key):
            raise RuntimeError(
                f"Refusing --resume: provenance mismatch on '{key}' "
                "(harness, presets, or xcloom binary changed since checkpoint)"
            )


def resolve_presets_path(
    script_dir: Path | None = None,
    presets_file: str | Path | None = None,
) -> Path:
    base = script_dir or Path(__file__).resolve().parent
    if presets_file is None:
        return base / "presets.json"
    pf = Path(presets_file)
    return pf if (pf.is_absolute() or pf.is_file()) else (base / pf)


def load_presets(
    script_dir: Path | None = None,
    presets_file: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    return json.loads(resolve_presets_path(script_dir, presets_file).read_text(encoding="utf-8"))


_PROXY_ENV_KEYS = (
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
)


def _proxy_env_overrides() -> dict[str, str]:
    """Return active proxy env vars for untimed setup/clone steps only."""
    return {k: v for k in _PROXY_ENV_KEYS if (v := os.environ.get(k))}


_METRIC_SKIP_DIRS = frozenset({
    ".git", "Pods", "Carthage", "DerivedData", "SourcePackages",
    ".build", "node_modules", ".swiftpm",
})
_PBX_TARGET_RE = re.compile(r"\bisa\s*=\s*PBX(?:Native|Aggregate|Legacy)Target\b")
_SPM_TARGET_DECL_RE = re.compile(
    r"\.(?:target|executableTarget|testTarget|binaryTarget|macro|plugin|systemLibrary)\s*\("
)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


def _strip_swift_comments(src: str) -> str:
    """Remove // and /* */ comments so commented-out target declarations are never counted."""
    out: list[str] = []
    i, n = 0, len(src)
    in_str = False
    while i < n:
        ch = src[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(src[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            depth = 1
            while i + 1 < n and depth > 0:
                if src[i] == "/" and src[i + 1] == "*":
                    depth += 1
                    i += 2
                elif src[i] == "*" and src[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


_SPM_TARGETS_BLOCK_RE = re.compile(r"\btargets\b(?:\s*:\s*\[[^\]]+\])?\s*[:=]\s*\[")


def count_package_swift_targets(src: str) -> int:
    """Count Package target declarations across targets:[...] / targets=[...] blocks.

    Skips product target-name lists like `.library(name: "X", targets: ["X"])` (which contain
    strings, not `.target(...)` calls) and ignores nested `dependencies: [.target(...)]` /
    `plugins: [.plugin(...)]` references as well as Swift comments.
    """
    cleaned = _strip_swift_comments(src)
    n = len(cleaned)
    count = 0
    pos = 0
    while pos < n:
        m = _SPM_TARGETS_BLOCK_RE.search(cleaned, pos)
        if not m:
            break
        idx = m.end()
        bracket_depth = 1
        paren_depth = 0
        in_str = False
        while idx < n and bracket_depth > 0:
            ch = cleaned[idx]
            if in_str:
                if ch == "\\" and idx + 1 < n:
                    idx += 2
                    continue
                if ch == '"':
                    in_str = False
                idx += 1
                continue
            if ch == '"':
                in_str = True
                idx += 1
                continue
            if ch == "[":
                bracket_depth += 1
                idx += 1
                continue
            if ch == "]":
                bracket_depth -= 1
                idx += 1
                continue
            if ch == "(":
                paren_depth += 1
                idx += 1
                continue
            if ch == ")":
                paren_depth = max(0, paren_depth - 1)
                idx += 1
                continue
            # Only match `.target(` etc. directly inside `targets: [ ... ]` (not inside `dependencies: [...]`).
            if bracket_depth == 1 and paren_depth == 0 and ch == ".":
                mm = _SPM_TARGET_DECL_RE.match(cleaned, idx)
                if mm:
                    count += 1
                    idx = mm.end()
                    paren_depth += 1
                    continue
            idx += 1
        pos = idx
    return count


def _resolve_container_projects(wt_path: Path, container_kind: str, container_path: str) -> list[Path]:
    """Resolve all .xcodeproj directories owned by a project or .xcworkspace container."""
    container = wt_path / container_path
    if container_kind == "project":
        return [container.resolve()] if container.is_dir() else []

    ws_data = container / "contents.xcworkspacedata"
    if not ws_data.is_file():
        return []
    try:
        tree = ET.parse(ws_data)
    except ET.ParseError:
        return []

    ws_dir = container.parent
    projects: list[Path] = []

    def walk(elem: ET.Element, base_dir: Path) -> None:
        for child in elem:
            loc = child.attrib.get("location", "")
            if child.tag == "Group":
                sub = base_dir
                if loc.startswith("group:") and loc[6:]:
                    sub = base_dir / loc[6:]
                elif loc.startswith("container:") and loc[10:]:
                    sub = ws_dir / loc[10:]
                walk(child, sub)
            elif child.tag == "FileRef":
                candidate: Path | None = None
                if loc.startswith("group:"):
                    candidate = base_dir / loc[6:]
                elif loc.startswith("container:"):
                    candidate = ws_dir / loc[10:]
                elif loc.startswith("self:"):
                    candidate = ws_dir / loc[5:]
                if candidate is not None and candidate.suffix == ".xcodeproj" and candidate.is_dir():
                    projects.append(candidate.resolve())

    walk(tree.getroot(), ws_dir)
    return list(dict.fromkeys(projects))


def _count_xcodeproj_targets(proj_dir: Path) -> int:
    """Count targets inside either classic project.pbxproj or Xcode 27 project.xcproj."""
    pbx = proj_dir / "project.pbxproj"
    if pbx.is_file():
        txt = pbx.read_text(encoding="utf-8", errors="replace")
        return len(_PBX_TARGET_RE.findall(txt))

    xcproj = proj_dir / "project.xcproj"
    if xcproj.is_file():
        txt = xcproj.read_text(encoding="utf-8", errors="replace")
        try:
            data = json.loads(_TRAILING_COMMA_RE.sub(r"\1", txt))
            targets = data.get("targets", [])
            if isinstance(targets, list):
                return len(targets)
        except Exception:
            m = re.search(r'^  "targets": \[(.*?)\n  \]', txt, re.M | re.S)
            if m:
                return len(re.findall(r'^      "name":\s*"[^"]+"', m.group(1), re.M))
    return 0


def _find_package_resolved(wt_path: Path, preset: dict[str, Any]) -> Path | None:
    container = wt_path / preset["container_path"]
    candidates = [
        container / "project.xcworkspace" / "xcshareddata" / "swiftpm" / "Package.resolved",
        container / "xcshareddata" / "swiftpm" / "Package.resolved",
        wt_path / "Package.resolved",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def collect_project_metrics(
    wt_path: Path,
    preset: dict[str, Any],
    sp_dir: Path | None = None,
) -> dict[str, Any]:
    """Collect deterministic structural metrics for scaling regressions (targets, files, SPM, assets)."""
    projects = _resolve_container_projects(wt_path, preset["container_kind"], preset["container_path"])
    xcode_target_count = sum(_count_xcodeproj_targets(p) for p in projects)
    pbxproj_bytes = 0
    for p in projects:
        for fn in ("project.pbxproj", "project.xcproj"):
            fp = p / fn
            if fp.is_file():
                try:
                    pbxproj_bytes += fp.stat().st_size
                except OSError:
                    pass

    swift_files = 0
    objc_files = 0
    c_cpp_files = 0
    local_spm_packages = 0
    local_spm_targets = 0
    xcassets_count = 0
    xcstrings_count = 0

    for root, dirs, files in os.walk(wt_path):
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if d in _METRIC_SKIP_DIRS:
                continue
            if d.endswith(".xcassets"):
                xcassets_count += 1
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for fname in files:
            if fname == "Package.swift":
                local_spm_packages += 1
                try:
                    txt = (Path(root) / fname).read_text(encoding="utf-8", errors="replace")
                    local_spm_targets += count_package_swift_targets(txt)
                except OSError:
                    pass
            elif fname.endswith(".swift"):
                swift_files += 1
            elif fname.endswith((".m", ".mm")):
                objc_files += 1
            elif fname.endswith((".c", ".cc", ".cpp", ".cxx")):
                c_cpp_files += 1
            elif fname.endswith(".xcstrings"):
                xcstrings_count += 1

    spm_resolved_packages = 0
    spm_binary_artifacts = 0
    spm_count_source = "none"
    ws_state = (sp_dir / "workspace-state.json") if sp_dir is not None else None
    if ws_state is not None and ws_state.is_file():
        try:
            ws_data = json.loads(ws_state.read_text(encoding="utf-8"))
            obj = ws_data.get("object", {})
            spm_resolved_packages = len(obj.get("dependencies", []))
            spm_binary_artifacts = len(obj.get("artifacts", []))
            spm_count_source = "workspace-state.json"
        except Exception:
            pass
    else:
        pr = _find_package_resolved(wt_path, preset)
        if pr is not None:
            try:
                pr_data = json.loads(pr.read_text(encoding="utf-8"))
                pins = pr_data.get("pins")
                if pins is None and isinstance(pr_data.get("object"), dict):
                    pins = pr_data["object"].get("pins")
                if isinstance(pins, list):
                    spm_resolved_packages = len(pins)
                    spm_count_source = "Package.resolved"
            except Exception:
                pass

    return {
        "category": preset.get("category"),
        "ui_stack": preset.get("ui_stack"),
        "container_kind": preset["container_kind"],
        "xcode_project_count": len(projects),
        "xcode_target_count": xcode_target_count,
        "pbxproj_bytes": pbxproj_bytes,
        "local_spm_package_count": local_spm_packages,
        "local_spm_target_count": local_spm_targets,
        "total_target_count": xcode_target_count + local_spm_targets,
        "spm_resolved_package_count": spm_resolved_packages,
        "spm_binary_artifact_count": spm_binary_artifacts,
        "spm_count_source": spm_count_source,
        "swift_file_count": swift_files,
        "objc_file_count": objc_files,
        "c_cpp_file_count": c_cpp_files,
        "source_file_count": swift_files + objc_files + c_cpp_files,
        "xcassets_count": xcassets_count,
        "xcstrings_count": xcstrings_count,
    }


def parse_warm_log_scheme_metrics(log_text: str) -> dict[str, Any]:
    """Extract actual scheme-built target count, task totals, and script phases from a warm build log."""
    targets: set[tuple[str, str]] = set()
    for m in TARGET_IN_LOG_RE.finditer(log_text):
        targets.add((m.group(1), m.group(2)))
    parsed = parse_xcodebuild_log(log_text)
    tbt = parsed["tasks_by_type"]
    return {
        "scheme_target_count": len(targets),
        "warm_summary_task_count": parsed["summary_task_count"],
        "warm_swift_compile_tasks": tbt.get("SwiftCompile", {}).get("count", 0),
        "warm_swift_compile_queries": parsed["swift_compile_queries"],
        "warm_phase_script_tasks": tbt.get("PhaseScriptExecution", {}).get("count", 0),
        "warm_actool_tasks": (
            tbt.get("CompileAssetCatalog", {}).get("count", 0)
            + tbt.get("CompileAssetCatalogVariant", {}).get("count", 0)
        ),
        "warm_ld_tasks": tbt.get("Ld", {}).get("count", 0),
    }


_RESOLVED_DEVELOPER_DIR: str | None = None


def resolve_developer_dir() -> str | None:
    """Return the one Xcode developer dir both engines must use ($DEVELOPER_DIR, else `xcode-select -p`).

    xcodebuild ignores a repo's `.xcode-version`; xcloom honours it. Pinning DEVELOPER_DIR for both
    keeps the comparison on the same toolchain instead of letting xcloom pick (or fail to find) another.
    """
    global _RESOLVED_DEVELOPER_DIR
    dev_dir = os.environ.get("DEVELOPER_DIR")
    if dev_dir:
        return dev_dir
    if _RESOLVED_DEVELOPER_DIR is None:
        try:
            _RESOLVED_DEVELOPER_DIR = subprocess.check_output(
                ["xcode-select", "-p"], text=True, stderr=subprocess.DEVNULL, timeout=10
            ).strip() or ""
        except Exception:
            _RESOLVED_DEVELOPER_DIR = ""
    return _RESOLVED_DEVELOPER_DIR or None


def clean_env(home_dir: Path | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Deterministic scrubbed environment preserving real $HOME for Xcode unless overridden."""
    real_home = str(home_dir) if home_dir is not None else os.environ.get("HOME", "/tmp")
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": real_home,
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "USER": os.environ.get("USER", "bench"),
        "LANG": "en_US.UTF-8",
        "GIT_TERMINAL_PROMPT": "0",
    }
    dev_dir = resolve_developer_dir()
    if dev_dir:
        env["DEVELOPER_DIR"] = dev_dir
    if extra:
        env.update(extra)
    return env


def xcode_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Scrubbed environment using real $HOME so Xcode/CoreSimulator never stall on empty HOME."""
    return clean_env(None, extra)


def run_git(
    args: list[str],
    home_dir: Path,
    cwd: Path | None = None,
    allow_proxy: bool = False,
) -> subprocess.CompletedProcess[str]:
    home_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        "git",
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.fsmonitor=false",
        "-c", "core.sshCommand=false",
        *args,
    ]
    env = clean_env(home_dir, _proxy_env_overrides() if allow_proxy else None)
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def fseventsd_stats() -> dict[str, Any]:
    """Read macOS fseventsd CPU% and RSS (MiB) since xcodebuild & clang-stat-cache call FSEventStreamStart."""
    try:
        ps = subprocess.check_output(["ps", "-Ao", "pid,%cpu,rss,comm"], text=True)
        for line in ps.splitlines()[1:]:
            parts = line.strip().split(None, 3)
            if len(parts) == 4 and os.path.basename(parts[3]) == "fseventsd":
                rss_mib = round(int(parts[2]) / 1024.0, 1)
                cpu_pct = float(parts[1])
                return {"pid": int(parts[0]), "cpu_pct": cpu_pct, "rss_mib": rss_mib}
    except Exception:
        pass
    return {"pid": None, "cpu_pct": None, "rss_mib": None}


def read_thermal_state() -> dict[str, Any]:
    """Read macOS thermal throttling state via `pmset -g therm` (no root required)."""
    try:
        out = subprocess.check_output(["pmset", "-g", "therm"], text=True, stderr=subprocess.STDOUT, timeout=3)
    except Exception as e:
        return {"nominal": True, "cpu_speed_limit": None, "raw": f"unavailable ({e})"}
    speed_limit: int | None = None
    m = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", out)
    if m:
        speed_limit = int(m.group(1))
    warn_line = any(
        "warning" in l.lower() and "no " not in l.lower()
        for l in out.splitlines()
    )
    nominal = (speed_limit is None or speed_limit >= 100) and not warn_line
    return {
        "nominal": nominal,
        "cpu_speed_limit": speed_limit,
        "raw": " | ".join(l.strip() for l in out.splitlines() if l.strip())[:240],
    }


def read_power_mode() -> dict[str, Any]:
    """Read macOS power/low-power-mode settings via `pmset -g`."""
    try:
        out = subprocess.check_output(["pmset", "-g"], text=True, stderr=subprocess.STDOUT, timeout=3)
    except Exception:
        return {"low_power_mode": None}
    m = re.search(r"\blowpowermode\s+(\d+)", out)
    return {"low_power_mode": bool(int(m.group(1))) if m else None}


def read_per_cpu_ticks() -> list[tuple[int, int, int, int]] | None:
    """Read per-CPU Mach ticks (user, system, idle, nice) via host_processor_info (0 subprocesses)."""
    if sys.platform != "darwin":
        return None
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        mach_host_self = libc.mach_host_self
        mach_host_self.restype = ctypes.c_uint
        mach_task_self = libc.mach_task_self
        mach_task_self.restype = ctypes.c_uint
        num_cpus = ctypes.c_uint(0)
        cpu_info = ctypes.POINTER(ctypes.c_int)()
        info_cnt = ctypes.c_uint(0)
        rc = libc.host_processor_info(
            mach_host_self(), 2, ctypes.byref(num_cpus), ctypes.byref(cpu_info), ctypes.byref(info_cnt)
        )
        if rc != 0 or num_cpus.value == 0:
            return None
        try:
            ticks = [
                (
                    int(cpu_info[i * 4]),
                    int(cpu_info[i * 4 + 1]),
                    int(cpu_info[i * 4 + 2]),
                    int(cpu_info[i * 4 + 3]),
                )
                for i in range(num_cpus.value)
            ]
            return ticks
        finally:
            libc.vm_deallocate(mach_task_self(), ctypes.cast(cpu_info, ctypes.c_void_p), info_cnt.value * 4)
    except Exception:
        return None


def read_apple_silicon_perf_tiers() -> dict[str, Any]:
    """Read Apple Silicon CPU performance tiers (supports 2-tier P/E and 3-tier Super/P/E like M6)."""
    def _sys(key: str) -> str:
        try:
            return subprocess.check_output(["sysctl", "-n", key], text=True, stderr=subprocess.DEVNULL).strip()
        except Exception:
            return ""

    n_str = _sys("hw.nperflevels")
    n_levels = int(n_str) if n_str.isdigit() else 0
    tiers: list[dict[str, Any]] = []
    for i in range(n_levels):
        c_str = _sys(f"hw.perflevel{i}.logicalcpu")
        name = _sys(f"hw.perflevel{i}.name") or f"level{i}"
        if c_str.isdigit():
            tiers.append({"level": i, "name": name, "cores": int(c_str)})

    super_cores: int | None = None
    perf_cores: int | None = None
    eff_cores: int | None = None
    if len(tiers) >= 3:
        super_cores = tiers[0]["cores"]
        perf_cores = tiers[1]["cores"]
        eff_cores = sum(t["cores"] for t in tiers[2:])
    elif len(tiers) == 2:
        perf_cores = tiers[0]["cores"]
        eff_cores = tiers[1]["cores"]
    elif len(tiers) == 1:
        perf_cores = tiers[0]["cores"]

    return {
        "nperflevels": n_levels,
        "tiers": tiers,
        "super_cores": super_cores,
        "perf_cores": perf_cores,
        "eff_cores": eff_cores,
    }


def compute_cpu_busy_from_ticks(
    prev: list[tuple[int, int, int, int]],
    cur: list[tuple[int, int, int, int]],
    p_core_count: int | None = None,
    e_core_count: int | None = None,
    super_core_count: int | None = None,
) -> dict[str, float | None]:
    """Compute aggregate (and 2-tier P/E or 3-tier Super/P/E) CPU busy% from host_processor_info ticks."""
    if not prev or len(prev) != len(cur):
        return {
            "cpu_used_pct": None,
            "cpu_user_pct": None,
            "cpu_sys_pct": None,
            "p_core_busy_pct": None,
            "e_core_busy_pct": None,
            "super_core_busy_pct": None,
        }

    def cluster_pct(indices: range) -> tuple[float | None, float | None, float | None]:
        du = ds = di = dn = 0
        for idx in indices:
            u0, s0, i0, n0 = prev[idx]
            u1, s1, i1, n1 = cur[idx]
            du += max(0, u1 - u0)
            ds += max(0, s1 - s0)
            di += max(0, i1 - i0)
            dn += max(0, n1 - n0)
        tot = du + ds + di + dn
        if tot <= 0:
            return None, None, None
        return (
            round(((du + ds + dn) / tot) * 100.0, 2),
            round(((du + dn) / tot) * 100.0, 2),
            round((ds / tot) * 100.0, 2),
        )

    n = len(cur)
    used, user, syst = cluster_pct(range(n))
    e_busy = p_busy = s_busy = None
    s_cnt = super_core_count or 0
    if e_core_count and p_core_count and (e_core_count + p_core_count + s_cnt) == n:
        # On Apple Silicon, Mach CPU indices place E-cores first [0..E), then P/Super cores [E..n).
        e_busy, _, _ = cluster_pct(range(0, e_core_count))
        p_busy, _, _ = cluster_pct(range(e_core_count, n))
        if s_cnt > 0:
            s_busy, _, _ = cluster_pct(range(e_core_count + p_core_count, n))

    return {
        "cpu_used_pct": used,
        "cpu_user_pct": user,
        "cpu_sys_pct": syst,
        "p_core_busy_pct": p_busy,
        "e_core_busy_pct": e_busy,
        "super_core_busy_pct": s_busy,
    }


def instantaneous_cpu_busy_pct(sample_s: float = 0.5) -> float | None:
    """Measure instantaneous host CPU busy% over sample_s seconds via host_processor_info."""
    t0 = read_per_cpu_ticks()
    if t0 is None:
        return None
    time.sleep(sample_s)
    t1 = read_per_cpu_ticks()
    if t1 is None:
        return None
    return compute_cpu_busy_from_ticks(t0, t1)["cpu_used_pct"]


def top_foreign_processes(exclude_tree_of: int | None = None, limit: int = 5) -> list[dict[str, Any]]:
    """Return top-N highest-CPU processes outside our own process tree (for idle/contamination diagnostics)."""
    try:
        ps = subprocess.check_output(["ps", "-Ao", "pid,ppid,%cpu,rss,comm"], text=True, timeout=3)
    except Exception:
        return []
    ppid_map: dict[int, int] = {}
    rows: list[tuple[float, int, float, str]] = []
    for line in ps.splitlines()[1:]:
        parts = line.strip().split(None, 4)
        if len(parts) != 5:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
            pcpu = float(parts[2])
            rss_mib = round(int(parts[3]) / 1024.0, 1)
        except ValueError:
            continue
        ppid_map[pid] = ppid
        rows.append((pcpu, pid, rss_mib, os.path.basename(parts[4])))
    owned = _descendant_pids(exclude_tree_of or os.getpid(), ppid_map)
    foreign = [r for r in rows if r[1] not in owned and r[0] > 0.0]
    foreign.sort(reverse=True)
    return [
        {"pid": pid, "comm": comm, "cpu_pct": pcpu, "rss_mib": rss_mib}
        for pcpu, pid, rss_mib, comm in foreign[:limit]
    ]


def collect_host_env(xcloom_bin: str | None = None) -> dict[str, Any]:
    def out(cmd: list[str]) -> str:
        try:
            return subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT).strip()
        except Exception as e:
            return f"unavailable ({e})"

    mem_bytes = int(out(["sysctl", "-n", "hw.memsize"]) or "0")
    perf_info = read_apple_silicon_perf_tiers()
    info: dict[str, Any] = {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "macos_product_version": out(["sw_vers", "-productVersion"]),
        "macos_build_version": out(["sw_vers", "-buildVersion"]),
        "hw_model": out(["sysctl", "-n", "hw.model"]),
        "machine": platform.machine(),
        "cpu_brand": out(["sysctl", "-n", "machdep.cpu.brand_string"]),
        "logical_cpus": int(out(["sysctl", "-n", "hw.ncpu"]) or "0"),
        "super_cores": perf_info["super_cores"],
        "perf_cores": perf_info["perf_cores"],
        "eff_cores": perf_info["eff_cores"],
        "perf_tiers": perf_info["tiers"],
        "memory_gib": round(mem_bytes / (1024 ** 3), 2) if mem_bytes else 0.0,
        "xcodebuild_version": out(["xcodebuild", "-version"]).replace("\n", " / "),
        "swift_version": out(["swift", "--version"]).splitlines()[0],
        "git_version": out(["git", "--version"]),
        "load_avg_at_start": [round(x, 2) for x in os.getloadavg()],
        "fseventsd": fseventsd_stats(),
        "thermal": read_thermal_state(),
        "power_mode": read_power_mode(),
    }
    if xcloom_bin:
        info["xcloom_version"] = out([xcloom_bin, "--version"])
        info["xcloom_sha256"] = sha256_file(Path(xcloom_bin))
    return info


COMPETING_BUILD_BASENAMES = frozenset({
    "xcodebuild",
    "SWBBuildService",
    "swift-build",
    "swift-test",
    "swiftc",
    "swift-driver",
    "swift-frontend",
    "clang",
    "ld",
    "ld-prime",
    "actool",
    "ibtool",
    "cargo",
    "rustc",
    "swiftpm-testing-helper",
    "swiftpm-xctest-helper",
    "xcloom",
    "bazel",
})

# Permanently resident macOS / runtime daemons that stay alive at ~0% CPU even on an idle host;
# flag these only when actively burning CPU (>= COMPETING_DAEMON_MIN_CPU_PCT).
COMPETING_DAEMON_BASENAMES = frozenset({
    "mdworker_shared",
    "backupd",
    "XprotectService",
    "launchd_sim",
    "node",
    "java",
})
COMPETING_DAEMON_MIN_CPU_PCT = 5.0
COMPETING_BASENAMES = COMPETING_BUILD_BASENAMES | COMPETING_DAEMON_BASENAMES


def _descendant_pids(root_pid: int, ppid_map: dict[int, int]) -> set[int]:
    children: dict[int, list[int]] = {}
    for pid, ppid in ppid_map.items():
        children.setdefault(ppid, []).append(pid)
    owned = {root_pid}
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        for ch in children.get(cur, ()):
            if ch not in owned:
                owned.add(ch)
                stack.append(ch)
    return owned


def competing_build_procs(exclude_tree_of: int | None = None) -> list[str]:
    """Return active competing processes outside our own process tree."""
    try:
        ps = subprocess.check_output(["ps", "-Ao", "pid,ppid,%cpu,comm"], text=True, timeout=3)
    except Exception:
        return []
    ppid_map: dict[int, int] = {}
    procs: dict[int, tuple[float, str]] = {}
    for line in ps.splitlines()[1:]:
        parts = line.strip().split(None, 3)
        if len(parts) != 4:
            continue
        try:
            pid, ppid, pcpu = int(parts[0]), int(parts[1]), float(parts[2])
        except ValueError:
            continue
        ppid_map[pid] = ppid
        procs[pid] = (pcpu, parts[3])
    owned = _descendant_pids(exclude_tree_of or os.getpid(), ppid_map)
    found = []
    for pid, (pcpu, comm) in procs.items():
        if pid in owned:
            continue
        base = os.path.basename(comm)
        if base in COMPETING_BUILD_BASENAMES:
            found.append(f"{pid}:{base}")
        elif base in COMPETING_DAEMON_BASENAMES and pcpu >= COMPETING_DAEMON_MIN_CPU_PCT:
            found.append(f"{pid}:{base}({pcpu:.0f}%)")
    return found


class ContaminationMonitor:
    """Shared <= 1 Hz monitor polling for foreign build/background processes during timed runs."""

    def __init__(self, poll_interval_s: float = 1.0) -> None:
        self.poll_interval_s = max(0.5, float(poll_interval_s))
        self.root_pid = os.getpid()
        self.foreign_seen: set[str] = set()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            for proc in competing_build_procs(self.root_pid):
                self.foreign_seen.add(proc)
            self._stop.wait(self.poll_interval_s)

    def __enter__(self) -> "ContaminationMonitor":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=3.0)

    @property
    def contaminated(self) -> bool:
        return bool(self.foreign_seen)


def wait_for_idle(
    max_load: float = DEFAULT_MAX_LOAD,
    require_no_competing: bool = True,
    timeout_s: int = 14400,
    label: str = "",
    max_cpu_busy_pct: float = DEFAULT_IDLE_CPU_PCT,
    sustain_idle_s: float = DEFAULT_IDLE_SUSTAIN_S,
    require_nominal_thermal: bool = True,
) -> dict[str, Any]:
    """Wait until host has low load, zero foreign builds, sustained CPU idle (<5%), and nominal thermals."""
    t0 = time.monotonic()
    waited = False
    idle_since: float | None = None
    prev_ticks = read_per_cpu_ticks()

    while True:
        l1, l5, l15 = os.getloadavg()
        competing = competing_build_procs() if require_no_competing else []
        therm = read_thermal_state() if require_nominal_thermal else {"nominal": True, "cpu_speed_limit": None}
        cur_ticks = read_per_cpu_ticks()
        cpu_busy: float | None = None
        if prev_ticks is not None and cur_ticks is not None:
            cpu_busy = compute_cpu_busy_from_ticks(prev_ticks, cur_ticks)["cpu_used_pct"]
        prev_ticks = cur_ticks

        cpu_ok = (cpu_busy is None) or (cpu_busy <= max_cpu_busy_pct) or (sustain_idle_s <= 0.0)
        ready_now = (l1 < max_load) and (not competing) and therm["nominal"] and cpu_ok
        now = time.monotonic()
        if ready_now:
            if idle_since is None:
                idle_since = now
            if (now - idle_since) >= sustain_idle_s:
                return {
                    "load_1m": round(l1, 2),
                    "load_5m": round(l5, 2),
                    "load_15m": round(l15, 2),
                    "cpu_busy_pct": cpu_busy,
                    "thermal_nominal": therm["nominal"],
                    "thermal_speed_limit": therm.get("cpu_speed_limit"),
                    "waited_s": round(now - t0, 2),
                    "competing_count": 0,
                    "top_foreign_procs": top_foreign_processes(),
                    "power_mode": read_power_mode(),
                }
        else:
            idle_since = None

        elapsed = now - t0
        if elapsed >= timeout_s:
            raise TimeoutError(
                f"Timed out waiting for idle host ({label}): load={l1:.2f} (max={max_load}), "
                f"cpu_busy={cpu_busy}%, thermal={therm['nominal']}, competing={competing[:5]}"
            )
        if not waited or int(elapsed) % 60 < 2:
            print(
                f"[wait-idle {label}] load={l1:.2f}(<{max_load}) cpu={cpu_busy}%(<={max_cpu_busy_pct}%) "
                f"therm_ok={therm['nominal']} foreign={len(competing)}({competing[:3]}) waited={elapsed:.0f}s",
                file=sys.stderr,
                flush=True,
            )
            waited = True
        time.sleep(1.0 if ready_now else 2.0)


def prepare_repo_checkout(
    preset_name: str,
    preset: dict[str, Any],
    work_dir: Path,
    home_dir: Path,
    project_root: Path | None = None,
) -> Path:
    """Create a clean pinned git checkout for a preset inside work_dir."""
    repo_dir = work_dir / preset_name
    marker = repo_dir / ".bench-pinned-ready"
    if marker.exists():
        return repo_dir
    if repo_dir.exists():
        shutil.rmtree(repo_dir)
    local_src = (project_root / preset["local_dir"]) if project_root else None
    if local_src and (local_src / ".git").exists():
        run_git(["clone", "--quiet", "--no-hardlinks", str(local_src), str(repo_dir)], home_dir)
    else:
        run_git(["clone", "--quiet", preset["repo"], str(repo_dir)], home_dir, allow_proxy=True)
    run_git(["checkout", "--quiet", preset["commit"]], home_dir, cwd=repo_dir)
    if preset.get("prep_cmd"):
        prep_env = clean_env(
            home_dir,
            {
                **_proxy_env_overrides(),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
            },
        )
        subprocess.run(
            ["/bin/bash", "-euo", "pipefail", "-c", preset["prep_cmd"]],
            cwd=str(repo_dir),
            env=prep_env,
            check=True,
        )
    exclude = repo_dir / ".git" / "info" / "exclude"
    with exclude.open("a", encoding="utf-8") as f:
        f.write("\n.bench-pinned-ready\n")
    marker.write_text(preset["commit"] + "\n", encoding="utf-8")
    return repo_dir


def add_worktree(
    base_repo: Path,
    wt_path: Path,
    preset: dict[str, Any],
    home_dir: Path,
    commit: str | None = None,
) -> Path:
    if wt_path.exists():
        shutil.rmtree(wt_path)
    run_git(["worktree", "prune"], home_dir, cwd=base_repo)
    target_ref = commit or preset["commit"]
    run_git(["worktree", "add", "--quiet", "--detach", str(wt_path), target_ref], home_dir, cwd=base_repo)
    if preset.get("prep_cmd"):
        prep_env = clean_env(
            home_dir,
            {
                **_proxy_env_overrides(),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
            },
        )
        subprocess.run(
            ["/bin/bash", "-euo", "pipefail", "-c", preset["prep_cmd"]],
            cwd=str(wt_path),
            env=prep_env,
            check=True,
        )
    return wt_path


def _relocate_sp_json_value(val: Any, dst_resolved: str) -> Any:
    if isinstance(val, dict):
        return {k: _relocate_sp_json_value(v, dst_resolved) for k, v in val.items()}
    if isinstance(val, list):
        return [_relocate_sp_json_value(v, dst_resolved) for v in val]
    if isinstance(val, str):
        marker = "/SourcePackages/"
        idx = val.find(marker)
        if idx != -1:
            return dst_resolved + "/" + val[idx + len(marker):]
        if val.endswith("/SourcePackages"):
            return dst_resolved
    return val


def relocate_source_packages_state(sp_dir: Path) -> None:
    """Rewrite absolute SourcePackages paths in SwiftPM workspace-state.json to sp_dir."""
    state_file = sp_dir / "workspace-state.json"
    if not state_file.is_file():
        return
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception:
        return
    dst_resolved = str(sp_dir.resolve())
    updated = _relocate_sp_json_value(data, dst_resolved)
    tmp = state_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    tmp.replace(state_file)


def clone_source_packages(src: Path, dst: Path) -> Path:
    """APFS-clone a SourcePackages directory to dst and relocate workspace-state.json paths."""
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cp", "-cR", str(src), str(dst)], check=True)
    relocate_source_packages_state(dst)
    return dst


def seed_source_packages(
    preset_name: str,
    preset: dict[str, Any],
    wt_path: Path,
    sp_dir: Path,
    home_dir: Path,
    sp_cache_root: Path | None = None,
) -> bool:
    """Populate clonedSourcePackagesDir via APFS clone from local cache or xcodebuild resolve."""
    if not preset.get("has_remote_spm"):
        return False
    if sp_dir.exists():
        relocate_source_packages_state(sp_dir)
        return True
    if sp_cache_root:
        candidates = [
            sp_cache_root / preset_name / "SourcePackages",
            sp_cache_root / preset["local_dir"] / "SourcePackages",
        ]
        for cand in candidates:
            if cand.is_dir():
                clone_source_packages(cand, sp_dir)
                return True
    sp_dir.parent.mkdir(parents=True, exist_ok=True)
    flag = "-workspace" if preset["container_kind"] == "workspace" else "-project"
    cmd = [
        "xcodebuild", "-resolvePackageDependencies",
        flag, str(wt_path / preset["container_path"]),
        "-scheme", preset["scheme"],
        "-clonedSourcePackagesDirPath", str(sp_dir),
    ]
    if _find_package_resolved(wt_path, preset) is not None:
        cmd.append("-onlyUsePackageVersionsFromResolvedFile")
    subprocess.run(cmd, cwd=str(wt_path), env=xcode_env(_proxy_env_overrides()), check=True)
    return True


def both_path_spellings(p: Path) -> list[str]:
    """Return canonical and symlink (/private/tmp vs /tmp, /private/var vs /var) spellings, longest first."""
    s_abs = os.path.abspath(str(p))
    s_real = os.path.realpath(str(p))
    candidates = {s_abs, s_real}
    for s in list(candidates):
        if s.startswith("/private/tmp/"):
            candidates.add("/tmp/" + s[len("/private/tmp/"):])
        elif s.startswith("/tmp/"):
            candidates.add("/private/tmp/" + s[len("/tmp/"):])
        elif s.startswith("/private/var/"):
            candidates.add("/var/" + s[len("/private/var/"):])
        elif s.startswith("/var/"):
            candidates.add("/private/var/" + s[len("/var/"):])
    return sorted(candidates, key=len, reverse=True)


def prefix_map_setting(wt: Path, dd: Path) -> str:
    pairs = [f"{sp}=/^dd" for sp in both_path_spellings(dd)]
    pairs.extend(f"{sp}=/^wt" for sp in both_path_spellings(wt))
    return " ".join(pairs)


def tuned_xcodebuild_settings(
    wt: Path,
    dd: Path,
    shared_dir: Path,
    *,
    remarks: bool = False,
    disable_index_store: bool = True,
    disable_debug_dylib: bool = True,
) -> list[str]:
    """Steelman Apple-only tuned xcodebuild settings (S8 shared CAS + prefix maps + shared caches)."""
    pm = prefix_map_setting(wt, dd)
    settings = [
        "COMPILATION_CACHE_ENABLE_CACHING=YES",
        f"COMPILATION_CACHE_ENABLE_DIAGNOSTIC_REMARKS={'YES' if remarks else 'NO'}",
        f"COMPILATION_CACHE_CAS_PATH={shared_dir / 'CompilationCache.noindex'}",
        "SWIFT_ENABLE_PREFIX_MAPPING=YES",
        "CLANG_ENABLE_PREFIX_MAPPING=YES",
        "SWIFT_ENABLE_PROJECT_PREFIX_MAPPING=NO",
        "CLANG_ENABLE_PROJECT_PREFIX_MAPPING=NO",
        f"SWIFT_OTHER_PREFIX_MAPPINGS={pm}",
        f"CLANG_OTHER_PREFIX_MAPPINGS={pm}",
        f"SDK_EXPLICIT_MODULES_OUTPUT_PATH={shared_dir / 'SDKExplicitPrecompiledModules'}",
        f"SDK_STAT_CACHE_DIR={shared_dir}",
        f"MODULE_CACHE_DIR={shared_dir / 'ModuleCache.noindex'}",
    ]
    if disable_index_store:
        settings.append("COMPILER_INDEX_STORE_ENABLE=NO")
    if disable_debug_dylib:
        settings.append("ENABLE_DEBUG_DYLIB=NO")
    return settings


def build_xcodebuild_cmd(
    preset: dict[str, Any],
    wt_path: Path,
    dd_path: Path,
    sp_dir: Path | None = None,
    extra_args: list[str] | None = None,
    extra_settings: list[str] | None = None,
    *,
    destination: str = "generic/platform=iOS Simulator",
    quiet: bool = False,
    jobs: int | None = None,
    tuned_defaults: bool = False,
) -> list[str]:
    flag = "-workspace" if preset["container_kind"] == "workspace" else "-project"
    cmd = [
        "xcodebuild", "build",
        flag, str(wt_path / preset["container_path"]),
        "-scheme", preset["scheme"],
        "-configuration", "Debug",
        "-destination", destination,
        "-derivedDataPath", str(dd_path),
        "-disableAutomaticPackageResolution",
        "-skipPackagePluginValidation",
        "-skipMacroValidation",
        "-showBuildTimingSummary",
    ]
    if _find_package_resolved(wt_path, preset) is not None or not preset.get("has_remote_spm"):
        cmd.append("-onlyUsePackageVersionsFromResolvedFile")
    if quiet:
        cmd.extend(["-quiet", "-hideShellScriptEnvironment"])
    if jobs is not None and jobs >= 1:
        cmd.extend(["-jobs", str(int(jobs))])
    if sp_dir and sp_dir.is_dir():
        cmd.extend(["-clonedSourcePackagesDirPath", str(sp_dir)])
    if extra_args:
        cmd.extend(extra_args)
    cmd.extend(COMMON_XCODEBUILD_SETTINGS)
    if tuned_defaults:
        cmd.extend(TUNED_XCODEBUILD_EXTRA_SETTINGS)
    if extra_settings:
        cmd.extend(extra_settings)
    return cmd


def _is_task_header(line: str) -> str | None:
    if line.startswith(" ") or line.startswith(NON_TASK_PREFIXES):
        return None
    m = HEADER_RE.match(line)
    if not m:
        return None
    w = m.group(1)
    humps = sum(1 for c in w if c.isupper())
    return w if (humps >= 2 or w in SINGLE_TASK_NAMES) else None


def parse_xcodebuild_log(text: str) -> dict[str, Any]:
    """Parse -showBuildTimingSummary, task counts, compilation cache remarks, and compiled Swift files."""
    tasks_by_type: dict[str, dict[str, Any]] = {}
    in_timing = False
    exec_tasks = 0
    cache_hits = 0
    cache_misses = 0
    cache_kinds: set[str] = set()
    swift_compile_queries = 0
    compiled_swift_files: set[str] = set()

    for block in re.split(r"\n\s*\n", text):
        lines = [l.rstrip() for l in block.split("\n") if l.strip()]
        if not lines:
            continue
        for l in lines:
            if l == "Build Timing Summary":
                in_timing = True
                continue
            if in_timing:
                m = TIMING_RE.match(l)
                if m:
                    tasks_by_type[m.group(1)] = {
                        "count": int(m.group(2)),
                        "seconds": float(m.group(3)),
                    }
        if in_timing:
            continue
        headers = [(l, _is_task_header(l)) for l in lines if _is_task_header(l)]
        n_hit = lines.count("Cache hit")
        n_miss = lines.count("Cache miss")
        cache_hits += n_hit
        cache_misses += n_miss
        for line, kind in headers:
            if kind is None:
                continue
            if kind == "SwiftCompile" and "Compiling\\ " in line:
                swift_compile_queries += 1
                m_f = re.search(r"Compiling\\\s+([^\s(]+)", line)
                if m_f:
                    for fname in m_f.group(1).split(","):
                        fn = fname.strip().rstrip("\\")
                        if fn.endswith(".swift"):
                            compiled_swift_files.add(fn)
            if n_hit + n_miss:
                cache_kinds.add(kind)
            pseudo = (n_hit + n_miss) > 0 and ("Compiling\\ " in line or "Emitting\\ module" in line)
            target_task = "(in target '" in line or kind in MODULE_TASKS
            if target_task and kind != "SwiftDriverJobDiscovery" and not pseudo:
                exec_tasks += 1

    summary_task_count = sum(v["count"] for v in tasks_by_type.values())
    summary_task_sum_s = round(sum(v["seconds"] for v in tasks_by_type.values()), 3)
    uncached_task_s = round(
        sum(v["seconds"] for k, v in tasks_by_type.items() if k not in cache_kinds),
        3,
    )
    return {
        "summary_task_count": summary_task_count,
        "summary_task_sum_s": summary_task_sum_s,
        "exec_task_count": exec_tasks,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "cacheable_total": cache_hits + cache_misses,
        "uncached_task_s": uncached_task_s,
        "swift_compile_queries": swift_compile_queries,
        "compiled_swift_files_count": len(compiled_swift_files),
        "compiled_swift_files_sample": sorted(compiled_swift_files)[:20],
        "tasks_by_type": tasks_by_type,
    }


def _wait4_proc(proc: subprocess.Popen[Any], timeout_s: float | None = None) -> tuple[int, float, float]:
    """Wait on a child process and return (returncode, cpu_user_s, cpu_sys_s) via os.wait4."""
    deadline = (time.monotonic() + timeout_s) if timeout_s is not None else None
    while True:
        try:
            pid, status, ru = os.wait4(proc.pid, os.WNOHANG if deadline is not None else 0)
        except ChildProcessError:
            rc = proc.wait()
            return rc, 0.0, 0.0
        if pid != 0:
            if os.WIFEXITED(status):
                rc = os.WEXITSTATUS(status)
            elif os.WIFSIGNALED(status):
                rc = -os.WTERMSIG(status)
            else:
                rc = 1
            proc.returncode = rc
            return rc, round(ru.ru_utime, 3), round(ru.ru_stime, 3)
        if deadline is not None and time.monotonic() >= deadline:
            proc.kill()
            try:
                _, _, ru = os.wait4(proc.pid, 0)
                return -9, round(ru.ru_utime, 3), round(ru.ru_stime, 3)
            except ChildProcessError:
                proc.wait()
                return -9, 0.0, 0.0
        time.sleep(0.05)


def run_xcodebuild_timed(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    log_path: Path | None = None,
    *,
    monitor_foreign: bool = True,
    use_file_redirect: bool = False,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Run xcodebuild capturing exact phase boundaries (streaming) or zero-GIL file redirect (concurrent)."""
    load_before = round(os.getloadavg()[0], 2)
    t0 = time.monotonic()
    milestones: dict[str, float | None] = {
        "t_cli_invocation": None,
        "t_resolve_pkg": None,
        "t_prebuild_pkg": None,
        "t_prepare_pkg": None,
        "t_build_request": None,
        "t_build_desc": None,
        "t_clang_stat_cache": None,
        "t_first_task": None,
        "t_first_error": None,
        "t_timing_summary": None,
        "t_succeeded": None,
    }
    raw_lines: list[str] = []
    clang_stat_cache_end: float | None = None
    in_clang_stat = False
    mon: ContaminationMonitor | None = ContaminationMonitor(poll_interval_s=1.0) if monitor_foreign else None
    cpu_user_s = 0.0
    cpu_sys_s = 0.0

    def _run_inner() -> tuple[int, str, float, float]:
        nonlocal clang_stat_cache_end, in_clang_stat
        if use_file_redirect:
            import tempfile
            if log_path is not None:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                fh = log_path.open("wb")
                tmp_path: Path | None = None
            else:
                tmp_fd, tmp_name = tempfile.mkstemp(prefix="xb-log-", suffix=".log")
                fh = os.fdopen(tmp_fd, "wb")
                tmp_path = Path(tmp_name)
            try:
                proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=fh, stderr=subprocess.STDOUT)
                rc_i, u_s, s_s = _wait4_proc(proc, timeout_s=timeout_s)
            finally:
                fh.close()
            read_src = log_path if log_path is not None else tmp_path
            assert read_src is not None
            txt = read_src.read_text(encoding="utf-8", errors="replace")
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            return rc_i, txt, u_s, s_s

        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
        )
        assert proc.stdout is not None
        timed_out = False
        timer: threading.Timer | None = None
        if timeout_s is not None:
            def _kill_on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                try:
                    proc.kill()
                except OSError:
                    pass
            timer = threading.Timer(timeout_s, _kill_on_timeout)
            timer.daemon = True
            timer.start()
        try:
            for line in proc.stdout:
                dt = time.monotonic() - t0
                raw_lines.append(line)
                s = line.strip()
                if in_clang_stat and not s:
                    clang_stat_cache_end = dt
                    in_clang_stat = False
                if milestones["t_cli_invocation"] is None and s == "Command line invocation:":
                    milestones["t_cli_invocation"] = dt
                elif milestones["t_resolve_pkg"] is None and s == "Resolve Package Graph":
                    milestones["t_resolve_pkg"] = dt
                elif milestones["t_prebuild_pkg"] is None and s == "ComputePackagePrebuildTargetDependencyGraph":
                    milestones["t_prebuild_pkg"] = dt
                elif milestones["t_prepare_pkg"] is None and s == "Prepare packages":
                    milestones["t_prepare_pkg"] = dt
                elif milestones["t_build_request"] is None and s == "CreateBuildRequest":
                    milestones["t_build_request"] = dt
                elif milestones["t_build_desc"] is None and s == "CreateBuildDescription":
                    milestones["t_build_desc"] = dt
                elif milestones["t_clang_stat_cache"] is None and s.startswith("ClangStatCache "):
                    milestones["t_clang_stat_cache"] = dt
                    in_clang_stat = True
                elif milestones["t_timing_summary"] is None and s == "Build Timing Summary":
                    milestones["t_timing_summary"] = dt
                elif milestones["t_succeeded"] is None and ("** BUILD SUCCEEDED **" in s or "** BUILD FAILED **" in s):
                    milestones["t_succeeded"] = dt
                if milestones["t_first_error"] is None and ": error:" in s:
                    milestones["t_first_error"] = dt

                if (
                    milestones["t_build_desc"] is not None
                    and milestones["t_first_task"] is None
                    and milestones["t_timing_summary"] is None
                    and not s.startswith("ClangStatCache ")
                    and _is_task_header(line.rstrip("\n")) is not None
                ):
                    milestones["t_first_task"] = dt
            rc_i, u_s, s_s = _wait4_proc(proc)
            if timed_out:
                rc_i = -9
        finally:
            if timer is not None:
                timer.cancel()
        txt = "".join(raw_lines)
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(txt, encoding="utf-8")
        return rc_i, txt, u_s, s_s

    if mon is not None:
        with mon:
            rc, full_text, cpu_user_s, cpu_sys_s = _run_inner()
            total_s = time.monotonic() - t0
    else:
        rc, full_text, cpu_user_s, cpu_sys_s = _run_inner()
        total_s = time.monotonic() - t0
    load_after = round(os.getloadavg()[0], 2)

    parsed = parse_xcodebuild_log(full_text)

    # Compute 5 mutually-exclusive additive wall segments (using explicit None checks and min(first_task, clang_stat)).
    def _first_present(*vals: float | None, default: float) -> float:
        for v in vals:
            if v is not None:
                return v
        return default

    t_cli = _first_present(milestones["t_cli_invocation"], default=total_s)
    t_prep = _first_present(
        milestones["t_prepare_pkg"],
        milestones["t_build_request"],
        milestones["t_build_desc"],
        milestones["t_timing_summary"],
        default=total_s,
    )
    task_starts = [v for v in (milestones["t_clang_stat_cache"], milestones["t_first_task"]) if v is not None]
    t_task_start = min(task_starts) if task_starts else _first_present(milestones["t_timing_summary"], default=total_s)
    t_sum = _first_present(milestones["t_timing_summary"], default=total_s)

    t_prep = max(t_cli, t_prep)
    t_task_start = max(t_prep, t_task_start)
    t_sum = max(t_task_start, t_sum)

    clang_stat_wall_s = (
        round(clang_stat_cache_end - milestones["t_clang_stat_cache"], 3)
        if milestones["t_clang_stat_cache"] is not None and clang_stat_cache_end is not None
        else 0.0
    )

    phases = {
        "cli_startup_s": round(t_cli, 3),
        "project_and_pkg_graph_s": round(t_prep - t_cli, 3),
        "build_description_s": round(t_task_start - t_prep, 3),
        "task_execution_wall_s": round(t_sum - t_task_start, 3),
        "teardown_s": round(total_s - t_sum, 3),
        "clang_stat_cache_wall_s": clang_stat_wall_s,
    }
    pre_task_wall_s = round(t_task_start, 3)
    # Only report wall - task_sum when tasks did not execute in parallel past wall time (never negative).
    non_task_overhead_s = (
        round(total_s - parsed["summary_task_sum_s"], 3)
        if parsed["summary_task_sum_s"] <= total_s
        else None
    )

    return {
        "rc": rc,
        "wall_s": round(total_s, 3),
        "cpu_user_s": cpu_user_s,
        "cpu_sys_s": cpu_sys_s,
        "load_before": load_before,
        "load_after": load_after,
        "contaminated": mon.contaminated if mon is not None else False,
        "foreign_builds_seen": sorted(mon.foreign_seen)[:10] if mon is not None else [],
        "milestones": {k: (round(v, 3) if v is not None else None) for k, v in milestones.items()},
        "phases": phases,
        "pre_task_wall_s": pre_task_wall_s,
        "non_task_overhead_s": non_task_overhead_s,
        **parsed,
    }


def run_clean_xcodebuild(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    log_path: Path | None = None,
    max_load: float = DEFAULT_MAX_LOAD,
    no_idle_wait: bool = False,
    max_retries: int = 8,
    label: str = "",
    *,
    reset_before_retry: Callable[[], None] | None = None,
    min_expected_tasks: int | None = None,
    sustain_idle_s: float = DEFAULT_IDLE_SUSTAIN_S,
) -> dict[str, Any]:
    """Run xcodebuild on an idle host with idempotent contamination retry."""
    discarded = 0
    discarded_durations_s: list[float] = []
    total_waited_s = 0.0
    last_idle: dict[str, Any] = {}

    for attempt in range(1, max_retries + 2):
        if attempt > 1 and reset_before_retry is not None:
            reset_before_retry()
        if not no_idle_wait:
            last_idle = wait_for_idle(max_load, True, label=label, sustain_idle_s=sustain_idle_s)
            total_waited_s += float(last_idle.get("waited_s", 0.0))
        res = run_xcodebuild_timed(cmd, cwd, env, log_path)
        if no_idle_wait or not res["contaminated"]:
            if attempt > 1 and min_expected_tasks is not None and res.get("summary_task_count", 0) < min_expected_tasks:
                raise RuntimeError(
                    f"Retry of {label} completed with {res.get('summary_task_count')} tasks "
                    f"(< expected {min_expected_tasks}); refusing non-idempotent retry timing"
                )
            res["discarded_contaminated_attempts"] = discarded
            res["discarded_durations_s"] = discarded_durations_s
            res["idle_waited_s"] = round(total_waited_s, 2)
            res["idle_gate"] = last_idle
            return res
        discarded += 1
        discarded_durations_s.append(res["wall_s"])
        print(
            f"  [discarded contaminated {label} attempt {attempt}] wall={res['wall_s']}s foreign={res['foreign_builds_seen'][:3]}",
            file=sys.stderr,
            flush=True,
        )
    res["discarded_contaminated_attempts"] = discarded
    res["discarded_durations_s"] = discarded_durations_s
    res["contaminated_exhausted"] = True
    raise RuntimeError(
        f"Benchmark round {label} stayed contaminated after {max_retries + 1} attempts "
        f"(foreign={res.get('foreign_builds_seen', [])[:3]}); refusing to record a contaminated timing"
    )


def summarize_series(vals: list[float], bootstrap_samples: int = 400, seed: int = 0) -> dict[str, Any]:
    clean = [float(v) for v in vals if v is not None]
    if not clean:
        return {
            "n": 0, "median": None, "min": None, "max": None,
            "p90": None, "p95": None, "p95_is_max": None,
            "iqr": None, "ci95_low": None, "ci95_high": None, "mean": None,
        }
    s = sorted(clean)
    n = len(s)
    idx90 = min(n - 1, max(0, int(round(0.90 * (n - 1)))))
    idx95 = min(n - 1, max(0, int(round(0.95 * (n - 1)))))
    q25 = s[int(0.25 * (n - 1))]
    q75 = s[int(0.75 * (n - 1))]
    iqr = round(q75 - q25, 3)

    if n >= 3 and bootstrap_samples > 0:
        rng = random.Random(seed + n)
        meds = sorted(statistics.median(rng.choices(s, k=n)) for _ in range(bootstrap_samples))
        ci_lo = round(meds[int(0.025 * (bootstrap_samples - 1))], 3)
        ci_hi = round(meds[int(0.975 * (bootstrap_samples - 1))], 3)
    else:
        ci_lo, ci_hi = round(s[0], 3), round(s[-1], 3)

    return {
        "n": n,
        "median": round(statistics.median(s), 3),
        "min": round(s[0], 3),
        "max": round(s[-1], 3),
        "p90": round(s[idx90], 3),
        "p95": round(s[idx95], 3),
        "p95_is_max": n < 20,
        "iqr": iqr,
        "ci95_low": ci_lo,
        "ci95_high": ci_hi,
        "mean": round(statistics.mean(s), 3),
    }


def dir_size_bytes(path: Path) -> int:
    """Measure logical allocated st_blocks*512 deduplicated by inode (note: APFS CoW clones share extents)."""
    total = 0
    seen_inodes: set[tuple[int, int]] = set()
    for root, _dirs, files in os.walk(path):
        for name in files:
            fp = os.path.join(root, name)
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            key = (st.st_dev, st.st_ino)
            if key in seen_inodes:
                continue
            seen_inodes.add(key)
            total += st.st_blocks * 512
    return total


# ---------------------------------------------------------------------------
# Typed Swift/resource edit generators (avoiding IsolatedAdditive leaf traps)
# ---------------------------------------------------------------------------

EDIT_E0_LEAF_PRIVATE = "E0_leaf_private"
EDIT_E1_BODY_ONLY = "E1_body_only"
EDIT_E2_INTERNAL_SIG = "E2_internal_sig"
EDIT_E3_STORED_PROPERTY = "E3_stored_property"
EDIT_E4_CROSS_SPM_PUBLIC = "E4_cross_spm_public"
EDIT_E5_RESOURCE = "E5_resource"

_SWIFT_FUNC_BODY_RE = re.compile(r"^([ \t]*(?:(?:public|internal|private|fileprivate|open|static|class|override|mutating|nonmutating|@objc|@MainActor)\s+)*func\s+\w+[^{]*\{)[ \t]*$", re.M)


def edit_swift_file_one_line(path: Path, tag: str) -> str:
    """Legacy leaf edit (E0_leaf_private): kept for lower-bound control comparisons."""
    orig = path.read_text(encoding="utf-8")
    digest_num = int(hashlib.sha256(tag.encode("utf-8")).hexdigest()[:8], 16) % 997
    safe = re.sub(r"[^A-Za-z0-9_]", "_", tag)
    snippet = f"\n// bench-edit-{tag}\nprivate func _benchProbe_{safe}() -> Int {{ return {digest_num} }}\n"
    path.write_text(orig + snippet, encoding="utf-8")
    return orig


def apply_typed_edit(
    path: Path,
    base_content: str,
    tag: str,
    edit_kind: str = EDIT_E2_INTERNAL_SIG,
) -> dict[str, Any]:
    """Apply a typed Swift/resource edit that exercises realistic compilation/ABI paths."""
    digest_num = int(hashlib.sha256(tag.encode("utf-8")).hexdigest()[:8], 16) % 997
    safe = re.sub(r"[^A-Za-z0-9_]", "_", tag)

    if edit_kind == EDIT_E0_LEAF_PRIVATE:
        new_txt = base_content + f"\n// bench-e0-{tag}\nprivate func _benchE0_{safe}() -> Int {{ return {digest_num} }}\n"
        path.write_text(new_txt, encoding="utf-8")
        return {"edit_kind": edit_kind, "matched_body": False, "file": path.name}

    if edit_kind == EDIT_E1_BODY_ONLY:
        m = _SWIFT_FUNC_BODY_RE.search(base_content)
        if m:
            insert_pos = m.end()
            stmt = f"\n        let _benchBody_{safe} = {digest_num}; _ = _benchBody_{safe}"
            new_txt = base_content[:insert_pos] + stmt + base_content[insert_pos:]
            path.write_text(new_txt, encoding="utf-8")
            return {"edit_kind": edit_kind, "matched_body": True, "file": path.name}
        # Fallback if file has no standard func body: emit internal body change
        edit_kind = EDIT_E2_INTERNAL_SIG

    if edit_kind == EDIT_E2_INTERNAL_SIG:
        # Internal type + signature change forces module interface (-emit-module) invalidation,
        # NOT the unreferenced private IsolatedAdditive fast path.
        snippet = (
            f"\n// bench-e2-{tag}\n"
            f"internal enum _BenchInternalAPI_{safe} {{\n"
            f"    internal static func token(_ seed: Int = {digest_num}) -> Int {{ seed ^ {digest_num} }}\n"
            f"}}\n"
        )
        path.write_text(base_content + snippet, encoding="utf-8")
        return {"edit_kind": EDIT_E2_INTERNAL_SIG, "matched_body": False, "file": path.name}

    if edit_kind == EDIT_E3_STORED_PROPERTY:
        snippet = (
            f"\n// bench-e3-{tag}\n"
            f"internal struct _BenchLayout_{safe}: Sendable {{\n"
            f"    internal var id: Int = {digest_num}\n"
            f"    internal var payload_{safe}: UInt64 = {digest_num}\n"
            f"}}\n"
        )
        path.write_text(base_content + snippet, encoding="utf-8")
        return {"edit_kind": EDIT_E3_STORED_PROPERTY, "matched_body": False, "file": path.name}

    if edit_kind == EDIT_E4_CROSS_SPM_PUBLIC:
        snippet = (
            f"\n// bench-e4-{tag}\n"
            f"public enum _BenchPublicAPI_{safe} {{\n"
            f"    public static let version: Int = {digest_num}\n"
            f"}}\n"
        )
        path.write_text(base_content + snippet, encoding="utf-8")
        return {"edit_kind": EDIT_E4_CROSS_SPM_PUBLIC, "matched_body": False, "file": path.name}

    if edit_kind == EDIT_E5_RESOURCE:
        if path.suffix == ".xcstrings":
            data = json.loads(base_content)
            strings = data.setdefault("strings", {})
            strings[f"_bench_e5_{safe}"] = {
                "extractionState": "manual",
                "localizations": {"en": {"stringUnit": {"state": "translated", "value": f"v{digest_num}"}}},
            }
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            return {"edit_kind": EDIT_E5_RESOURCE, "matched_body": True, "file": path.name}
        path.write_text(base_content + f"\n/* bench-e5-{tag}-{digest_num} */\n", encoding="utf-8")
        return {"edit_kind": EDIT_E5_RESOURCE, "matched_body": False, "file": path.name}

    raise ValueError(f"Unsupported edit_kind: {edit_kind}")


def find_local_spm_swift_file(wt_path: Path, exclude_rel: Path | None = None) -> Path | None:
    """Locate a compiled Swift source inside a local SwiftPM package (for genuine cross-module edits)."""
    for root, dirs, files in os.walk(wt_path):
        dirs[:] = sorted(
            d for d in dirs
            if d not in _METRIC_SKIP_DIRS
            and not any(tok in d for tok in ("Tests", "UITests", "BuildTools", "Scripts", "Examples"))
        )
        if "Package.swift" in files:
            pkg_root = Path(root)
            sources_dir = pkg_root / "Sources"
            if not sources_dir.is_dir():
                continue
            for sr, sdirs, sfiles in os.walk(sources_dir):
                sdirs[:] = sorted(d for d in sdirs if not any(tok in d for tok in ("Tests", "Macros", "Plugin")))
                for fn in sorted(sfiles):
                    if fn.endswith(".swift") and fn != "Package.swift":
                        rel = Path(sr, fn).relative_to(wt_path)
                        if rel != exclude_rel:
                            return rel
    return None


def find_resource_edit_file(wt_path: Path) -> Path | None:
    """Locate a compiled .xcstrings or .strings file for E5 resource edits."""
    for ext in (".xcstrings", ".strings"):
        for root, dirs, files in os.walk(wt_path):
            dirs[:] = sorted(d for d in dirs if d not in _METRIC_SKIP_DIRS and "Tests" not in d)
            for fn in sorted(files):
                if fn.endswith(ext):
                    return Path(root, fn).relative_to(wt_path)
    return None


# ---------------------------------------------------------------------------
# XCLoom Direct runner + strict multi-line JSON parser + .app parity checker
# ---------------------------------------------------------------------------

def parse_xcloom_json(stdout: str) -> dict[str, Any]:
    """Parse one top-level JSON object from xcloom multi-line pretty stdout."""
    text = stdout.strip()
    if not text:
        raise ValueError("xcloom produced empty stdout (expected --json object)")
    # The CLI may emit a single-line log prefix. Never salvage a nested
    # object from a truncated response or accept a second trailing payload.
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.lstrip().startswith(("{", "["))), len(lines))
    obj = json.loads("\n".join(lines[start:]))
    if not isinstance(obj, dict):
        raise ValueError("Expected one top-level JSON object")
    return obj


def validate_sim_app(app: Path, dd: Path, expected_id: str | None = None) -> None:
    """Check the simulator bundle without walking DerivedData between agent actions."""
    bundle = app.resolve()
    if bundle.suffix != ".app" or dd.resolve() not in bundle.parents:
        raise RuntimeError("Expected an app inside the assigned DerivedData")
    info = bundle / "Info.plist"
    if not info.is_file() or info.is_symlink():
        raise RuntimeError("Missing app Info.plist or unexpected symlink")
    with info.open("rb") as f:
        plist = plistlib.load(f)
    bid = plist.get("CFBundleIdentifier")
    if not isinstance(bid, str) or not bid or (expected_id is not None and bid != expected_id):
        raise RuntimeError("Missing or mismatched app identifier")
    name = plist.get("CFBundleExecutable")
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise RuntimeError("Invalid CFBundleExecutable")
    exe = bundle / name
    if exe.is_symlink() or not exe.is_file() or not exe.stat().st_size or not os.access(exe, os.X_OK):
        raise RuntimeError("Missing, empty or invalid app executable")


def checked_xcode_app(dd: Path, scheme: str) -> Path:
    found = find_built_app_in_dd(dd, scheme)
    if found is None:
        raise RuntimeError("No simulator app from xcodebuild")
    validate_sim_app(found[0], dd)
    return found[0]


def write_xcloom_fallback_config(preset: dict[str, Any], out_path: Path) -> Path:
    cfg = {
        "name": preset["scheme"],
        preset["container_kind"]: preset["container_path"],
        "scheme": preset["scheme"],
        "platform": "ios-simulator",
        "build_settings": {},
        "build_only_settings": {
            "CODE_SIGNING_ALLOWED": "NO",
            "ARCHS": "arm64",
            "ONLY_ACTIVE_ARCH": "YES",
            "COMPILER_INDEX_STORE_ENABLE": "NO",
        },
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return out_path


def run_xcloom_direct(
    xcloom_bin: str,
    preset: dict[str, Any],
    wt: Path,
    sp: Path | None,
    cache_dir: Path,
    dd_dir: Path,
    home_dir: Path,
    fallback_cfg: Path,
    *,
    extra_env: dict[str, str] | None = None,
    collect_diagnostics: bool = True,
    monitor_foreign: bool = False,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Run xcloom Direct Engine with controlled local cache/DD dirs and fail-closed JSON verification."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    dd_dir.mkdir(parents=True, exist_ok=True)
    env_vars: dict[str, str] = {
        "XCLOOM_LOCAL_CACHE_DIR": str(cache_dir),
        "XCLOOM_LOCAL_DERIVED_DATA_DIR": str(dd_dir),
        "XCLOOM_NO_GLOBAL_CAS": "1",
    }
    if extra_env:
        env_vars.update(extra_env)
    env = xcode_env(env_vars)

    cmd = [
        xcloom_bin, "build", "--local",
        "--engine", "direct",
        "--repo", str(wt),
        "--fallback-config", str(fallback_cfg),
        "--scheme", preset["scheme"],
        "--platform", "ios-simulator",
        "--no-warm-slots",
        "--json",
    ]
    if sp and sp.is_dir():
        cmd.extend(["--cloned-source-packages-dir", str(sp)])

    lb = round(os.getloadavg()[0], 2)
    t0 = time.monotonic()
    mon: ContaminationMonitor | None = ContaminationMonitor(poll_interval_s=1.0) if monitor_foreign else None

    def _exec() -> tuple[int, str, str, float, float]:
        import tempfile
        out_fd, out_name = tempfile.mkstemp(prefix="xc-out-", suffix=".json")
        err_fd, err_name = tempfile.mkstemp(prefix="xc-err-", suffix=".log")
        out_f = os.fdopen(out_fd, "wb")
        err_f = os.fdopen(err_fd, "wb")
        try:
            proc = subprocess.Popen(cmd, env=env, stdout=out_f, stderr=err_f)
            rc_i, u_s, s_s = _wait4_proc(proc, timeout_s=timeout_s)
        finally:
            out_f.close()
            err_f.close()
        out_p, err_p = Path(out_name), Path(err_name)
        try:
            so = out_p.read_text(encoding="utf-8", errors="replace")
            se = err_p.read_text(encoding="utf-8", errors="replace")
        finally:
            out_p.unlink(missing_ok=True)
            err_p.unlink(missing_ok=True)
        return rc_i, so, se, u_s, s_s

    if mon is not None:
        with mon:
            rc, stdout, stderr, cpu_user_s, cpu_sys_s = _exec()
            wall = round(time.monotonic() - t0, 3)
    else:
        rc, stdout, stderr, cpu_user_s, cpu_sys_s = _exec()
        wall = round(time.monotonic() - t0, 3)
    la = round(os.getloadavg()[0], 2)

    payload: dict[str, Any] = {}
    parse_error: str | None = None
    try:
        payload = parse_xcloom_json(stdout)
    except Exception as e:
        parse_error = str(e)

    status = payload.get("status")
    ok_flag = payload.get("ok") if "ok" in payload else (status == "succeeded")
    engine = payload.get("engine")
    fb_reason = payload.get("engine_fallback_reason")
    app_path_raw = payload.get("app_path")
    app_path_obj = Path(app_path_raw) if isinstance(app_path_raw, str) and app_path_raw else None

    app_under_dd = False
    app_rel_path: str | None = None
    if app_path_obj is not None and app_path_obj.is_dir():
        try:
            app_rel_path = str(app_path_obj.resolve().relative_to(dd_dir.resolve()))
            app_under_dd = True
        except ValueError:
            app_rel_path = app_path_obj.name

    cache_hits = payload.get("cache_hits") if payload.get("cache_hits") is not None else payload.get("cas_hits")
    cache_misses = payload.get("cache_misses") if payload.get("cache_misses") is not None else payload.get("cas_misses")

    validation_error: str | None = None
    if rc == 0:
        if parse_error:
            validation_error = f"xcloom JSON parse failed: {parse_error}"
        elif ok_flag is not True or status != "succeeded":
            validation_error = f"xcloom returned rc=0 but ok={ok_flag!r}, status={status!r}"
        elif engine != "direct":
            validation_error = f"xcloom did not execute direct engine (engine={engine!r}, fallback={fb_reason!r})"
        elif fb_reason is not None:
            validation_error = f"xcloom triggered fallback: {fb_reason!r}"
        elif app_path_obj is None or not app_path_obj.is_dir():
            validation_error = f"xcloom reported missing app_path: {app_path_raw!r}"
        elif not app_under_dd:
            validation_error = "xcloom app_path escaped XCLOOM_LOCAL_DERIVED_DATA_DIR"
        else:
            validate_sim_app(app_path_obj, dd_dir, payload.get("bundle_id"))

    if validation_error is not None:
        raise RuntimeError(sanitize_host_paths(validation_error))

    diagnostics = {}
    if collect_diagnostics:
        ps_xc = subprocess.run(["pgrep", "-x", "xcloom"], capture_output=True, text=True)
        diagnostics = {
            "dd_mib": round(dir_size_bytes(dd_dir) / (1024 ** 2), 2),
            "xcloom_processes_after_exit": len(ps_xc.stdout.splitlines()),
        }

    return {
        "rc": rc,
        "wall_s": wall,
        "cpu_user_s": cpu_user_s,
        "cpu_sys_s": cpu_sys_s,
        "load_before": lb,
        "load_after": la,
        "contaminated": mon.contaminated if mon is not None else False,
        "foreign_builds_seen": sorted(mon.foreign_seen)[:10] if mon is not None else [],
        "status": status,
        "ok": bool(ok_flag) if ok_flag is not None else False,
        "engine": engine,
        "engine_fallback_reason": sanitize_host_paths(str(fb_reason)) if fb_reason else None,
        "configuration": payload.get("configuration"),
        "platform": payload.get("platform"),
        "bundle_id": payload.get("bundle_id"),
        "app_rel_path": app_rel_path,
        "app_under_dd": app_under_dd,
        "app_path_local": str(app_path_obj) if app_path_obj and app_path_obj.is_dir() else None,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "cas_hits": payload.get("cas_hits", cache_hits),
        "cas_misses": payload.get("cas_misses", cache_misses),
        "compiled_swift_targets": payload.get("compiled_swift_targets"),
        "cached_swift_targets": payload.get("cached_swift_targets"),
        "compiled_spm_targets": payload.get("compiled_spm_targets"),
        "cached_spm_targets": payload.get("cached_spm_targets"),
        "compiled_actool_catalogs": payload.get("compiled_actool_catalogs"),
        "cached_actool_catalogs": payload.get("cached_actool_catalogs"),
        "delegated_targets": payload.get("delegated_targets", []),
        "fallbacks": payload.get("fallbacks", []),
        "always_run_scripts": payload.get("always_run_scripts", []),
        "receipt_skip_reason": payload.get("receipt_skip_reason"),
        "phase_timings_ms": payload.get("phase_timings_ms"),
        **diagnostics,
        "stderr_tail": sanitize_host_paths(stderr.strip()[-300:]) if rc != 0 else "",
    }


def strip_local_app_path(rec: dict[str, Any]) -> dict[str, Any]:
    """Remove transient absolute app_path_local before serializing to public results JSON."""
    cleaned = dict(rec)
    cleaned.pop("app_path_local", None)
    return cleaned


def find_built_app_in_dd(dd: Path, scheme_hint: str | None = None) -> tuple[Path, str] | None:
    """Locate the primary built .app bundle in DerivedData, preferring scheme_hint match."""
    search_dirs = [
        dd / "Build" / "Products" / "Debug-iphonesimulator",
        dd / "direct-build" / "Products" / "Debug-iphonesimulator",
    ]
    candidates: list[tuple[int, Path, str]] = []
    for prod in search_dirs:
        if not prod.is_dir():
            continue
        for app in sorted(prod.glob("*.app")):
            plist_path = app / "Info.plist"
            if not plist_path.is_file():
                continue
            try:
                with plist_path.open("rb") as f:
                    pl = plistlib.load(f)
            except Exception:
                continue
            bid = pl.get("CFBundleIdentifier")
            if not bid:
                continue
            score = 0
            if scheme_hint and app.stem.lower() == scheme_hint.lower():
                score = 10
            elif scheme_hint and scheme_hint.lower().replace(" ", "") in app.stem.lower().replace(" ", ""):
                score = 5
            candidates.append((score, app, str(bid)))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x[0], x[1].name))
    _, app, bid = candidates[0]
    return app, bid


def inspect_app_bundle(app_path: Path) -> dict[str, Any]:
    """Inspect an iOS Simulator .app bundle using only standard Apple tools for parity checks."""
    plist_path = app_path / "Info.plist"
    pl: dict[str, Any] = {}
    if plist_path.is_file():
        with plist_path.open("rb") as f:
            pl = plistlib.load(f)

    exe_name = str(pl.get("CFBundleExecutable") or app_path.stem)
    exe_path = app_path / exe_name

    rel_files: list[str] = []
    for root, dirs, files in os.walk(app_path):
        dirs[:] = sorted(d for d in dirs if d != "_CodeSignature")
        for fn in sorted(files):
            rel = str(Path(root, fn).relative_to(app_path))
            rel_files.append(rel)

    frameworks = sorted(p.name for p in (app_path / "Frameworks").glob("*.framework")) if (app_path / "Frameworks").is_dir() else []
    appexes = sorted(p.name for p in (app_path / "PlugIns").glob("*.appex")) if (app_path / "PlugIns").is_dir() else []
    has_debug_dylib = any(p.name.endswith(".debug.dylib") for p in app_path.iterdir()) if app_path.is_dir() else False

    archs: list[str] = []
    dylibs: list[str] = []
    rpaths: list[str] = []
    if exe_path.is_file():
        try:
            hv = subprocess.check_output(["otool", "-hv", str(exe_path)], text=True, stderr=subprocess.DEVNULL)
            for line in hv.splitlines():
                if "MH_MAGIC_64" in line:
                    parts = line.split()
                    if len(parts) >= 2:
                        archs.append(parts[1])
        except Exception:
            pass
        try:
            ol = subprocess.check_output(["otool", "-L", str(exe_path)], text=True, stderr=subprocess.DEVNULL)
            for line in ol.splitlines()[1:]:
                s = line.strip().split(" (", 1)[0].strip()
                if s:
                    dylibs.append(s)
        except Exception:
            pass
        try:
            lc = subprocess.check_output(["otool", "-l", str(exe_path)], text=True, stderr=subprocess.DEVNULL)
            lines_lc = lc.splitlines()
            for idx, l in enumerate(lines_lc):
                if "cmd LC_RPATH" in l:
                    for sub in lines_lc[idx + 1: idx + 5]:
                        m = re.search(r"path\s+(\S+)", sub)
                        if m:
                            rpaths.append(m.group(1))
                            break
        except Exception:
            pass

    assets_car_path = app_path / "Assets.car"
    assets_car_info: dict[str, Any] = {"present": assets_car_path.is_file(), "rendition_count": None}
    if assets_car_path.is_file():
        try:
            au = subprocess.check_output(
                ["xcrun", "assetutil", "--info", str(assets_car_path)],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
            arr = json.loads(au)
            if isinstance(arr, list):
                assets_car_info["rendition_count"] = max(0, len(arr) - 1)
        except Exception:
            pass

    codesign_status = "unsigned"
    try:
        cs = subprocess.run(
            ["codesign", "-dv", str(app_path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        cs_out = cs.stderr + "\n" + cs.stdout
        if cs.returncode == 0:
            codesign_status = "adhoc" if "Signature=adhoc" in cs_out else "signed"
    except Exception:
        codesign_status = "unknown"

    return {
        "bundle_name": app_path.name,
        "info_plist": {
            "CFBundleIdentifier": pl.get("CFBundleIdentifier"),
            "CFBundleExecutable": pl.get("CFBundleExecutable"),
            "MinimumOSVersion": pl.get("MinimumOSVersion"),
            "DTPlatformName": pl.get("DTPlatformName"),
            "key_count": len(pl),
        },
        "file_count": len(rel_files),
        "files": rel_files,
        "frameworks": frameworks,
        "appexes": appexes,
        "has_debug_dylib": has_debug_dylib,
        "macho_archs": sorted(set(archs)),
        "macho_dylibs": sorted(set(dylibs)),
        "macho_rpaths": sorted(set(rpaths)),
        "assets_car": assets_car_info,
        "codesign_status": codesign_status,
    }


def compare_app_bundles(xb_app: Path, xc_app: Path) -> dict[str, Any]:
    """Compare two built .app bundles on core structural invariants."""
    return compare_app_reports(inspect_app_bundle(xb_app), inspect_app_bundle(xc_app))


def compare_app_reports(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Compare immutable observations even if a later edit reused the same app path."""

    plist_diffs: dict[str, Any] = {}
    for k in ("CFBundleIdentifier", "CFBundleExecutable", "MinimumOSVersion", "DTPlatformName"):
        if a["info_plist"].get(k) != b["info_plist"].get(k):
            plist_diffs[k] = {"xcodebuild": a["info_plist"].get(k), "xcloom": b["info_plist"].get(k)}

    set_a, set_b = set(a["files"]), set(b["files"])
    only_xb = sorted(set_a - set_b)
    only_xc = sorted(set_b - set_a)

    arch_match = bool(a["macho_archs"]) and a["macho_archs"] == b["macho_archs"]
    fw_match = a["frameworks"] == b["frameworks"]
    appex_match = a["appexes"] == b["appexes"]
    car_match = a["assets_car"]["present"] == b["assets_car"]["present"]
    equivalent_core = (not plist_diffs) and arch_match and fw_match and appex_match and car_match

    return {
        "equivalent_core": equivalent_core,
        "info_plist_diffs": plist_diffs,
        "macho_archs_match": arch_match,
        "xcodebuild_archs": a["macho_archs"],
        "xcloom_archs": b["macho_archs"],
        "frameworks_match": fw_match,
        "appexes_match": appex_match,
        "assets_car_xcodebuild": a["assets_car"],
        "assets_car_xcloom": b["assets_car"],
        "debug_dylib_xcodebuild": a["has_debug_dylib"],
        "debug_dylib_xcloom": b["has_debug_dylib"],
        "codesign_xcodebuild": a["codesign_status"],
        "codesign_xcloom": b["codesign_status"],
        "file_count_xcodebuild": a["file_count"],
        "file_count_xcloom": b["file_count"],
        "file_tree_only_xcodebuild_count": len(only_xb),
        "file_tree_only_xcloom_count": len(only_xc),
        "file_tree_only_xcodebuild_sample": only_xb[:10],
        "file_tree_only_xcloom_sample": only_xc[:10],
    }
