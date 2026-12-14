#!/usr/bin/env python3
"""Experiment N4: Edit-to-launch latency & ENABLE_DEBUG_DYLIB link-phase negative result.

Measures typed Swift edits on open-source iOS apps comparing:
  1. xcodebuild incremental with ENABLE_DEBUG_DYLIB=NO (standard debug binary)
  2. xcodebuild incremental with ENABLE_DEBUG_DYLIB=YES (Xcode debug dylib / Previews stub)
     -> records SwiftCompile vs Ld link time vs pre-task wall time in ABBA order,
        testing whether splitting into stub + dylib materially moves edit-loop latency.
  3. Optional simulator install + process launch timing (--with-sim, boots ONE isolated
     simulator via sim-boot if available or xcrun simctl boot, measures BOTH xcodebuild
     and optional xcloom symmetrically, and ALWAYS shuts down + deletes it in finally).
     Note: `simctl launch` returns when the app process is spawned, not on first rendered pixel.
  4. Optional --xcloom-bin Direct Engine incremental rebuild comparison (with .app parity).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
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
    build_xcodebuild_cmd,
    collect_host_env,
    compare_app_bundles,
    compute_provenance,
    find_built_app_in_dd,
    load_presets,
    prepare_repo_checkout,
    run_clean_xcodebuild,
    run_xcloom_direct,
    run_xcodebuild_timed,
    sanitize_obj_paths,
    seed_source_packages,
    strip_local_app_path,
    summarize_series,
    wait_for_idle,
    write_xcloom_fallback_config,
    xcode_env,
)


def create_and_boot_isolated_sim() -> tuple[str, str]:
    """Create one isolated iOS simulator and boot via sim-boot (if present) or xcrun simctl."""
    runtimes = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "-j", "runtimes"], text=True))["runtimes"]
    ios_rt = next((r["identifier"] for r in reversed(runtimes) if r.get("isAvailable") and "iOS" in r.get("name", "")), None)
    if not ios_rt:
        raise RuntimeError("No available iOS simulator runtime found")
    dev_types = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "-j", "devicetypes"], text=True))["devicetypes"]
    iphone_dt = next((d["identifier"] for d in reversed(dev_types) if "iPhone" in d.get("name", "")), None)
    if not iphone_dt:
        raise RuntimeError("No available iPhone device type found")
    udid = subprocess.check_output(
        ["xcrun", "simctl", "create", f"xcodebuild-bench-n4-{os.getpid()}", iphone_dt, ios_rt],
        text=True,
    ).strip()
    sim_boot = shutil.which("sim-boot")
    if sim_boot:
        subprocess.run([sim_boot, udid], check=True)
        return udid, "sim-boot-slim"
    subprocess.run(["xcrun", "simctl", "boot", udid], check=True)
    subprocess.run(["xcrun", "simctl", "bootstatus", udid, "-b"], check=True)
    return udid, "simctl-stock"


def teardown_sim(udid: str | None) -> None:
    if not udid:
        return
    subprocess.run(["xcrun", "simctl", "shutdown", udid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["xcrun", "simctl", "delete", udid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def measure_sim_install_launch(udid: str, app_path: Path, bundle_id: str) -> dict[str, Any]:
    """Measure simctl install + process launch (process spawn, not first rendered frame)."""
    subprocess.run(["xcrun", "simctl", "terminate", udid, bundle_id], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.monotonic()
    p_inst = subprocess.run(["xcrun", "simctl", "install", udid, str(app_path)], capture_output=True, text=True)
    t1 = time.monotonic()
    p_launch = subprocess.run(["xcrun", "simctl", "launch", udid, bundle_id], capture_output=True, text=True)
    t2 = time.monotonic()
    subprocess.run(["xcrun", "simctl", "terminate", udid, bundle_id], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {
        "install_rc": p_inst.returncode,
        "launch_rc": p_launch.returncode,
        "ok": p_inst.returncode == 0 and p_launch.returncode == 0,
        "install_s": round(t1 - t0, 3),
        "launch_s": round(t2 - t1, 3),
        "deliver_total_s": round(t2 - t0, 3),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--presets-file", default=None)
    ap.add_argument("--presets", default="food-truck,swiftfin,signal-ios")
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--edit-kind", default=EDIT_E2_INTERNAL_SIG)
    ap.add_argument("--max-load", type=float, default=DEFAULT_MAX_LOAD)
    ap.add_argument("--idle-sustain-s", type=float, default=DEFAULT_IDLE_SUSTAIN_S)
    ap.add_argument("--no-idle-wait", action="store_true")
    ap.add_argument("--with-sim", action="store_true")
    ap.add_argument("--work-root", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--project-root", default=None)
    ap.add_argument("--sp-cache-root", default=None)
    ap.add_argument("--xcloom-bin", default=None)
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    presets = load_presets(here, presets_file=args.presets_file)
    selected = [p.strip() for p in args.presets.split(",") if p.strip()]
    work_root = Path(args.work_root).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    home_dir = work_root / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    proj_root = Path(args.project_root).resolve() if args.project_root else None
    sp_root = Path(args.sp_cache_root).resolve() if args.sp_cache_root else None

    report: dict[str, Any] = {
        "experiment": "N4_edit_to_launch_and_link_negative_result",
        "provenance": compute_provenance(here, args.presets_file, args.xcloom_bin),
        "host": collect_host_env(args.xcloom_bin),
        "rounds": args.rounds,
        "edit_kind": args.edit_kind,
        "with_sim": args.with_sim,
        "sim_boot_mode": None,
        "apps": {},
    }

    sim_udid: str | None = None
    try:
        if args.with_sim:
            sim_udid, sim_mode = create_and_boot_isolated_sim()
            report["sim_boot_mode"] = sim_mode
            print(f"[N4] Booted isolated simulator {sim_udid} ({sim_mode})", file=sys.stderr, flush=True)

        for name in selected:
            preset = presets[name]
            print(f"\n=== [N4] {name} ({args.rounds} rounds, edit={args.edit_kind}) ===", file=sys.stderr, flush=True)
            app_dir = work_root / "n4" / name
            base_repo = prepare_repo_checkout(name, preset, work_root / "repos", home_dir, proj_root)
            wt = add_worktree(base_repo, app_dir / "wt1", preset, home_dir)
            sp = app_dir / "SourcePackages" if preset.get("has_remote_spm") else None
            if sp is not None:
                seed_source_packages(name, preset, wt, sp, home_dir, sp_root)
            env = xcode_env()
            edit_path = wt / preset["edit_file"]
            orig = edit_path.read_text(encoding="utf-8")

            # Warm all modes upfront so rounds can execute in ABBA order across modes
            dd_no = app_dir / "dd_debug_dylib_no"
            dd_yes = app_dir / "dd_debug_dylib_yes"
            cmd_no = build_xcodebuild_cmd(preset, wt, dd_no, sp, extra_settings=["ENABLE_DEBUG_DYLIB=NO"])
            cmd_yes = build_xcodebuild_cmd(preset, wt, dd_yes, sp, extra_settings=["ENABLE_DEBUG_DYLIB=YES"])

            mode_state: dict[str, dict[str, Any]] = {}
            for mkey, mcmd, mdd in (("debug_dylib_no", cmd_no, dd_no), ("debug_dylib_yes", cmd_yes, dd_yes)):
                print(f"  [N4 {name}/{mkey}] warming...", file=sys.stderr, flush=True)
                w = run_xcodebuild_timed(mcmd, wt, env, monitor_foreign=False)
                if w["rc"] != 0:
                    mode_state[mkey] = {"error": f"warm failed rc={w['rc']}", "runs": []}
                    continue
                built = find_built_app_in_dd(mdd, preset["scheme"])
                if sim_udid and built:
                    subprocess.run(["xcrun", "simctl", "install", sim_udid, str(built[0])], check=False)
                mode_state[mkey] = {"cmd": mcmd, "dd": mdd, "built": built, "runs": []}

            xc_cache = app_dir / "xc_cache"
            xc_dd = app_dir / "xc_dd"
            fb_cfg = write_xcloom_fallback_config(preset, app_dir / "fallback.xcloom.json")
            xc_ready = False
            xc_warm_error: str | None = None
            xc_built: tuple[Path, str] | None = None
            app_parity: dict[str, Any] | None = None

            if args.xcloom_bin:
                print(f"  [N4 {name}/xcloom] warming...", file=sys.stderr, flush=True)
                try:
                    w_xc = run_xcloom_direct(args.xcloom_bin, preset, wt, sp, xc_cache, xc_dd, home_dir, fb_cfg)
                    if w_xc["rc"] == 0 and w_xc.get("app_path_local"):
                        xc_ready = True
                        xc_app_p = Path(w_xc["app_path_local"])
                        xc_bid = str(w_xc.get("bundle_id") or "")
                        if not xc_bid:
                            found = find_built_app_in_dd(xc_dd, preset["scheme"])
                            if found:
                                xc_app_p, xc_bid = found
                        if xc_bid:
                            xc_built = (xc_app_p, xc_bid)
                            if sim_udid:
                                subprocess.run(["xcrun", "simctl", "install", sim_udid, str(xc_app_p)], check=False)
                        no_built = mode_state.get("debug_dylib_no", {}).get("built")
                        if no_built and xc_app_p.is_dir():
                            app_parity = compare_app_bundles(no_built[0], xc_app_p)
                    else:
                        xc_warm_error = f"warm failed rc={w_xc['rc']}"
                except Exception as exc:
                    xc_warm_error = str(exc)

            xc_runs: list[dict[str, Any]] = []
            try:
                for r in range(1, args.rounds + 1):
                    # ABBA order across modes each round
                    order = ["debug_dylib_no", "debug_dylib_yes", "xcloom"] if (r % 2 == 1) else ["xcloom", "debug_dylib_yes", "debug_dylib_no"]
                    for mkey in order:
                        if mkey == "xcloom":
                            if not (args.xcloom_bin and xc_ready):
                                continue
                            if not args.no_idle_wait:
                                wait_for_idle(args.max_load, True, label=f"N4-xcloom/{name}/r{r}", sustain_idle_s=args.idle_sustain_s)
                            apply_typed_edit(edit_path, orig, f"n4_xcloom_r{r}", args.edit_kind)
                            xr = run_xcloom_direct(
                                args.xcloom_bin, preset, wt, sp, xc_cache, xc_dd, home_dir, fb_cfg,
                                monitor_foreign=not args.no_idle_wait,
                            )
                            if sim_udid and xc_built and xr["rc"] == 0:
                                sim_res = measure_sim_install_launch(sim_udid, xc_built[0], xc_built[1])
                                xr["sim"] = sim_res
                                if sim_res["ok"]:
                                    xr["edit_to_launch_s"] = round(xr["wall_s"] + sim_res["deliver_total_s"], 3)
                            xc_runs.append(strip_local_app_path(xr))
                            edit_path.write_text(orig, encoding="utf-8")
                            continue

                        st = mode_state[mkey]
                        if "error" in st:
                            continue
                        retry_n = [0]

                        def reset_edit() -> None:
                            retry_n[0] += 1
                            apply_typed_edit(edit_path, orig, f"n4_{mkey}_r{r}_try{retry_n[0]}", args.edit_kind)

                        apply_typed_edit(edit_path, orig, f"n4_{mkey}_r{r}_try0", args.edit_kind)
                        res = run_clean_xcodebuild(
                            st["cmd"], wt, env, out_dir / "logs" / f"n4_{name}_{mkey}_r{r}.log",
                            max_load=args.max_load, no_idle_wait=args.no_idle_wait,
                            sustain_idle_s=args.idle_sustain_s, label=f"N4/{name}/{mkey}/r{r}",
                            reset_before_retry=reset_edit,
                        )
                        ld_s = res["tasks_by_type"].get("Ld", {}).get("seconds", 0.0)
                        sc_s = res["tasks_by_type"].get("SwiftCompile", {}).get("seconds", 0.0)
                        res["ld_seconds"] = ld_s
                        res["swift_compile_seconds"] = sc_s
                        res["ld_share_pct"] = round((ld_s / res["wall_s"]) * 100.0, 2) if res["wall_s"] > 0 else 0.0
                        if sim_udid and st["built"] and res["rc"] == 0:
                            sim_res = measure_sim_install_launch(sim_udid, st["built"][0], st["built"][1])
                            res["sim"] = sim_res
                            if sim_res["ok"]:
                                res["edit_to_launch_s"] = round(res["wall_s"] + sim_res["deliver_total_s"], 3)
                        st["runs"].append(res)
                        print(
                            f"    [N4 {name} {mkey} r{r}] wall={res['wall_s']}s sc={sc_s}s ld={ld_s}s "
                            f"({res['ld_share_pct']}%) pre_task={res['pre_task_wall_s']}s "
                            f"compiled_swift={res['compiled_swift_files_count']}"
                            + (f" sim_launch={res['sim']['deliver_total_s']}s(ok={res['sim']['ok']})" if "sim" in res else ""),
                            file=sys.stderr,
                            flush=True,
                        )
                        edit_path.write_text(orig, encoding="utf-8")
            finally:
                edit_path.write_text(orig, encoding="utf-8")

            modes_out: dict[str, Any] = {}
            for mkey in ("debug_dylib_no", "debug_dylib_yes"):
                st = mode_state[mkey]
                if "error" in st:
                    modes_out[mkey] = {"error": st["error"]}
                    continue
                runs = st["runs"]
                ok_runs = [x for x in runs if x["rc"] == 0]
                ok_sim = [x for x in ok_runs if x.get("sim", {}).get("ok")]
                modes_out[mkey] = {
                    "summary": {
                        "wall_s": summarize_series([x["wall_s"] for x in ok_runs]),
                        "swift_compile_s": summarize_series([x["swift_compile_seconds"] for x in ok_runs]),
                        "ld_s": summarize_series([x["ld_seconds"] for x in ok_runs]),
                        "ld_share_pct_median": summarize_series([x["ld_share_pct"] for x in ok_runs])["median"],
                        "pre_task_wall_s": summarize_series([x["pre_task_wall_s"] for x in ok_runs]),
                        "compiled_swift_files_median": summarize_series([float(x["compiled_swift_files_count"]) for x in ok_runs])["median"],
                        "sim_install_s": summarize_series([x["sim"]["install_s"] for x in ok_sim]) if sim_udid else None,
                        "sim_launch_s": summarize_series([x["sim"]["launch_s"] for x in ok_sim]) if sim_udid else None,
                        "edit_to_launch_s": summarize_series([x["edit_to_launch_s"] for x in ok_sim if "edit_to_launch_s" in x]) if sim_udid else None,
                    },
                    "runs": runs,
                }

            xcloom_mode = None
            if args.xcloom_bin:
                if xc_warm_error:
                    xcloom_mode = {"error": xc_warm_error}
                else:
                    ok_xc = [x for x in xc_runs if x["rc"] == 0]
                    ok_xc_sim = [x for x in ok_xc if x.get("sim", {}).get("ok")]
                    xcloom_mode = {
                        "summary": {
                            "wall_s": summarize_series([x["wall_s"] for x in ok_xc]),
                            "compiled_swift_targets_median": summarize_series(
                                [float(x["compiled_swift_targets"]) for x in ok_xc if x.get("compiled_swift_targets") is not None]
                            )["median"],
                            "sim_install_s": summarize_series([x["sim"]["install_s"] for x in ok_xc_sim]) if sim_udid else None,
                            "sim_launch_s": summarize_series([x["sim"]["launch_s"] for x in ok_xc_sim]) if sim_udid else None,
                            "edit_to_launch_s": summarize_series([x["edit_to_launch_s"] for x in ok_xc_sim if "edit_to_launch_s" in x]) if sim_udid else None,
                        },
                        "app_parity_vs_dylib_no": app_parity,
                        "runs": xc_runs,
                    }

            no_ld = modes_out.get("debug_dylib_no", {}).get("summary", {}).get("ld_s", {}).get("median")
            yes_ld = modes_out.get("debug_dylib_yes", {}).get("summary", {}).get("ld_s", {}).get("median")
            no_wall = modes_out.get("debug_dylib_no", {}).get("summary", {}).get("wall_s", {}).get("median")
            yes_wall = modes_out.get("debug_dylib_yes", {}).get("summary", {}).get("wall_s", {}).get("median")

            report["apps"][name] = sanitize_obj_paths({
                "modes": modes_out,
                "xcloom_direct": xcloom_mode,
                "debug_dylib_delta": {
                    "ld_delta_ms": round((no_ld - yes_ld) * 1000.0, 1) if (no_ld is not None and yes_ld is not None) else None,
                    "wall_delta_ms": round((no_wall - yes_wall) * 1000.0, 1) if (no_wall is not None and yes_wall is not None) else None,
                },
            })
            (out_dir / "n4_edit_to_pixel_results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            shutil.rmtree(app_dir, ignore_errors=True)
    finally:
        teardown_sim(sim_udid)

    print(f"\n[N4] Wrote {out_dir / 'n4_edit_to_pixel_results.json'}", file=sys.stderr)


if __name__ == "__main__":
    main()
