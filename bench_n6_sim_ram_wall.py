#!/usr/bin/env python3
"""Experiment N6-Sim: 2x2 Simulator + Build RAM-Wall Isolation Benchmark.

Separates pure memory pressure from CoreSimulator CPU/IO overhead on a shared Mac:
  1. sim_only_slim         Boot S slim simulators via `sim-boot` (0 builds); measure total
                           launchd_sim process-tree phys_footprint MiB & idle CPU%
  2. sim_only_stock        Boot S stock simulators via `sim-boot --stock` (0 builds); measure footprint
  3. build_only            0 simulators + A parallel incremental builds (baseline)
  4. build_plus_sim_slim   S slim simulators + A parallel incremental builds
  5. build_plus_sim_stock  S stock simulators + A parallel incremental builds
  6. build_plus_ram_ballast 0 simulators + anonymous RAM-ballast process touching the exact
                           measured `S * per_sim_footprint_mib` bytes + A parallel builds
                           (if ballast ~= build_plus_sim, the bottleneck is RAM; if not, it is
                           CoreSimulator daemon CPU/IO contention!)

Shared-Mac safety: boots simulators ONLY via `sim-boot` (waits in machine queue), tracks
only simulator UDIDs it created itself, and ALWAYS shuts down + deletes them in finally.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import mmap
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_common import (
    DEFAULT_IDLE_SUSTAIN_S,
    DEFAULT_MAX_LOAD,
    EDIT_E2_INTERNAL_SIG,
    add_worktree,
    apply_typed_edit,
    checked_xcode_app,
    build_xcodebuild_cmd,
    clone_source_packages,
    collect_host_env,
    compute_provenance,
    load_presets,
    prepare_repo_checkout,
    run_xcodebuild_timed,
    run_xcloom_direct,
    sanitize_obj_paths,
    seed_source_packages,
    summarize_series,
    wait_for_idle,
    write_xcloom_fallback_config,
    xcode_env,
)
from bench_n6_agent_workload import (
    HostTelemetrySampler,
    collect_host_telemetry_snapshot,
    sum_phys_footprint_mib,
)


def list_simulator_tree_pids(udids: list[str]) -> list[int]:
    """Return all PIDs belonging to simulator trees (launchd_sim and descendants) for given UDIDs."""
    try:
        ps = subprocess.check_output(["ps", "-Ao", "pid,ppid,args"], text=True, timeout=3)
    except Exception:
        return []
    ppid_children: dict[int, list[int]] = {}
    roots: list[int] = []
    udid_set = set(udids)
    for line in ps.splitlines()[1:]:
        parts = line.strip().split(None, 2)
        if len(parts) != 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        ppid_children.setdefault(ppid, []).append(pid)
        cmd_s = parts[2]
        if "launchd_sim" in cmd_s and any(u in cmd_s for u in udid_set):
            roots.append(pid)
    owned: set[int] = set(roots)
    stack = list(roots)
    while stack:
        cur = stack.pop()
        for ch in ppid_children.get(cur, ()):
            if ch not in owned:
                owned.add(ch)
                stack.append(ch)
    return sorted(owned)


def compute_analytical_ram_wall(
    *,
    total_ram_gib: float,
    baseline_used_gib: float,
    headroom_gib: float,
    per_sim_footprint_mib: float,
    per_agent_build_peak_mib: float,
    sims_per_agent: float = 1.0,
) -> dict[str, Any]:
    """Compute analytical agent capacity under a RAM budget: (total - base - headroom) / per_agent_mib."""
    usable_mib = max(0.0, (total_ram_gib - baseline_used_gib - headroom_gib) * 1024.0)
    per_agent_mib = max(1.0, per_agent_build_peak_mib + sims_per_agent * per_sim_footprint_mib)
    max_agents = int(usable_mib // per_agent_mib)
    return {
        "total_ram_gib": round(total_ram_gib, 2),
        "usable_ram_gib": round(usable_mib / 1024.0, 2),
        "per_sim_footprint_mib": round(per_sim_footprint_mib, 1),
        "per_agent_build_peak_mib": round(per_agent_build_peak_mib, 1),
        "sims_per_agent": sims_per_agent,
        "per_agent_total_mib": round(per_agent_mib, 1),
        "analytical_max_agents": max_agents,
    }


def spawn_ram_ballast_process(target_mib: int) -> subprocess.Popen[str]:
    """Spawn an isolated child process that allocates and faults target_mib MiB of anonymous RAM."""
    code = f"""
import mmap, os, sys, time
target_bytes = {int(target_mib)} * 1024 * 1024
chunk = 64 * 1024 * 1024
bufs = []
rem = target_bytes
while rem > 0:
    sz = min(chunk, rem)
    m = mmap.mmap(-1, sz)
    for off in range(0, sz, 16384):
        m[off] = 1
    bufs.append(m)
    rem -= sz
sys.stdout.write("READY\\n")
sys.stdout.flush()
while True:
    time.sleep(1.0)
"""
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    if line != "READY":
        proc.kill()
        raise RuntimeError(f"RAM ballast process failed to initialize: {line!r}")
    return proc


def create_and_boot_sims(count: int, *, stock: bool, allow_direct_simctl: bool = False) -> tuple[list[str], str]:
    """Create and boot `count` isolated simulators via `sim-boot` (or direct simctl/simslim on single-tenant hosts)."""
    sim_boot = shutil.which("sim-boot")
    simslim = shutil.which("simslim")
    if not sim_boot and not allow_direct_simctl:
        raise RuntimeError("sim-boot not found in PATH; pass --allow-direct-simctl only on a dedicated single-tenant host")
    runtimes = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "-j", "runtimes"], text=True))["runtimes"]
    ios_rt = next((r["identifier"] for r in reversed(runtimes) if r.get("isAvailable") and "iOS" in r.get("name", "")), None)
    dev_types = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "-j", "devicetypes"], text=True))["devicetypes"]
    iphone_dt = next((d["identifier"] for d in reversed(dev_types) if "iPhone" in d.get("name", "")), None)
    if not ios_rt or not iphone_dt:
        raise RuntimeError("No available iOS simulator runtime or iPhone device type")

    udids: list[str] = []
    boot_mode = "sim-boot-stock" if (sim_boot and stock) else ("sim-boot-slim" if sim_boot else ("simctl-stock" if stock else ("simslim-slim" if simslim else "simctl-stock-fallback")))
    try:
        for idx in range(count):
            udid = subprocess.check_output(
                ["xcrun", "simctl", "create", f"xb-n6-sim-{os.getpid()}-{idx}", iphone_dt, ios_rt],
                text=True,
            ).strip()
            udids.append(udid)
            if sim_boot:
                cmd = [sim_boot, udid] + (["--stock"] if stock else [])
                subprocess.run(cmd, check=True)
            else:
                if (not stock) and simslim:
                    subprocess.run([simslim, "enable", udid], check=True)
                subprocess.run(["xcrun", "simctl", "boot", udid], check=True)
                subprocess.run(["xcrun", "simctl", "bootstatus", udid, "-b"], check=True)
        return udids, boot_mode
    except Exception:
        teardown_sims(udids)
        raise


def teardown_sims(udids: list[str]) -> None:
    for u in udids:
        subprocess.run(["xcrun", "simctl", "shutdown", u], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["xcrun", "simctl", "delete", u], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--presets-file", default=None)
    ap.add_argument("--preset", default="swiftfin")
    ap.add_argument("--sim-counts", default="1,2,4", help="Simulator counts to profile & pair with builds")
    ap.add_argument("--build-agents", type=int, default=4)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--sim-settle-s", type=float, default=15.0)
    ap.add_argument("--max-load", type=float, default=DEFAULT_MAX_LOAD)
    ap.add_argument("--idle-sustain-s", type=float, default=DEFAULT_IDLE_SUSTAIN_S)
    ap.add_argument("--no-idle-wait", action="store_true")
    ap.add_argument("--allow-direct-simctl", action="store_true", help="Allow direct simctl/simslim boot on dedicated single-tenant hosts")
    ap.add_argument("--xcloom-bin", default=None, help="Optional xcloom binary for 2x2 xcodebuild vs xcloom Direct RAM wall comparison")
    ap.add_argument("--work-root", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--project-root", default=None)
    ap.add_argument("--sp-cache-root", default=None)
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    presets = load_presets(here, presets_file=args.presets_file)
    preset = presets[args.preset]
    sim_counts = [int(x.strip()) for x in args.sim_counts.split(",") if x.strip()]

    work_root = Path(args.work_root).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    home_dir = work_root / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    proj_root = Path(args.project_root).resolve() if args.project_root else None
    sp_root = Path(args.sp_cache_root).resolve() if args.sp_cache_root else None

    host_env = collect_host_env(args.xcloom_bin)
    app_dir = work_root / "n6_sim" / args.preset
    base_repo = prepare_repo_checkout(args.preset, preset, work_root / "repos", home_dir, proj_root)
    env = xcode_env()

    # Prepare build_agents warm worktrees
    sp_master = app_dir / "sp-master"
    wt0 = add_worktree(base_repo, app_dir / "wt_0", preset, home_dir)
    has_spm = seed_source_packages(args.preset, preset, wt0, sp_master, home_dir, sp_root)
    wts = [wt0]
    dds = [app_dir / "dd_0"]
    sps = [clone_source_packages(sp_master, dds[0] / "SourcePackages") if has_spm else None]
    for i in range(1, args.build_agents):
        wts.append(add_worktree(base_repo, app_dir / f"wt_{i}", preset, home_dir))
        ddi = app_dir / f"dd_{i}"
        dds.append(ddi)
        sps.append(clone_source_packages(sp_master, ddi / "SourcePackages") if has_spm else None)
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, args.build_agents)) as ex:
        for f in [
            ex.submit(run_xcodebuild_timed, build_xcodebuild_cmd(preset, wts[i], dds[i], sps[i]), wts[i], env, monitor_foreign=False, use_file_redirect=True)
            for i in range(args.build_agents)
        ]:
            if f.result()["rc"] != 0:
                raise RuntimeError("Warm build failed in N6-Sim setup")
    base_contents = [(wts[i] / preset["edit_file"]).read_text(encoding="utf-8") for i in range(args.build_agents)]

    xc_cache: Path | None = None
    xc_dds: list[Path] = []
    fb_cfg: Path | None = None
    if args.xcloom_bin:
        xc_cache = app_dir / "xc-cache"
        xc_cache.mkdir(parents=True, exist_ok=True)
        fb_cfg = write_xcloom_fallback_config(preset, app_dir / "xcloom-direct.json")
        xc_dds = [app_dir / f"xc_dd_{i}" for i in range(args.build_agents)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, args.build_agents)) as ex:
            for f in [
                ex.submit(run_xcloom_direct, args.xcloom_bin, preset, wts[i], sps[i], xc_cache, xc_dds[i], home_dir, fb_cfg, collect_diagnostics=False, monitor_foreign=False)
                for i in range(args.build_agents)
            ]:
                if f.result()["rc"] != 0:
                    raise RuntimeError("Warm xcloom Direct build failed in N6-Sim setup")

    def run_build_burst(label: str, engine: str = "xcodebuild") -> dict[str, Any]:
        walls: list[float] = []
        samples_all: list[dict[str, Any]] = []
        for r in range(1, args.rounds + 1):
            if not args.no_idle_wait:
                wait_for_idle(args.max_load, True, label=f"N6Sim/{engine}/{label}/r{r}", sustain_idle_s=args.idle_sustain_s)
            for i in range(args.build_agents):
                apply_typed_edit(wts[i] / preset["edit_file"], base_contents[i], f"n6sim_{label}_r{r}_w{i}", EDIT_E2_INTERNAL_SIG)
            with HostTelemetrySampler(lambda: args.build_agents) as sampler:
                with concurrent.futures.ThreadPoolExecutor(max_workers=args.build_agents) as ex:
                    if engine == "xcodebuild":
                        futs = [
                            ex.submit(
                                run_xcodebuild_timed,
                                build_xcodebuild_cmd(preset, wts[i], dds[i], sps[i]),
                                wts[i], env, monitor_foreign=False, use_file_redirect=True,
                            )
                            for i in range(args.build_agents)
                        ]
                    else:
                        assert args.xcloom_bin and xc_cache and fb_cfg
                        futs = [
                            ex.submit(
                                run_xcloom_direct,
                                args.xcloom_bin, preset, wts[i], sps[i], xc_cache, xc_dds[i], home_dir, fb_cfg,
                                collect_diagnostics=False, monitor_foreign=False,
                            )
                            for i in range(args.build_agents)
                        ]
                    res_list = [f.result() for f in futs]
            for i, result in enumerate(res_list):
                if result["rc"] != 0:
                    raise RuntimeError(f"N6-Sim {engine} agent {i} failed rc={result['rc']}")
                if engine == "xcodebuild":
                    checked_xcode_app(dds[i], preset["scheme"])
                walls.append(result["wall_s"])
            samples_all.extend(sampler.samples)
            for i in range(args.build_agents):
                (wts[i] / preset["edit_file"]).write_text(base_contents[i], encoding="utf-8")
        return {
            "engine": engine,
            "wall_s": summarize_series(walls),
            "cpu_used_pct": summarize_series([s["cpu_used_pct"] for s in samples_all if s.get("cpu_used_pct") is not None]),
            "build_phys_footprint_mib": summarize_series([s["build_phys_footprint_mib"] for s in samples_all if s.get("build_phys_footprint_mib") is not None]),
            "host_compressed_mib_max": max((s["host_compressed_mib"] for s in samples_all if s.get("host_compressed_mib") is not None), default=None),
            "vm_pressure_level_max": max((s["vm_pressure_level"] for s in samples_all if s.get("vm_pressure_level") is not None), default=None),
            "swapouts_per_s_max": max((s["swapouts_per_s"] for s in samples_all if s.get("swapouts_per_s") is not None), default=None),
        }

    engines = ["xcodebuild", "xcloom_direct"] if args.xcloom_bin else ["xcodebuild"]
    build_only_res = {eng: run_build_burst("build_only", eng) for eng in engines}
    report: dict[str, Any] = {
        "experiment": "N6_sim_ram_wall_2x2",
        "provenance": compute_provenance(here, args.presets_file, args.xcloom_bin),
        "host": host_env,
        "preset": args.preset,
        "build_agents": args.build_agents,
        "sim_counts": sim_counts,
        "engines": engines,
        "build_only": build_only_res["xcodebuild"],
        "build_only_by_engine": build_only_res,
        "matrix": {},
    }

    try:
        for s_count in sim_counts:
            s_entry: dict[str, Any] = {}
            for mode_name, is_stock in (("slim", False), ("stock", True)):
                udids: list[str] = []
                try:
                    udids, boot_mode = create_and_boot_sims(
                        s_count, stock=is_stock, allow_direct_simctl=args.allow_direct_simctl
                    )
                    time.sleep(args.sim_settle_s)
                    sim_pids = list_simulator_tree_pids(udids)
                    sim_fp_mib = sum_phys_footprint_mib(sim_pids) or 0.0
                    idle_snap, _, _ = collect_host_telemetry_snapshot(0.0, 0)
                    bursts = {eng: run_build_burst(f"sim_{mode_name}_S{s_count}", eng) for eng in engines}
                    s_entry[f"sim_{mode_name}"] = {
                        "sim_count": s_count,
                        "boot_mode": boot_mode,
                        "sim_proc_count": len(sim_pids),
                        "sim_total_phys_footprint_mib": sim_fp_mib,
                        "per_sim_phys_footprint_mib": round(sim_fp_mib / max(1, s_count), 1),
                        "sim_only_idle_cpu_pct": idle_snap.get("cpu_used_pct"),
                        "sim_only_vm_pressure": idle_snap.get("vm_pressure_level"),
                        "build_plus_sim": bursts["xcodebuild"],
                        "build_plus_sim_by_engine": bursts,
                    }
                finally:
                    teardown_sims(udids)

            # RAM-ballast control matching stock simulator footprint (0 simulators running)
            ballast_mib = int(round(s_entry.get("sim_stock", {}).get("sim_total_phys_footprint_mib", 0.0)))
            if ballast_mib >= 64:
                ballast_proc = spawn_ram_ballast_process(ballast_mib)
                try:
                    ballast_bursts = {eng: run_build_burst(f"ballast_{ballast_mib}MiB", eng) for eng in engines}
                    s_entry["ram_ballast_control"] = {
                        "ballast_mib": ballast_mib,
                        "build_plus_ballast": ballast_bursts["xcodebuild"],
                        "build_plus_ballast_by_engine": ballast_bursts,
                    }
                finally:
                    ballast_proc.terminate()
                    ballast_proc.wait(timeout=5)

            report["matrix"][str(s_count)] = s_entry
            (out_dir / "n6_sim_ram_wall_results.json").write_text(
                json.dumps(sanitize_obj_paths(report), indent=2), encoding="utf-8"
            )
    finally:
        shutil.rmtree(app_dir, ignore_errors=True)

    print(f"\n[N6-Sim] Wrote {out_dir / 'n6_sim_ram_wall_results.json'}", file=sys.stderr)


if __name__ == "__main__":
    main()
