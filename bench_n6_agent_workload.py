#!/usr/bin/env python3
"""Experiment N6: Closed-loop multi-agent development workload & Mac saturation benchmark.

Fair engine matrix (Apple-only defaults to E0,E1; optional --xcloom-bin adds E2):
  E0  xcodebuild_default        Out-of-the-box xcodebuild, empty DerivedData on fresh worktrees
  E1  xcodebuild_tuned          S8 shared CAS + prefix maps + shared SDK/module caches +
                                COMPILER_INDEX_STORE_ENABLE=NO + ENABLE_DEBUG_DYLIB=NO + remarks OFF
  E1b xcodebuild_tuned_jobs     E1 + -jobs max(2, ceil(ncpu/A))
  E2  xcloom_direct             Shared XCLOOM_LOCAL_CACHE_DIR + per-slot XCLOOM_LOCAL_DERIVED_DATA_DIR
                                + XCLOOM_NO_GLOBAL_CAS=1 + --no-warm-slots + strict JSON verification
  E2b xcloom_direct_apple_actool E2 + XCLOOM_DIRECT_USE_RUST_CAR=0 (isolates Rust CAR vs Apple actool)

Steady-state queueing protocol:
  1. Warmup [0, W): full closed-loop load (events excluded from steady-state stats)
  2. Measurement [W, W+M):
     - steady_goodput = ok_finished_in_M / M * 3600
     - latency (p50/p90/p95/max + bootstrap CI) computed over builds STARTED in [W, W+M)
  3. Non-draining tail completion: agents keep issuing uncounted background load until
     every measured build completes (prevents drain-concurrency distortion & right-censoring).
  4. Little's Law self-check (A ~= X * mean_cycle_s), relative per-action SLO (p90 > 2x A=1),
     distinct real-diff commits for fresh_worktree, typed edits (E1/E2/E3 + cross-module multi_edit),
     nestable per-agent seed, and 1 Hz Apple Silicon telemetry (host_processor_info P/E split,
     proc_pid_rusage phys_footprint, vm_stat pageout/compression rates, memorystatus pressure,
     pmset thermal, iostat -d disk MB/s, and os.wait4 per-build CPU seconds).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import ctypes
import hashlib
import json
import math
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_common import (
    DEFAULT_IDLE_SUSTAIN_S,
    DEFAULT_MAX_LOAD,
    EDIT_E1_BODY_ONLY,
    EDIT_E2_INTERNAL_SIG,
    EDIT_E3_STORED_PROPERTY,
    EDIT_E4_CROSS_SPM_PUBLIC,
    ContaminationMonitor,
    add_worktree,
    apply_typed_edit,
    build_xcodebuild_cmd,
    check_resume_provenance,
    clone_source_packages,
    collect_host_env,
    collect_project_metrics,
    compare_app_bundles,
    compute_cpu_busy_from_ticks,
    compute_provenance,
    checked_xcode_app,
    find_local_spm_swift_file,
    load_presets,
    prepare_repo_checkout,
    read_apple_silicon_perf_tiers,
    read_per_cpu_ticks,
    read_thermal_state,
    run_git,
    run_xcloom_direct,
    run_xcodebuild_timed,
    sanitize_host_paths,
    sanitize_obj_paths,
    seed_source_packages,
    strip_local_app_path,
    summarize_series,
    tuned_xcodebuild_settings,
    wait_for_idle,
    write_xcloom_fallback_config,
    xcode_env,
)

ACTION_SINGLE_EDIT = "single_edit"
ACTION_MULTI_EDIT = "multi_edit"
ACTION_FRESH_WORKTREE = "fresh_worktree"
ACTION_KINDS = (ACTION_SINGLE_EDIT, ACTION_MULTI_EDIT, ACTION_FRESH_WORKTREE)

TYPED_SINGLE_EDITS = (EDIT_E1_BODY_ONLY, EDIT_E2_INTERNAL_SIG, EDIT_E3_STORED_PROPERTY)

ENGINE_SPECS = {
    "E0": "xcodebuild_default",
    "E1": "xcodebuild_tuned",
    "E1b": "xcodebuild_tuned_jobs",
    "E2": "xcloom_direct",
    "E2b": "xcloom_direct_apple_actool",
}

BUILD_TELEMETRY_BASENAMES = frozenset({
    "xcodebuild",
    "SWBBuildService",
    "swift-frontend",
    "swift-driver",
    "swiftc",
    "clang",
    "clang-stat-cache",
    "ld",
    "ld-prime",
    "libtool",
    "lipo",
    "actool",
    "ibtool",
    "metal",
    "metallib",
    "dsymutil",
    "codesign",
    "swift-build",
    "xcloom",
    "xcloom-cas",
})

_SECONDARY_SKIP_DIRS = frozenset({
    ".git", "Pods", "Carthage", "DerivedData", "SourcePackages",
    ".build", "node_modules", ".swiftpm",
})
_SECONDARY_BAD_TOKENS = ("Tests", "UITests", "tvOS", "macOS", "Watch", "Widget", "Extension")


# ---------------------------------------------------------------------------
# Pure nestable deterministic schedule & edit-target selection
# ---------------------------------------------------------------------------

def _agent_seed_int(seed: int, agent_id: int) -> int:
    """Nestable per-agent seed (independent of agent_count so A=4 is a strict prefix of A=8)."""
    digest = hashlib.sha256(f"n6-v2:{seed}:{agent_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:16], "big")


@dataclass(frozen=True)
class ScheduledAction:
    step: int
    action_kind: str
    edit_kind: str
    think_after_s: float
    fresh_commit_idx: int

    def edit_tag(self, agent_id: int) -> str:
        # Engine and concurrency belong in the report. Both change generated
        # Swift identifiers if included in the source tag.
        return f"i{agent_id}_s{self.step}"


class DeterministicAgentSchedule:
    """Nestable per-agent seeded PRNG replaying identical action/think streams across engines & A."""

    def __init__(
        self,
        seed: int,
        agent_count: int,
        agent_id: int,
        mean_think_s: float,
        fresh_prob: float = 0.15,
    ) -> None:
        self._rng = random.Random(_agent_seed_int(seed, agent_id))
        self._mean_think_s = max(0.0, float(mean_think_s))
        self._fresh_prob = min(0.5, max(0.0, float(fresh_prob)))
        # Keep 60:25 single:multi ratio across the remaining (1 - fresh_prob) probability mass.
        non_fresh = 1.0 - self._fresh_prob
        self._single_thresh = non_fresh * (0.60 / 0.85)
        self._multi_thresh = non_fresh
        self._step = 0

        u_init = self._rng.random()
        if self._mean_think_s > 0.0:
            slot_u = (agent_id + u_init) / max(1, agent_count)
            self.initial_offset_s = round(slot_u * self._mean_think_s, 4)
        else:
            self.initial_offset_s = 0.0

    def next_action(self) -> ScheduledAction:
        u = self._rng.random()
        if u < self._single_thresh:
            kind = ACTION_SINGLE_EDIT
            edit_kind = TYPED_SINGLE_EDITS[self._step % len(TYPED_SINGLE_EDITS)]
        elif u < self._multi_thresh:
            kind = ACTION_MULTI_EDIT
            edit_kind = EDIT_E2_INTERNAL_SIG
        else:
            kind = ACTION_FRESH_WORKTREE
            edit_kind = "commit_diff"

        fresh_idx = self._rng.randrange(0, 1024)
        if self._mean_think_s > 0.0:
            think_s = round(self._rng.expovariate(1.0 / self._mean_think_s), 4)
        else:
            self._rng.random()
            think_s = 0.0

        action = ScheduledAction(
            step=self._step,
            action_kind=kind,
            edit_kind=edit_kind,
            think_after_s=think_s,
            fresh_commit_idx=fresh_idx,
        )
        self._step += 1
        return action


def select_secondary_edit_file(wt_path: Path, preset: dict[str, Any]) -> Path:
    """Deterministically select a distinct second Swift file (prefers cross-module local SPM package)."""
    explicit = preset.get("multi_edit_file")
    if explicit:
        cand = Path(explicit)
        if (wt_path / cand).is_file():
            return cand

    primary = Path(preset["edit_file"])
    spm_file = find_local_spm_swift_file(wt_path, exclude_rel=primary)
    if spm_file is not None:
        return spm_file

    pbx_txt = ""
    cpath = wt_path / preset["container_path"]
    if preset.get("container_kind") == "project" and (cpath / "project.pbxproj").is_file():
        try:
            pbx_txt = (cpath / "project.pbxproj").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pbx_txt = ""

    search_roots: list[Path] = []
    if len(primary.parts) > 1 and (wt_path / primary.parts[0]).is_dir():
        search_roots.append(wt_path / primary.parts[0])
    search_roots.append(wt_path)

    for root_dir in search_roots:
        buckets: list[list[Path]] = [[], [], [], []]
        for root, dirs, files in os.walk(root_dir):
            dirs[:] = sorted(
                d for d in dirs
                if d not in _SECONDARY_SKIP_DIRS and not any(tok in d for tok in _SECONDARY_BAD_TOKENS)
            )
            for fname in sorted(files):
                if not fname.endswith(".swift") or fname == "Package.swift":
                    continue
                if any(tok in fname for tok in ("Tests", "UITests", "tvOS", "macOS", "Watch")):
                    continue
                rel = Path(root, fname).relative_to(wt_path)
                if rel == primary:
                    continue
                in_pbx = bool(pbx_txt) and (fname in pbx_txt)
                diff_dir = rel.parent != primary.parent
                if diff_dir and in_pbx:
                    buckets[0].append(rel)
                elif (not diff_dir) and in_pbx:
                    buckets[1].append(rel)
                elif diff_dir:
                    buckets[2].append(rel)
                else:
                    buckets[3].append(rel)
        for bucket in buckets:
            if bucket:
                return bucket[0]

    raise RuntimeError(f"Could not locate a secondary Swift file distinct from {primary} in {wt_path}")


def is_cross_module_secondary(wt_path: Path, primary_rel: Path, secondary_rel: Path) -> bool:
    """Return True if secondary_rel lives inside a local SwiftPM Package.swift subtree distinct from primary."""
    cur = (wt_path / secondary_rel).parent
    root = wt_path.resolve()
    while cur.resolve() != root and cur != cur.parent:
        if (cur / "Package.swift").is_file():
            return not str((wt_path / primary_rel).resolve()).startswith(str(cur.resolve()) + os.sep)
        cur = cur.parent
    return False


def prepare_fresh_commit_pool(
    *,
    base_repo: Path,
    preset_name: str,
    preset: dict[str, Any],
    secondary_rel: Path,
    home_dir: Path,
    real_prs_path: Path | None = None,
    pool_size: int = 8,
) -> list[str]:
    """Build a pool of distinct commits for fresh_worktree turnover (never replaying identical base commit)."""
    shas: list[str] = []
    # 1. Reuse any matching real_prs.json commits already present in base_repo
    if real_prs_path and real_prs_path.is_file():
        try:
            prs = json.loads(real_prs_path.read_text(encoding="utf-8"))
            for pr in prs:
                if pr.get("preset") != preset_name:
                    continue
                for key in ("base_sha", "merge_sha"):
                    cand = pr.get(key)
                    if isinstance(cand, str) and len(cand) == 40 and cand != preset["commit"] and cand not in shas:
                        rc = subprocess.run(
                            ["git", "-C", str(base_repo), "cat-file", "-e", f"{cand}^{{commit}}"],
                            capture_output=True,
                        ).returncode
                        if rc == 0:
                            shas.append(cand)
        except Exception:
            pass

    # 2. Synthesize deterministic distinct-diff commits branching off preset["commit"] so offline runs work too
    if len(shas) < pool_size:
        tmp_wt = base_repo.parent / f".n6-commit-gen-{preset_name}"
        if tmp_wt.exists():
            shutil.rmtree(tmp_wt)
        try:
            run_git(["worktree", "prune"], home_dir, cwd=base_repo)
            run_git(["worktree", "add", "--quiet", "--detach", str(tmp_wt), preset["commit"]], home_dir, cwd=base_repo)
            prim_path = tmp_wt / preset["edit_file"]
            sec_path = tmp_wt / secondary_rel
            prim_base = prim_path.read_text(encoding="utf-8")
            sec_base = sec_path.read_text(encoding="utf-8")
            cross_mod = is_cross_module_secondary(tmp_wt, Path(preset["edit_file"]), secondary_rel)

            idx = 0
            while len(shas) < pool_size:
                run_git(["checkout", "--quiet", "--force", preset["commit"]], home_dir, cwd=tmp_wt)
                edit_k = TYPED_SINGLE_EDITS[idx % len(TYPED_SINGLE_EDITS)]
                apply_typed_edit(prim_path, prim_base, f"fresh_pr_{idx}_p", edit_k)
                if idx % 2 == 1:
                    sec_kind = EDIT_E4_CROSS_SPM_PUBLIC if cross_mod else EDIT_E2_INTERNAL_SIG
                    apply_typed_edit(sec_path, sec_base, f"fresh_pr_{idx}_s", sec_kind)
                run_git(["add", str(preset["edit_file"]), str(secondary_rel)], home_dir, cwd=tmp_wt)
                run_git(
                    [
                        "-c", "user.name=bench", "-c", "user.email=bench@localhost",
                        "commit", "--quiet", "-m", f"bench-n6 fresh PR variant {idx}",
                    ],
                    home_dir,
                    cwd=tmp_wt,
                )
                new_sha = run_git(["rev-parse", "HEAD"], home_dir, cwd=tmp_wt).stdout.strip()
                shas.append(new_sha)
                idx += 1
        finally:
            shutil.rmtree(tmp_wt, ignore_errors=True)
            try:
                run_git(["worktree", "prune"], home_dir, cwd=base_repo)
            except Exception:
                pass
    return shas


# ---------------------------------------------------------------------------
# Pure macOS host telemetry parsers (tested on real macOS 26.6.2 outputs)
# ---------------------------------------------------------------------------

_PAGE_SIZE_RE = re.compile(r"page size of (\d+) bytes")
_VM_STAT_LINE_RE = re.compile(r'^"?([^":]+)"?:\s+(\d+)\.?$')
_SWAP_PAIR_RE = re.compile(r"\b(total|used|free)\s*=\s*([\d.]+)([KMGTB]?)\b", re.IGNORECASE)

_UNIT_TO_MIB = {
    "B": 1.0 / (1024.0 * 1024.0),
    "K": 1.0 / 1024.0,
    "M": 1.0,
    "G": 1024.0,
    "T": 1024.0 * 1024.0,
    "": 1.0,
}


def parse_vm_stat(text: str) -> dict[str, Any]:
    """Parse macOS `vm_stat` output into MiB memory counters and cumulative paging counters."""
    m_ps = _PAGE_SIZE_RE.search(text)
    page_size = int(m_ps.group(1)) if m_ps else 16384
    counts: dict[str, int] = {}
    for raw in text.splitlines():
        m = _VM_STAT_LINE_RE.match(raw.strip())
        if m:
            counts[m.group(1).strip()] = int(m.group(2))

    def to_mib(key: str) -> float | None:
        if key not in counts:
            return None
        return round((counts[key] * page_size) / (1024.0 * 1024.0), 2)

    return {
        "page_size_bytes": page_size,
        "host_free_mib": to_mib("Pages free"),
        "host_active_mib": to_mib("Pages active"),
        "host_wired_mib": to_mib("Pages wired down"),
        "host_compressed_mib": to_mib("Pages occupied by compressor"),
        "compressions": counts.get("Compressions"),
        "decompressions": counts.get("Decompressions"),
        "pageins": counts.get("Pageins"),
        "pageouts": counts.get("Pageouts"),
        "swapins": counts.get("Swapins"),
        "swapouts": counts.get("Swapouts"),
    }


def parse_swapusage(text: str) -> dict[str, float | None]:
    """Parse `sysctl vm.swapusage` output into MiB values."""
    out: dict[str, float | None] = {
        "swap_total_mib": None,
        "swap_used_mib": None,
        "swap_free_mib": None,
    }
    for key, num_s, unit in _SWAP_PAIR_RE.findall(text):
        mult = _UNIT_TO_MIB.get(unit.upper(), 1.0)
        out[f"swap_{key.lower()}_mib"] = round(float(num_s) * mult, 2)
    return out


def parse_iostat_cpu(text: str) -> dict[str, float | None]:
    """Parse `iostat -n 0 -c 2 -w 1` output; uses the last (1s delta) numeric row."""
    numeric_rows: list[list[float]] = []
    for raw in text.splitlines():
        parts = raw.strip().split()
        if len(parts) < 6:
            continue
        try:
            vals = [float(x) for x in parts[-6:]]
        except ValueError:
            continue
        numeric_rows.append(vals)

    if not numeric_rows:
        return {
            "cpu_user_pct": None,
            "cpu_sys_pct": None,
            "cpu_idle_pct": None,
            "cpu_used_pct": None,
            "iostat_load_1m": None,
        }

    us, sy, idle, l1, _l5, _l15 = numeric_rows[-1]
    used = round(min(100.0, max(0.0, us + sy)), 1)
    return {
        "cpu_user_pct": round(us, 1),
        "cpu_sys_pct": round(sy, 1),
        "cpu_idle_pct": round(idle, 1),
        "cpu_used_pct": used,
        "iostat_load_1m": round(l1, 2),
    }


def parse_iostat_disk(text: str) -> dict[str, float | None]:
    """Parse `iostat -d -c 2 -w 1` (sum across disks on the last 1s-delta row)."""
    rows: list[list[float]] = []
    for raw in text.splitlines():
        parts = raw.strip().split()
        if len(parts) < 3 or len(parts) % 3 != 0:
            continue
        try:
            vals = [float(x) for x in parts]
        except ValueError:
            continue
        rows.append(vals)
    if not rows:
        return {"disk_tps": None, "disk_mb_per_s": None}
    last = rows[-1]
    tps = sum(last[i + 1] for i in range(0, len(last), 3))
    mb_s = sum(last[i + 2] for i in range(0, len(last), 3))
    return {"disk_tps": round(tps, 1), "disk_mb_per_s": round(mb_s, 2)}


def parse_ps_build_rss(
    text: str,
    basenames: frozenset[str] = BUILD_TELEMETRY_BASENAMES,
) -> dict[str, Any]:
    """Parse active compiler/linker/build processes from `ps -Ao pid,rss,pcpu,comm`."""
    total_kib = 0
    total_pcpu = 0.0
    proc_pids: list[int] = []
    for line in text.splitlines()[1:]:
        parts = line.strip().split(None, 3)
        if len(parts) != 4:
            continue
        try:
            pid = int(parts[0])
            rss_kib = int(parts[1])
            pcpu = float(parts[2])
        except ValueError:
            continue
        base = os.path.basename(parts[3])
        if base in basenames:
            total_kib += rss_kib
            total_pcpu += pcpu
            proc_pids.append(pid)
    return {
        "build_rss_mib": round(total_kib / 1024.0, 2),
        "build_pcpu_sum": round(total_pcpu, 1),
        "build_proc_count": len(proc_pids),
        "build_pids": proc_pids,
    }


class _RusageInfoV4(ctypes.Structure):
    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64),
        ("ri_system_time", ctypes.c_uint64),
        ("ri_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_interrupt_wkups", ctypes.c_uint64),
        ("ri_pageins", ctypes.c_uint64),
        ("ri_wired_size", ctypes.c_uint64),
        ("ri_resident_size", ctypes.c_uint64),
        ("ri_phys_footprint", ctypes.c_uint64),
        ("ri_proc_start_abstime", ctypes.c_uint64),
        ("ri_proc_exit_abstime", ctypes.c_uint64),
        ("ri_child_user_time", ctypes.c_uint64),
        ("ri_child_system_time", ctypes.c_uint64),
        ("ri_child_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_child_interrupt_wkups", ctypes.c_uint64),
        ("ri_child_pageins", ctypes.c_uint64),
        ("ri_child_elapsed_abstime", ctypes.c_uint64),
        ("ri_diskio_bytesread", ctypes.c_uint64),
        ("ri_diskio_byteswritten", ctypes.c_uint64),
        ("ri_cpu_time_qos_default", ctypes.c_uint64),
        ("ri_cpu_time_qos_maintenance", ctypes.c_uint64),
        ("ri_cpu_time_qos_background", ctypes.c_uint64),
        ("ri_cpu_time_qos_utility", ctypes.c_uint64),
        ("ri_cpu_time_qos_legacy", ctypes.c_uint64),
        ("ri_cpu_time_qos_user_initiated", ctypes.c_uint64),
        ("ri_cpu_time_qos_user_interactive", ctypes.c_uint64),
        ("ri_billed_system_time", ctypes.c_uint64),
        ("ri_serviced_system_time", ctypes.c_uint64),
        ("ri_logical_writes", ctypes.c_uint64),
        ("ri_lifetime_max_phys_footprint", ctypes.c_uint64),
        ("ri_instructions", ctypes.c_uint64),
        ("ri_cycles", ctypes.c_uint64),
        ("ri_billed_energy", ctypes.c_uint64),
        ("ri_serviced_energy", ctypes.c_uint64),
        ("ri_interval_max_phys_footprint", ctypes.c_uint64),
        ("ri_runnable_time", ctypes.c_uint64),
    ]


def sum_phys_footprint_mib(pids: list[int]) -> float | None:
    """Sum macOS proc_pid_rusage(RUSAGE_INFO_V4) phys_footprint across pids without double-counting shared pages."""
    if sys.platform != "darwin" or not pids:
        return 0.0 if sys.platform == "darwin" else None
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    except Exception:
        return None
    total_bytes = 0
    ru = _RusageInfoV4()
    for pid in pids:
        if libc.proc_pid_rusage(int(pid), 4, ctypes.byref(ru)) == 0:
            total_bytes += int(ru.ri_phys_footprint)
    return round(total_bytes / (1024.0 * 1024.0), 2)


# ---------------------------------------------------------------------------
# Pure saturation classification & closed-loop queueing summarization
# ---------------------------------------------------------------------------

def classify_saturation(
    *,
    logical_cpus: int,
    cpu_used_median: float | None,
    cpu_used_p95: float | None,
    p_core_busy_median: float | None = None,
    load_1m_max: float | None,
    swap_delta_mib_max: float | None,
    swapouts_per_s_max: float | None = None,
    vm_pressure_level_max: int | None = None,
    thermal_throttled: bool = False,
    relative_slo_breached_actions: list[str] | None = None,
    p95_wall_s: float | None = None,
    fallback_absolute_slo_s: float | None = None,
    fail_count: int = 0,
) -> dict[str, Any]:
    """Classify hardware/SLO walls using Apple Silicon-accurate signals & relative per-action SLOs."""
    cpus = max(1, int(logical_cpus))
    rq_threshold = round(2.0 * cpus, 1)
    flags: list[str] = []

    ram_hit = (
        (vm_pressure_level_max is not None and vm_pressure_level_max >= 2)
        or (swapouts_per_s_max is not None and swapouts_per_s_max > 0.0)
        or (swap_delta_mib_max is not None and swap_delta_mib_max > 256.0)
    )
    if ram_hit:
        flags.append("ram_pressure")
    if thermal_throttled:
        flags.append("thermal_throttled")
    if (
        (cpu_used_median is not None and cpu_used_median >= 85.0)
        or (cpu_used_p95 is not None and cpu_used_p95 >= 95.0)
        or (p_core_busy_median is not None and p_core_busy_median >= 90.0)
    ):
        flags.append("cpu_saturated")
    if load_1m_max is not None and load_1m_max > rq_threshold:
        flags.append("runqueue_overloaded")
    if relative_slo_breached_actions:
        flags.append("latency_slo_breached")
    elif fallback_absolute_slo_s is not None and p95_wall_s is not None and p95_wall_s > fallback_absolute_slo_s:
        flags.append("latency_slo_breached")
    if fail_count > 0:
        flags.append("build_failures")

    return {
        "saturated": bool(flags),
        "primary_wall": flags[0] if flags else "none",
        "flags": flags,
        "relative_slo_breached_actions": list(relative_slo_breached_actions or []),
        "thresholds": {
            "cpu_median_pct": 85.0,
            "cpu_p95_pct": 95.0,
            "p_core_median_pct": 90.0,
            "runqueue_load_1m": rq_threshold,
            "relative_p90_multiplier": 2.0,
            "swap_delta_mib": 256.0,
            "vm_pressure_level_warn": 2,
        },
    }


def summarize_n6_window(
    *,
    engine: str,
    agents: int,
    warmup_s: float,
    window_s: float,
    actual_elapsed_s: float,
    think_s: float,
    fresh_prob: float,
    seed: int,
    logical_cpus: int,
    idle_baseline: dict[str, Any],
    events: list[dict[str, Any]],
    samples: list[dict[str, Any]],
    active_builds_max: int,
    baseline_a1: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate steady-state [W, W+M) events & 1 Hz telemetry with Little's Law self-check."""
    measured = [e for e in events if e.get("phase") == "measure"]
    if not measured:
        raise RuntimeError(
            f"N6 closed-loop window ({engine}, A={agents}) produced zero measured builds in [W, W+M); "
            "refusing to record an empty or vacuous result"
        )

    ok_measured = [e for e in measured if e.get("rc") == 0]
    fail_measured = [e for e in measured if e.get("rc") != 0]
    fail_count = len(fail_measured)
    ok_walls = [float(e["wall_s"]) for e in ok_measured]
    wall_stats = summarize_series(ok_walls)

    # Renewal-process unbiased steady-state throughput: completions inside [W, W+M) divided by M.
    m_end = warmup_s + window_s
    completed_in_m = [
        e for e in events
        if e.get("rc") == 0 and warmup_s <= float(e.get("finished_offset_s", -1.0)) <= m_end
    ]
    m_denom = max(float(window_s), 1e-6)
    steady_goodput_hr = round((len(completed_in_m) / m_denom) * 3600.0, 1)
    started_goodput_hr = round((len(ok_measured) / m_denom) * 3600.0, 1)

    # Little's Law check: A ~= throughput_per_s * mean(setup_s + wall_s + retire_s + think_s)
    cycle_times = [
        float(e.get("setup_s", 0.0)) + float(e["wall_s"]) + float(e.get("retire_s", 0.0)) + float(e.get("think_s", 0.0))
        for e in measured
    ]
    mean_cycle_s = round(statistics.mean(cycle_times), 3) if cycle_times else None
    rate_all_per_s = len(measured) / m_denom
    littles_expected_a = round(rate_all_per_s * mean_cycle_s, 2) if mean_cycle_s is not None else None
    littles_err_pct = (
        round(abs(littles_expected_a - agents) / max(1, agents) * 100.0, 1)
        if littles_expected_a is not None
        else None
    )

    by_action: dict[str, dict[str, Any]] = {}
    breached_actions: list[str] = []
    a1_by_action = (baseline_a1 or {}).get("by_action_kind", {})

    for kind in ACTION_KINDS:
        k_events = [e for e in measured if e.get("action_kind") == kind]
        k_ok = [e for e in k_events if e.get("rc") == 0]
        k_fail = [e for e in k_events if e.get("rc") != 0]
        k_wall = summarize_series([float(e["wall_s"]) for e in k_ok])
        a1_p90 = a1_by_action.get(kind, {}).get("wall_s", {}).get("p90")
        ratio_vs_a1 = (
            round(k_wall["p90"] / a1_p90, 2)
            if (k_wall["p90"] is not None and a1_p90 is not None and a1_p90 > 0)
            else None
        )
        if ratio_vs_a1 is not None and ratio_vs_a1 > 2.0 and agents > 1:
            breached_actions.append(kind)
        by_action[kind] = {
            "count": len(k_events),
            "ok_count": len(k_ok),
            "fail_count": len(k_fail),
            "wall_s": k_wall,
            "fail_wall_s": summarize_series([float(e["wall_s"]) for e in k_fail]),
            "setup_s": summarize_series([float(e.get("setup_s", 0.0)) for e in k_events]),
            "retire_s": summarize_series([float(e.get("retire_s", 0.0)) for e in k_events]),
            "p90_ratio_vs_a1": ratio_vs_a1,
        }

    # Filter telemetry samples to steady-state measurement interval [W, W+M] (fallback to all if short test)
    steady_samples = [s for s in samples if warmup_s <= float(s.get("t_s", 0.0)) <= m_end] or samples

    cpu_stats = summarize_series([s["cpu_used_pct"] for s in steady_samples if s.get("cpu_used_pct") is not None])
    p_core_stats = summarize_series([s["p_core_busy_pct"] for s in steady_samples if s.get("p_core_busy_pct") is not None])
    e_core_stats = summarize_series([s["e_core_busy_pct"] for s in steady_samples if s.get("e_core_busy_pct") is not None])
    load_stats = summarize_series([s["load_1m"] for s in steady_samples if s.get("load_1m") is not None])
    rss_stats = summarize_series([s["build_rss_mib"] for s in steady_samples if s.get("build_rss_mib") is not None])
    fp_stats = summarize_series([s["build_phys_footprint_mib"] for s in steady_samples if s.get("build_phys_footprint_mib") is not None])
    disk_stats = summarize_series([s["disk_mb_per_s"] for s in steady_samples if s.get("disk_mb_per_s") is not None])

    swap_vals = [float(s["swap_used_mib"]) for s in steady_samples if s.get("swap_used_mib") is not None]
    comp_vals = [float(s["host_compressed_mib"]) for s in steady_samples if s.get("host_compressed_mib") is not None]
    pageout_rates = [float(s["pageouts_per_s"]) for s in steady_samples if s.get("pageouts_per_s") is not None]
    swapout_rates = [float(s["swapouts_per_s"]) for s in steady_samples if s.get("swapouts_per_s") is not None]
    comp_rates = [float(s["compressions_per_s"]) for s in steady_samples if s.get("compressions_per_s") is not None]
    vm_pressures = [int(s["vm_pressure_level"]) for s in steady_samples if s.get("vm_pressure_level") is not None]
    thermal_throttled = any(s.get("thermal_nominal") is False for s in steady_samples)

    base_swap = idle_baseline.get("swap_used_mib")
    swap_used_max = round(max(swap_vals), 2) if swap_vals else None
    swap_delta_max = (
        round(max(0.0, swap_used_max - float(base_swap)), 2)
        if swap_used_max is not None and base_swap is not None
        else None
    )
    comp_max = round(max(comp_vals), 2) if comp_vals else None
    swapouts_rate_max = round(max(swapout_rates), 2) if swapout_rates else None
    pageouts_rate_max = round(max(pageout_rates), 2) if pageout_rates else None
    vm_pressure_max = max(vm_pressures) if vm_pressures else None

    sat = classify_saturation(
        logical_cpus=logical_cpus,
        cpu_used_median=cpu_stats["median"],
        cpu_used_p95=cpu_stats["p95"],
        p_core_busy_median=p_core_stats["median"],
        load_1m_max=load_stats["max"],
        swap_delta_mib_max=swap_delta_max,
        swapouts_per_s_max=swapouts_rate_max,
        vm_pressure_level_max=vm_pressure_max,
        thermal_throttled=thermal_throttled,
        relative_slo_breached_actions=breached_actions,
        fail_count=fail_count,
    )

    a1_mean_service = (baseline_a1 or {}).get("wall_s", {}).get("mean")
    a1_goodput = (baseline_a1 or {}).get("goodput_builds_per_hour")
    offered_load_lambda = (
        round(agents / (think_s + float(a1_mean_service)), 4)
        if a1_mean_service is not None and (think_s + float(a1_mean_service)) > 0
        else None
    )
    scaling_efficiency = (
        round(steady_goodput_hr / (agents * float(a1_goodput)), 3)
        if (a1_goodput is not None and float(a1_goodput) > 0)
        else (1.0 if agents == 1 and steady_goodput_hr > 0 else None)
    )

    return {
        "engine": engine,
        "agents": agents,
        "warmup_s": round(float(warmup_s), 3),
        "window_s": round(float(window_s), 3),
        "actual_elapsed_s": round(float(actual_elapsed_s), 3),
        "think_s": round(float(think_s), 3),
        "fresh_prob": round(float(fresh_prob), 3),
        "seed": seed,
        "idle_baseline": idle_baseline,
        "completed_total": len(measured),
        "ok_count": len(ok_measured),
        "fail_count": fail_count,
        "completed_within_window_count": len(completed_in_m),
        "warmup_events_count": sum(1 for e in events if e.get("phase") == "warmup"),
        "cooldown_events_count": sum(1 for e in events if e.get("phase") == "cooldown"),
        "goodput_builds_per_hour": steady_goodput_hr,
        "started_goodput_builds_per_hour": started_goodput_hr,
        "offered_load_lambda_per_s": offered_load_lambda,
        "scaling_efficiency": scaling_efficiency,
        "littles_law": {
            "mean_cycle_s": mean_cycle_s,
            "expected_agents": littles_expected_a,
            "error_pct": littles_err_pct,
        },
        "p50_wall_s": wall_stats["median"],
        "p90_wall_s": wall_stats["p90"],
        "p95_wall_s": wall_stats["p95"],
        "max_wall_s": wall_stats["max"],
        "wall_s": wall_stats,
        "cpu_user_s_sum": round(sum(float(e.get("cpu_user_s", 0.0)) for e in measured), 2),
        "cpu_sys_s_sum": round(sum(float(e.get("cpu_sys_s", 0.0)) for e in measured), 2),
        "by_action_kind": by_action,
        "telemetry": {
            "sample_count": len(steady_samples),
            "cpu_used_pct": cpu_stats,
            "p_core_busy_pct": p_core_stats,
            "e_core_busy_pct": e_core_stats,
            "load_1m": load_stats,
            "build_rss_mib": rss_stats,
            "build_phys_footprint_mib": fp_stats,
            "disk_mb_per_s": disk_stats,
            "swap_used_mib_max": swap_used_max,
            "swap_delta_mib_max": swap_delta_max,
            "host_compressed_mib_max": comp_max,
            "pageouts_per_s_max": pageouts_rate_max,
            "swapouts_per_s_max": swapouts_rate_max,
            "compressions_per_s_median": summarize_series(comp_rates)["median"],
            "vm_pressure_level_max": vm_pressure_max,
            "thermal_throttled": thermal_throttled,
            "active_builds_max": active_builds_max,
        },
        "saturation_classification": sat,
        "events": measured,
        "samples": steady_samples,
    }


# ---------------------------------------------------------------------------
# 1 Hz Apple Silicon host telemetry sampler
# ---------------------------------------------------------------------------

def _cmd_out(cmd: list[str], timeout_s: float = 5.0) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        return p.stdout
    except Exception:
        return ""


def _read_sysctl_int(key: str) -> int | None:
    s = _cmd_out(["sysctl", "-n", key], timeout_s=2.0).strip()
    return int(s) if s.isdigit() else None


def collect_host_telemetry_snapshot(
    t_offset_s: float,
    active_builds: int,
    *,
    prev_ticks: list[tuple[int, int, int, int]] | None = None,
    prev_vm: dict[str, Any] | None = None,
    dt_s: float = 1.0,
    p_cores: int | None = None,
    e_cores: int | None = None,
    super_cores: int | None = None,
) -> tuple[dict[str, Any], list[tuple[int, int, int, int]] | None, dict[str, Any]]:
    """Capture one 1 Hz Apple Silicon telemetry snapshot using zero-root macOS interfaces."""
    cur_ticks = read_per_cpu_ticks()
    cpu_info: dict[str, Any]
    if prev_ticks is not None and cur_ticks is not None:
        cpu_info = compute_cpu_busy_from_ticks(
            prev_ticks, cur_ticks, p_core_count=p_cores, e_core_count=e_cores, super_core_count=super_cores
        )
        disk_info = parse_iostat_disk(_cmd_out(["iostat", "-d", "-c", "2", "-w", "1"], timeout_s=4.0))
    else:
        iostat_txt = _cmd_out(["iostat", "-n", "0", "-c", "2", "-w", "1"], timeout_s=4.0)
        cpu_info = {**parse_iostat_cpu(iostat_txt), "p_core_busy_pct": None, "e_core_busy_pct": None, "super_core_busy_pct": None}
        disk_info = {"disk_tps": None, "disk_mb_per_s": None}

    vm = parse_vm_stat(_cmd_out(["vm_stat"], timeout_s=3.0))
    swap = parse_swapusage(_cmd_out(["sysctl", "vm.swapusage"], timeout_s=3.0))
    ps = parse_ps_build_rss(_cmd_out(["ps", "-Ao", "pid,rss,pcpu,comm"], timeout_s=3.0))
    phys_fp = sum_phys_footprint_mib(ps.pop("build_pids", []))
    vm_pressure = _read_sysctl_int("kern.memorystatus_vm_pressure_level")
    vm_level = _read_sysctl_int("kern.memorystatus_level")
    therm = read_thermal_state()
    l1, l5, l15 = os.getloadavg()

    def rate(key: str) -> float | None:
        if prev_vm is None or vm.get(key) is None or prev_vm.get(key) is None or dt_s <= 0:
            return None
        return round(max(0, int(vm[key]) - int(prev_vm[key])) / dt_s, 2)

    snap = {
        "t_s": round(t_offset_s, 2),
        "active_builds": active_builds,
        "load_1m": round(l1, 2),
        "load_5m": round(l5, 2),
        "load_15m": round(l15, 2),
        **cpu_info,
        **vm,
        "pageouts_per_s": rate("pageouts"),
        "swapouts_per_s": rate("swapouts"),
        "compressions_per_s": rate("compressions"),
        "decompressions_per_s": rate("decompressions"),
        "vm_pressure_level": vm_pressure,
        "vm_memory_level_pct": vm_level,
        "thermal_nominal": therm["nominal"],
        "thermal_speed_limit": therm["cpu_speed_limit"],
        **swap,
        **ps,
        "build_phys_footprint_mib": phys_fp,
        **disk_info,
    }
    return snap, cur_ticks, vm


class HostTelemetrySampler:
    """Background 1 Hz sampler thread recording Apple Silicon CPU, RAM, swap rates, disk, and thermal state."""

    def __init__(self, get_active_builds: Callable[[], int]) -> None:
        self._get_active = get_active_builds
        self._stop = threading.Event()
        self.samples: list[dict[str, Any]] = []
        self._t0 = 0.0
        tiers = read_apple_silicon_perf_tiers()
        self._super_cores = tiers["super_cores"]
        self._p_cores = tiers["perf_cores"]
        self._e_cores = tiers["eff_cores"]
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        prev_ticks = read_per_cpu_ticks()
        prev_vm: dict[str, Any] | None = None
        last_t = self._t0
        while not self._stop.is_set():
            tick_start = time.monotonic()
            dt = max(0.25, tick_start - last_t)
            snap, prev_ticks, prev_vm = collect_host_telemetry_snapshot(
                tick_start - self._t0,
                self._get_active(),
                prev_ticks=prev_ticks,
                prev_vm=prev_vm,
                dt_s=dt,
                p_cores=self._p_cores,
                e_cores=self._e_cores,
                super_cores=self._super_cores,
            )
            last_t = tick_start
            self.samples.append(snap)
            elapsed = time.monotonic() - tick_start
            if elapsed < 0.95:
                self._stop.wait(1.0 - elapsed)

    def __enter__(self) -> "HostTelemetrySampler":
        self._t0 = time.monotonic()
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=6.0)


# ---------------------------------------------------------------------------
# Generic 3-phase closed-loop runner (warmup -> steady measurement -> non-draining completion)
# ---------------------------------------------------------------------------

def run_closed_loop_window(
    *,
    engine: str,
    agents: int,
    warmup_s: float,
    window_s: float,
    think_s: float,
    fresh_prob: float = 0.15,
    seed: int = 42,
    logical_cpus: int = 16,
    execute_action: Callable[[int, ScheduledAction, Callable[[], None], Callable[[], None]], dict[str, Any]],
    sample_baseline: Callable[[], dict[str, Any]],
    start_sampler: Callable[[Callable[[], int]], Any],
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    baseline_a1: dict[str, Any] | None = None,
    cooldown_cap_s: float = 600.0,
) -> dict[str, Any]:
    """Execute one A-agent closed-loop window with warmup + steady measurement + non-draining tail."""
    idle_baseline = sample_baseline()

    lock = threading.Lock()
    active_builds = 0
    active_builds_max = 0
    in_flight_measured = 0
    events: list[dict[str, Any]] = []
    worker_errors: list[BaseException] = []

    def get_active() -> int:
        with lock:
            return active_builds

    t_start = clock_fn()
    measure_start = t_start + warmup_s
    measure_end = measure_start + window_s
    cooldown_hard_end = measure_end + cooldown_cap_s

    def agent_loop(agent_id: int) -> None:
        nonlocal active_builds, active_builds_max, in_flight_measured
        try:
            sched = DeterministicAgentSchedule(seed, agents, agent_id, think_s, fresh_prob=fresh_prob)
            if sched.initial_offset_s > 0.0:
                rem = measure_end - clock_fn()
                if rem <= 0.0:
                    return
                sleep_fn(min(sched.initial_offset_s, rem))

            while True:
                now = clock_fn()
                with lock:
                    still_measured = in_flight_measured > 0
                if now >= measure_end:
                    if not still_measured or now >= cooldown_hard_end:
                        break
                    phase = "cooldown"
                elif now < measure_start:
                    phase = "warmup"
                else:
                    phase = "measure"

                action = sched.next_action()
                if phase == "measure":
                    with lock:
                        in_flight_measured += 1

                active_at_build_start = [0]

                def on_build_start() -> None:
                    nonlocal active_builds, active_builds_max
                    with lock:
                        active_builds += 1
                        active_at_build_start[0] = active_builds
                        if active_builds > active_builds_max:
                            active_builds_max = active_builds

                def on_build_end() -> None:
                    nonlocal active_builds
                    with lock:
                        active_builds = max(0, active_builds - 1)

                started_offset = round(clock_fn() - t_start, 3)
                try:
                    res = execute_action(agent_id, action, on_build_start, on_build_end)
                finally:
                    if phase == "measure":
                        with lock:
                            in_flight_measured = max(0, in_flight_measured - 1)
                finished_offset = round(clock_fn() - t_start, 3)

                event = {
                    "agent_id": agent_id,
                    "step": action.step,
                    "phase": phase,
                    "action_kind": action.action_kind,
                    "edit_kind": action.edit_kind,
                    "started_offset_s": started_offset,
                    "finished_offset_s": finished_offset,
                    "wall_s": round(float(res["wall_s"]), 3),
                    "setup_s": round(float(res.get("setup_s", 0.0)), 3),
                    "retire_s": round(float(res.get("retire_s", 0.0)), 3),
                    "think_s": round(float(action.think_after_s), 3),
                    "rc": int(res["rc"]),
                    "task_count": int(res.get("task_count", 0)),
                    "compiled_files_or_targets": res.get("compiled_files_or_targets"),
                    "cpu_user_s": round(float(res.get("cpu_user_s", 0.0)), 3),
                    "cpu_sys_s": round(float(res.get("cpu_sys_s", 0.0)), 3),
                    "active_at_start": active_at_build_start[0],
                }
                with lock:
                    events.append(event)

                if action.think_after_s > 0.0:
                    now2 = clock_fn()
                    with lock:
                        still_m = in_flight_measured > 0
                    if now2 >= measure_end and not still_m:
                        break
                    sleep_fn(min(action.think_after_s, max(0.0, cooldown_hard_end - now2)))
        except BaseException as exc:  # pragma: no cover - surfaced below
            with lock:
                worker_errors.append(exc)

    with start_sampler(get_active) as sampler:
        with concurrent.futures.ThreadPoolExecutor(max_workers=agents) as ex:
            futs = [ex.submit(agent_loop, i) for i in range(agents)]
            for f in futs:
                f.result()
        actual_elapsed = clock_fn() - t_start
        samples = list(sampler.samples)

    if worker_errors:
        raise worker_errors[0]

    events.sort(key=lambda e: (e["started_offset_s"], e["agent_id"], e["step"]))
    return summarize_n6_window(
        engine=engine,
        agents=agents,
        warmup_s=warmup_s,
        window_s=window_s,
        actual_elapsed_s=actual_elapsed,
        think_s=think_s,
        fresh_prob=fresh_prob,
        seed=seed,
        logical_cpus=logical_cpus,
        idle_baseline=idle_baseline,
        events=events,
        samples=samples,
        active_builds_max=active_builds_max,
        baseline_a1=baseline_a1,
    )


# ---------------------------------------------------------------------------
# Live worktree pool & CLI entrypoint
# ---------------------------------------------------------------------------

@dataclass
class AgentSlot:
    agent_id: int
    gen: int
    wt: Path
    dd: Path
    sp: Path | None
    primary_base: str
    secondary_base: str
    commit_sha: str


def _create_slot(
    *,
    engine_tag: str,
    agent_id: int,
    gen: int,
    app_dir: Path,
    base_repo: Path,
    preset: dict[str, Any],
    home_dir: Path,
    sp_master: Path,
    has_spm: bool,
    secondary_rel: Path,
    git_lock: threading.Lock,
    commit_sha: str | None = None,
) -> AgentSlot:
    wt_path = app_dir / engine_tag / f"wt_{agent_id}_g{gen}"
    dd_path = app_dir / engine_tag / f"dd_{agent_id}_g{gen}"
    sha = commit_sha or preset["commit"]
    with git_lock:
        add_worktree(base_repo, wt_path, preset, home_dir, commit=sha)
    sp_path: Path | None = None
    if has_spm:
        sp_path = dd_path / "SourcePackages"
        clone_source_packages(sp_master, sp_path)
    primary_base = (wt_path / preset["edit_file"]).read_text(encoding="utf-8")
    secondary_base = (wt_path / secondary_rel).read_text(encoding="utf-8")
    return AgentSlot(
        agent_id=agent_id,
        gen=gen,
        wt=wt_path,
        dd=dd_path,
        sp=sp_path,
        primary_base=primary_base,
        secondary_base=secondary_base,
        commit_sha=sha,
    )


def _retire_slot(slot: AgentSlot, base_repo: Path, home_dir: Path, git_lock: threading.Lock) -> None:
    shutil.rmtree(slot.wt, ignore_errors=True)
    shutil.rmtree(slot.dd, ignore_errors=True)
    with git_lock:
        try:
            subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "worktree", "prune"],
                cwd=str(base_repo),
                env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home_dir)},
                capture_output=True,
                check=False,
            )
        except Exception:
            pass


def _run_engine_build(
    *,
    engine_code: str,
    slot: AgentSlot,
    preset: dict[str, Any],
    env: dict[str, str],
    shared_apple_cache: Path,
    xcloom_bin: str | None,
    xc_cache: Path,
    home_dir: Path,
    fb_cfg: Path,
    jobs: int | None,
    timeout_s: float,
) -> dict[str, Any]:
    if engine_code in ("E0", "E1", "E1b"):
        extra_settings: list[str] | None = None
        if engine_code in ("E1", "E1b"):
            extra_settings = tuned_xcodebuild_settings(
                slot.wt, slot.dd, shared_apple_cache,
                remarks=False, disable_index_store=True, disable_debug_dylib=True,
            )
        cmd = build_xcodebuild_cmd(
            preset, slot.wt, slot.dd, slot.sp,
            extra_settings=extra_settings,
            jobs=jobs if engine_code == "E1b" else None,
        )
        res = run_xcodebuild_timed(
            cmd, slot.wt, env,
            monitor_foreign=False, use_file_redirect=True, timeout_s=timeout_s,
        )
        if res["rc"] == 0:
            checked_xcode_app(slot.dd, preset["scheme"])
        return {
            "wall_s": res["wall_s"],
            "rc": res["rc"],
            "task_count": res["summary_task_count"],
            "compiled_files_or_targets": res["compiled_swift_files_count"],
            "cpu_user_s": res["cpu_user_s"],
            "cpu_sys_s": res["cpu_sys_s"],
        }

    assert xcloom_bin is not None
    extra_env = {"XCLOOM_DIRECT_USE_RUST_CAR": "0"} if engine_code == "E2b" else None
    res = run_xcloom_direct(
        xcloom_bin, preset, slot.wt, slot.sp, xc_cache, slot.dd, home_dir, fb_cfg,
        extra_env=extra_env, collect_diagnostics=False, monitor_foreign=False, timeout_s=timeout_s,
    )
    return {
        "wall_s": res["wall_s"],
        "rc": res["rc"],
        "task_count": (res.get("cache_hits") or 0) + (res.get("cache_misses") or 0),
        "compiled_files_or_targets": res.get("compiled_swift_targets"),
        "cpu_user_s": res["cpu_user_s"],
        "cpu_sys_s": res["cpu_sys_s"],
        "app_path_local": res.get("app_path_local"),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--presets-file", default=None)
    ap.add_argument("--presets", default="swiftfin,icecubes")
    ap.add_argument("--engines", default=None, help="Comma-separated subset of E0,E1,E1b,E2,E2b (default: E0,E1[,E2])")
    ap.add_argument("--agents", default="1,4,8,12,16,24")
    ap.add_argument("--warmup-s", type=float, default=120.0)
    ap.add_argument("--window-s", type=float, default=600.0)
    ap.add_argument("--think-s", type=float, default=30.0)
    ap.add_argument("--fresh-prob", type=float, default=0.15)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--build-timeout-s", type=float, default=600.0)
    ap.add_argument("--max-load", type=float, default=DEFAULT_MAX_LOAD)
    ap.add_argument("--idle-sustain-s", type=float, default=DEFAULT_IDLE_SUSTAIN_S)
    ap.add_argument("--no-idle-wait", action="store_true")
    ap.add_argument("--resume", action="store_true", help="Skip completed levels (strict provenance check)")
    ap.add_argument("--work-root", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--project-root", default=None)
    ap.add_argument("--sp-cache-root", default=None)
    ap.add_argument("--xcloom-bin", default=None)
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    presets = load_presets(here, presets_file=args.presets_file)
    selected = [p.strip() for p in args.presets.split(",") if p.strip()]
    unknown = [p for p in selected if p not in presets]
    if unknown:
        ap.error(f"Unknown preset(s) {unknown}")
    agent_levels = sorted(set(int(x.strip()) for x in args.agents.split(",") if x.strip()))
    if not agent_levels or any(a < 1 for a in agent_levels):
        ap.error("--agents must contain positive integers")

    if args.engines:
        engine_codes = [e.strip() for e in args.engines.split(",") if e.strip()]
    else:
        engine_codes = ["E0", "E1"] + (["E2"] if args.xcloom_bin else [])
    for ec in engine_codes:
        if ec not in ENGINE_SPECS:
            ap.error(f"Unknown engine code {ec}; choose from {sorted(ENGINE_SPECS)}")
        if ec in ("E2", "E2b") and not args.xcloom_bin:
            ap.error(f"Engine {ec} requires --xcloom-bin")

    work_root = Path(args.work_root).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    home_dir = work_root / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    proj_root = Path(args.project_root).resolve() if args.project_root else None
    sp_root = Path(args.sp_cache_root).resolve() if args.sp_cache_root else None
    out_json = out_dir / "n6_agent_workload_results.json"

    host_env = collect_host_env(args.xcloom_bin)
    logical_cpus = int(host_env.get("logical_cpus") or os.cpu_count() or 1)
    provenance = compute_provenance(here, args.presets_file, args.xcloom_bin)

    existing_apps: dict[str, Any] = {}
    if args.resume and out_json.is_file():
        prev = json.loads(out_json.read_text(encoding="utf-8"))
        check_resume_provenance(prev, provenance)
        if isinstance(prev.get("apps"), dict):
            existing_apps = prev["apps"]

    eff_warmup_s = max(args.warmup_s, 2.0 * args.think_s) if args.warmup_s > 0 else 0.0
    report: dict[str, Any] = {
        "experiment": "N6_closed_loop_agent_workload",
        "presets_file": provenance["presets_file"],
        "provenance": provenance,
        "host": host_env,
        "engines": {ec: ENGINE_SPECS[ec] for ec in engine_codes},
        "agent_levels": agent_levels,
        "warmup_s": eff_warmup_s,
        "window_s": args.window_s,
        "think_s": args.think_s,
        "fresh_prob": args.fresh_prob,
        "seed": args.seed,
        "apps": dict(existing_apps),
    }

    for name in selected:
        preset = presets[name]
        print(
            f"\n=== [N6] {name} (engines={engine_codes}, A={agent_levels}, "
            f"warmup={eff_warmup_s}s, window={args.window_s}s, think={args.think_s}s, fresh={args.fresh_prob}) ===",
            file=sys.stderr,
            flush=True,
        )
        app_dir = work_root / "n6" / name
        base_repo = prepare_repo_checkout(name, preset, work_root / "repos", home_dir, proj_root)
        env = xcode_env()
        git_lock = threading.Lock()

        sp_master = app_dir / "sp-master"
        probe_wt = app_dir / "probe_wt"
        with git_lock:
            add_worktree(base_repo, probe_wt, preset, home_dir)
        has_spm = seed_source_packages(name, preset, probe_wt, sp_master, home_dir, sp_root)
        secondary_rel = select_secondary_edit_file(probe_wt, preset)
        cross_module = is_cross_module_secondary(probe_wt, Path(preset["edit_file"]), secondary_rel)
        project_metrics = collect_project_metrics(probe_wt, preset, sp_master if has_spm else None)
        shutil.rmtree(probe_wt, ignore_errors=True)

        fresh_commits = prepare_fresh_commit_pool(
            base_repo=base_repo,
            preset_name=name,
            preset=preset,
            secondary_rel=secondary_rel,
            home_dir=home_dir,
            real_prs_path=here / "real_prs.json",
        )
        print(
            f"[N6 {name}] secondary={secondary_rel} (cross_module={cross_module}), "
            f"fresh_commit_pool={len(fresh_commits)} distinct commits",
            file=sys.stderr,
            flush=True,
        )

        app_entry = report["apps"].setdefault(
            name,
            {
                "project_metrics": project_metrics,
                "edit_file": preset["edit_file"],
                "secondary_edit_file": str(secondary_rel),
                "secondary_is_cross_module": cross_module,
                "fresh_commit_pool_count": len(fresh_commits),
                "levels": {},
            },
        )
        fb_cfg = write_xcloom_fallback_config(preset, app_dir / "fallback.xcloom.json")
        a1_baselines: dict[str, dict[str, Any]] = {}

        # Interleave engines in ABBA order per agent level to neutralize thermal/drift bias
        for lvl_idx, agent_count in enumerate(agent_levels):
            lvl_key = str(agent_count)
            lvl_entry = app_entry["levels"].setdefault(lvl_key, {})
            ordered_engines = list(engine_codes) if (lvl_idx % 2 == 0) else list(reversed(engine_codes))
            jobs_n = max(2, math.ceil(logical_cpus / agent_count))

            for ec in ordered_engines:
                eng_name = ENGINE_SPECS[ec]
                if args.resume and isinstance(lvl_entry.get(eng_name), dict) and "goodput_builds_per_hour" in lvl_entry[eng_name]:
                    if agent_count == 1:
                        a1_baselines[eng_name] = lvl_entry[eng_name]
                    print(f"  [N6 {name} {ec}/{eng_name} A={agent_count}] resumed", file=sys.stderr, flush=True)
                    continue

                run_tag = f"{ec}_A{agent_count}"
                shared_apple = app_dir / f"apple_shared_{run_tag}"
                xc_cache = app_dir / f"xc_cache_{run_tag}"
                slots: dict[int, AgentSlot] = {}
                try:
                    print(
                        f"  [N6 {name} {ec}/{eng_name} A={agent_count}] pre-warming {agent_count} worktree(s)...",
                        file=sys.stderr,
                        flush=True,
                    )
                    for i in range(agent_count):
                        slots[i] = _create_slot(
                            engine_tag=run_tag,
                            agent_id=i,
                            gen=0,
                            app_dir=app_dir,
                            base_repo=base_repo,
                            preset=preset,
                            home_dir=home_dir,
                            sp_master=sp_master,
                            has_spm=has_spm,
                            secondary_rel=secondary_rel,
                            git_lock=git_lock,
                        )
                    w0 = _run_engine_build(
                        engine_code=ec, slot=slots[0], preset=preset, env=env,
                        shared_apple_cache=shared_apple, xcloom_bin=args.xcloom_bin,
                        xc_cache=xc_cache, home_dir=home_dir, fb_cfg=fb_cfg,
                        jobs=jobs_n, timeout_s=args.build_timeout_s,
                    )
                    if w0["rc"] != 0:
                        lvl_entry[eng_name] = {"error": f"warm slot 0 failed rc={w0['rc']}"}
                        out_json.write_text(json.dumps(report, indent=2), encoding="utf-8")
                        continue
                    if agent_count > 1:
                        warm_fails: list[tuple[int, int]] = []
                        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                            futs = {
                                ex.submit(
                                    _run_engine_build,
                                    engine_code=ec, slot=slots[i], preset=preset, env=env,
                                    shared_apple_cache=shared_apple, xcloom_bin=args.xcloom_bin,
                                    xc_cache=xc_cache, home_dir=home_dir, fb_cfg=fb_cfg,
                                    jobs=jobs_n, timeout_s=args.build_timeout_s,
                                ): i
                                for i in range(1, agent_count)
                            }
                            for fut, idx in futs.items():
                                wr = fut.result()
                                if wr["rc"] != 0:
                                    warm_fails.append((idx, wr["rc"]))
                        if warm_fails:
                            lvl_entry[eng_name] = {"error": f"warm slots failed: {warm_fails[:5]}"}
                            out_json.write_text(json.dumps(report, indent=2), encoding="utf-8")
                            continue

                    if not args.no_idle_wait:
                        wait_for_idle(
                            args.max_load, True,
                            label=f"N6/{name}/{ec}/A={agent_count}",
                            sustain_idle_s=args.idle_sustain_s,
                        )

                    def execute_action(
                        agent_id: int,
                        action: ScheduledAction,
                        on_build_start: Callable[[], None],
                        on_build_end: Callable[[], None],
                    ) -> dict[str, Any]:
                        slot = slots[agent_id]
                        tag = action.edit_tag(agent_id)
                        setup_s = 0.0
                        retire_s = 0.0
                        old_slot: AgentSlot | None = None

                        if action.action_kind == ACTION_SINGLE_EDIT:
                            apply_typed_edit(slot.wt / preset["edit_file"], slot.primary_base, tag, action.edit_kind)
                        elif action.action_kind == ACTION_MULTI_EDIT:
                            apply_typed_edit(slot.wt / preset["edit_file"], slot.primary_base, f"{tag}_p", EDIT_E2_INTERNAL_SIG)
                            sec_k = EDIT_E4_CROSS_SPM_PUBLIC if cross_module else EDIT_E2_INTERNAL_SIG
                            apply_typed_edit(slot.wt / secondary_rel, slot.secondary_base, f"{tag}_s", sec_k)
                        elif action.action_kind == ACTION_FRESH_WORKTREE:
                            t_setup = time.monotonic()
                            old_slot = slot
                            target_sha = fresh_commits[action.fresh_commit_idx % len(fresh_commits)]
                            slot = _create_slot(
                                engine_tag=run_tag,
                                agent_id=agent_id,
                                gen=old_slot.gen + 1,
                                app_dir=app_dir,
                                base_repo=base_repo,
                                preset=preset,
                                home_dir=home_dir,
                                sp_master=sp_master,
                                has_spm=has_spm,
                                secondary_rel=secondary_rel,
                                git_lock=git_lock,
                                commit_sha=target_sha,
                            )
                            slots[agent_id] = slot
                            setup_s = time.monotonic() - t_setup
                        else:
                            raise ValueError(f"Unknown action kind: {action.action_kind}")

                        on_build_start()
                        try:
                            res = _run_engine_build(
                                engine_code=ec, slot=slot, preset=preset, env=env,
                                shared_apple_cache=shared_apple, xcloom_bin=args.xcloom_bin,
                                xc_cache=xc_cache, home_dir=home_dir, fb_cfg=fb_cfg,
                                jobs=jobs_n, timeout_s=args.build_timeout_s,
                            )
                        finally:
                            on_build_end()
                            if old_slot is not None:
                                t_ret = time.monotonic()
                                _retire_slot(old_slot, base_repo, home_dir, git_lock)
                                retire_s = time.monotonic() - t_ret

                        res["setup_s"] = setup_s
                        res["retire_s"] = retire_s
                        return res

                    def _baseline_snap() -> dict[str, Any]:
                        snap, _, _ = collect_host_telemetry_snapshot(0.0, 0)
                        return snap

                    with ContaminationMonitor(poll_interval_s=1.0) as win_mon:
                        level_result = run_closed_loop_window(
                            engine=eng_name,
                            agents=agent_count,
                            warmup_s=eff_warmup_s,
                            window_s=args.window_s,
                            think_s=args.think_s,
                            fresh_prob=args.fresh_prob,
                            seed=args.seed,
                            logical_cpus=logical_cpus,
                            execute_action=execute_action,
                            sample_baseline=_baseline_snap,
                            start_sampler=HostTelemetrySampler,
                            baseline_a1=a1_baselines.get(eng_name),
                        )
                    level_result["engine_code"] = ec
                    level_result["window_contaminated"] = win_mon.contaminated
                    level_result["window_foreign_builds"] = sorted(win_mon.foreign_seen)[:10]

                    if agent_count == 1:
                        a1_baselines[eng_name] = level_result
                    lvl_entry[eng_name] = sanitize_obj_paths(level_result)
                    out_json.write_text(json.dumps(report, indent=2), encoding="utf-8")

                    tel = level_result["telemetry"]
                    sat = level_result["saturation_classification"]
                    ll = level_result["littles_law"]
                    print(
                        f"  [N6 {name} {ec}/{eng_name} A={agent_count}] ok={level_result['ok_count']}/{level_result['completed_total']} "
                        f"goodput={level_result['goodput_builds_per_hour']}/hr eff={level_result['scaling_efficiency']} "
                        f"p50={level_result['p50_wall_s']}s p90={level_result['p90_wall_s']}s "
                        f"cpu={tel['cpu_used_pct']['median']}% (P={tel['p_core_busy_pct']['median']}% E={tel['e_core_busy_pct']['median']}%) "
                        f"fp_max={tel['build_phys_footprint_mib']['max']}MiB vm_press={tel['vm_pressure_level_max']} "
                        f"little_err={ll['error_pct']}% sat={sat['flags'] or ['none']}",
                        file=sys.stderr,
                        flush=True,
                    )
                finally:
                    for slot in list(slots.values()):
                        _retire_slot(slot, base_repo, home_dir, git_lock)
                    shutil.rmtree(app_dir / run_tag, ignore_errors=True)
                    shutil.rmtree(shared_apple, ignore_errors=True)
                    shutil.rmtree(xc_cache, ignore_errors=True)

        shutil.rmtree(app_dir, ignore_errors=True)

    print(f"\n[N6] Wrote {out_json}", file=sys.stderr)


if __name__ == "__main__":
    main()
