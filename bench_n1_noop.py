#!/usr/bin/env python3
"""Experiment N1: Where a no-op xcodebuild spends its time (plus single-factor env-handoff N1-H).

Measures N consecutive no-op builds on each pinned open-source iOS app using
only Apple's xcodebuild (pre-resolved SourcePackages, -disableAutomaticPackageResolution,
-showBuildTimingSummary). Also tests:
  - 3 stabilization no-ops before timed rounds (prevents cold ClangStatCache r1 outliers)
  - Separate true-no-op (0 tasks) vs dirty-no-op (>0 tasks) classification & pure non-task phases
  - N1-H single-factor session handoff:
      1) PATH order only changed
      2) Extra env var (AGENT_SESSION_ID) only added
      (h1 first-switch reported separately from steady h2..hN)
  - Symmetric SWBBuildService / xcloom child-process teardown checks
  - Optional --xcloom-bin Direct Engine comparison in ABBA order with strict JSON verification,
    .app structural parity check, and receipt=0 / rust_car=0 ablations.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_common import (
    DEFAULT_IDLE_SUSTAIN_S,
    DEFAULT_MAX_LOAD,
    add_worktree,
    build_xcodebuild_cmd,
    check_resume_provenance,
    collect_host_env,
    collect_project_metrics,
    compare_app_bundles,
    compute_provenance,
    find_built_app_in_dd,
    load_presets,
    parse_warm_log_scheme_metrics,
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


def _count_swb_procs() -> int:
    ps = subprocess.run(["pgrep", "-fl", "SWBBuildService"], capture_output=True, text=True)
    return len([l for l in ps.stdout.splitlines() if l.strip()])


def _run_clean_xcloom(
    xcloom_bin: str,
    preset: dict[str, Any],
    wt: Path,
    sp: Path | None,
    xc_cache: Path,
    xc_dd: Path,
    home_dir: Path,
    fb_cfg: Path,
    *,
    max_load: float,
    no_idle_wait: bool,
    sustain_idle_s: float,
    label: str,
    extra_env: dict[str, str] | None = None,
    max_retries: int = 8,
) -> dict[str, Any]:
    """Symmetric contamination-guarded xcloom execution matching run_clean_xcodebuild."""
    discarded = 0
    discarded_durations: list[float] = []
    total_waited = 0.0
    last_idle: dict[str, Any] = {}
    for attempt in range(1, max_retries + 2):
        if not no_idle_wait:
            last_idle = wait_for_idle(max_load, True, label=label, sustain_idle_s=sustain_idle_s)
            total_waited += float(last_idle.get("waited_s", 0.0))
        res = run_xcloom_direct(
            xcloom_bin, preset, wt, sp, xc_cache, xc_dd, home_dir, fb_cfg,
            extra_env=extra_env,
            monitor_foreign=not no_idle_wait,
        )
        if no_idle_wait or not res["contaminated"]:
            res["discarded_contaminated_attempts"] = discarded
            res["discarded_durations_s"] = discarded_durations
            res["idle_waited_s"] = round(total_waited, 2)
            res["idle_gate"] = last_idle
            return res
        discarded += 1
        discarded_durations.append(res["wall_s"])
        print(
            f"  [discarded contaminated {label} attempt {attempt}] wall={res['wall_s']}s foreign={res['foreign_builds_seen'][:3]}",
            file=sys.stderr,
            flush=True,
        )
    raise RuntimeError(f"Benchmark round {label} stayed contaminated after {max_retries + 1} attempts")


def _summarize_handoff(runs: list[dict[str, Any]]) -> dict[str, Any]:
    if not runs:
        return {
            "h1_first_switch_wall_s": None,
            "h1_tasks": None,
            "steady_wall_s": summarize_series([]),
            "all_wall_s": summarize_series([]),
            "task_count_median": None,
            "task_sum_s": summarize_series([]),
            "sample_tasks_by_type": {},
        }
    return {
        "h1_first_switch_wall_s": runs[0]["wall_s"],
        "h1_tasks": runs[0].get("summary_task_count"),
        "steady_wall_s": summarize_series([x["wall_s"] for x in runs[1:] if x["rc"] == 0]),
        "all_wall_s": summarize_series([x["wall_s"] for x in runs if x["rc"] == 0]),
        "task_count_median": summarize_series([float(x["summary_task_count"]) for x in runs if "summary_task_count" in x])["median"],
        "task_sum_s": summarize_series([x["summary_task_sum_s"] for x in runs if "summary_task_sum_s" in x]),
        "sample_tasks_by_type": runs[0].get("tasks_by_type", {}),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--presets-file",
        default=None,
        help="Preset JSON file (default: presets.json; e.g. presets_wide_n1.json)",
    )
    ap.add_argument(
        "--presets",
        default=None,
        help="Comma-separated preset names from --presets-file, or 'all' (default: all in file)",
    )
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--stabilize-rounds", type=int, default=3)
    ap.add_argument("--handoff-rounds", type=int, default=3)
    ap.add_argument("--max-load", type=float, default=DEFAULT_MAX_LOAD)
    ap.add_argument("--idle-sustain-s", type=float, default=DEFAULT_IDLE_SUSTAIN_S)
    ap.add_argument("--no-idle-wait", action="store_true")
    ap.add_argument("--tuned-defaults", action="store_true", help="Pass COMPILER_INDEX_STORE_ENABLE=NO ENABLE_DEBUG_DYLIB=NO")
    ap.add_argument("--quiet-ab", action="store_true", help="Also measure 3 rounds of -quiet -hideShellScriptEnvironment")
    ap.add_argument("--no-ablate-xcloom", action="store_true", help="Skip XCLOOM_DIRECT_RECEIPT=0 and RUST_CAR=0 ablations")
    ap.add_argument("--resume", action="store_true", help="Skip presets already completed in out-dir (strict provenance check)")
    ap.add_argument("--work-root", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--project-root", default=None)
    ap.add_argument("--sp-cache-root", default=None)
    ap.add_argument("--xcloom-bin", default=None)
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    presets = load_presets(here, presets_file=args.presets_file)
    if args.presets is None or args.presets.strip().lower() == "all":
        selected = list(presets.keys())
    else:
        selected = [p.strip() for p in args.presets.split(",") if p.strip()]
        unknown = [p for p in selected if p not in presets]
        if unknown:
            ap.error(f"Unknown preset(s) {unknown} not in {args.presets_file or 'presets.json'}")

    work_root = Path(args.work_root).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    home_dir = work_root / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    proj_root = Path(args.project_root).resolve() if args.project_root else None
    sp_root = Path(args.sp_cache_root).resolve() if args.sp_cache_root else None
    out_json = out_dir / "n1_noop_results.json"

    provenance = compute_provenance(here, args.presets_file, args.xcloom_bin)
    existing_apps: dict[str, Any] = {}
    if args.resume and out_json.is_file():
        prev = json.loads(out_json.read_text(encoding="utf-8"))
        check_resume_provenance(prev, provenance)
        if isinstance(prev.get("apps"), dict):
            existing_apps = prev["apps"]

    report: dict[str, Any] = {
        "experiment": "N1_noop_xcodebuild_anatomy",
        "presets_file": provenance["presets_file"],
        "provenance": provenance,
        "host": collect_host_env(args.xcloom_bin),
        "rounds": args.rounds,
        "stabilize_rounds": args.stabilize_rounds,
        "handoff_rounds": args.handoff_rounds,
        "tuned_defaults": args.tuned_defaults,
        "attempted_presets": selected,
        "apps": dict(existing_apps),
    }

    for name in selected:
        if args.resume and isinstance(report["apps"].get(name), dict) and "summary" in report["apps"][name]:
            print(f"\n=== [N1] {name} (resumed: already complete) ===", file=sys.stderr, flush=True)
            continue
        preset = presets[name]
        print(f"\n=== [N1] {name} ===", file=sys.stderr, flush=True)
        app_work = work_root / "n1" / name
        base_repo = prepare_repo_checkout(name, preset, work_root / "repos", home_dir, proj_root)
        wt = add_worktree(base_repo, app_work / "wt1", preset, home_dir)
        dd = app_work / "dd"
        sp = app_work / "SourcePackages" if preset.get("has_remote_spm") else None
        if sp is not None:
            seed_source_packages(name, preset, wt, sp, home_dir, sp_root)

        project_metrics = collect_project_metrics(wt, preset, sp)
        print(
            f"[N1 {name}] metrics: cat={project_metrics['category']} "
            f"xc_targets={project_metrics['xcode_target_count']} "
            f"local_spm_targets={project_metrics['local_spm_target_count']} "
            f"spm_pkgs={project_metrics['spm_resolved_package_count']} "
            f"swift={project_metrics['swift_file_count']} objc={project_metrics['objc_file_count']}",
            file=sys.stderr,
            flush=True,
        )

        env_a = xcode_env()
        cmd = build_xcodebuild_cmd(preset, wt, dd, sp, tuned_defaults=args.tuned_defaults)

        # Warm build (untimed setup to reach steady no-op state)
        print(f"[N1 {name}] warming xcodebuild...", file=sys.stderr, flush=True)
        warm_log = out_dir / "logs" / f"n1_{name}_warm.log"
        warm = run_xcodebuild_timed(cmd, wt, env_a, warm_log, monitor_foreign=False)
        if warm["rc"] != 0:
            print(f"[N1 {name}] WARM BUILD FAILED rc={warm['rc']}", file=sys.stderr, flush=True)
            report["apps"][name] = sanitize_obj_paths({
                "project_metrics": project_metrics,
                "error": f"warm build failed rc={warm['rc']}",
            })
            out_json.write_text(json.dumps(report, indent=2), encoding="utf-8")
            shutil.rmtree(app_work, ignore_errors=True)
            continue

        warm_scheme_metrics = parse_warm_log_scheme_metrics(warm_log.read_text(encoding="utf-8", errors="replace"))
        xb_app_info = find_built_app_in_dd(dd, preset["scheme"])

        # Stabilization no-ops (default 3) so ClangStatCache / llbuild / xcactivitylog reach steady state
        stabilize_runs = []
        for s_idx in range(1, max(1, args.stabilize_rounds) + 1):
            sr = run_xcodebuild_timed(
                cmd, wt, env_a, out_dir / "logs" / f"n1_{name}_stab{s_idx}.log", monitor_foreign=False
            )
            stabilize_runs.append(sr)
        first_noop = stabilize_runs[0]

        # Optional XCLoom Direct warm + equal stabilization rounds + .app structural parity check
        xc_ready = False
        xc_warm_error: str | None = None
        app_parity: dict[str, Any] | None = None
        xc_cache = app_work / "xcloom-cache"
        xc_dd = app_work / "xcloom-dd"
        fb_cfg = write_xcloom_fallback_config(preset, app_work / "fallback.xcloom.json")
        xc_warm_rec: dict[str, Any] | None = None

        if args.xcloom_bin:
            print(f"[N1 {name}] warming xcloom Direct...", file=sys.stderr, flush=True)
            try:
                xc_warm_rec = run_xcloom_direct(args.xcloom_bin, preset, wt, sp, xc_cache, xc_dd, home_dir, fb_cfg)
                if xc_warm_rec["rc"] == 0:
                    # Equal stabilization rounds for xcloom
                    for _ in range(max(1, args.stabilize_rounds)):
                        run_xcloom_direct(args.xcloom_bin, preset, wt, sp, xc_cache, xc_dd, home_dir, fb_cfg)
                    xc_ready = True
                    xc_app_local = Path(xc_warm_rec["app_path_local"]) if xc_warm_rec.get("app_path_local") else None
                    if xb_app_info and xc_app_local and xc_app_local.is_dir():
                        app_parity = compare_app_bundles(xb_app_info[0], xc_app_local)
                        print(
                            f"  [N1 {name}] .app parity: equivalent_core={app_parity['equivalent_core']} "
                            f"plist_diffs={len(app_parity['info_plist_diffs'])} "
                            f"files={app_parity['file_count_xcodebuild']} vs {app_parity['file_count_xcloom']}",
                            file=sys.stderr,
                            flush=True,
                        )
                else:
                    xc_warm_error = f"rc={xc_warm_rec['rc']} {xc_warm_rec.get('stderr_tail', '')}"
            except Exception as exc:
                xc_warm_error = str(exc)
                print(f"  [N1 {name}] xcloom warm error: {xc_warm_error}", file=sys.stderr, flush=True)

        # Timed no-op rounds in ABBA interleaved order when xcloom is ready
        noop_runs: list[dict[str, Any]] = []
        xcloom_runs: list[dict[str, Any]] = []
        execution_order: list[str] = []

        for r in range(1, args.rounds + 1):
            pair = ["xcodebuild", "xcloom"] if (r % 2 == 1) else ["xcloom", "xcodebuild"]
            for eng in pair:
                if eng == "xcodebuild":
                    res = run_clean_xcodebuild(
                        cmd, wt, env_a, out_dir / "logs" / f"n1_{name}_r{r}.log",
                        max_load=args.max_load, no_idle_wait=args.no_idle_wait,
                        sustain_idle_s=args.idle_sustain_s, label=f"N1/{name}/r{r}",
                    )
                    res["swb_processes_after_exit"] = _count_swb_procs()
                    noop_runs.append(res)
                    execution_order.append(f"xb:r{r}")
                    print(
                        f"  [N1 {name} xb r{r}/{args.rounds}] wall={res['wall_s']}s tasks={res['summary_task_count']} "
                        f"pre_task={res['pre_task_wall_s']}s phases={res['phases']} "
                        f"waited={res.get('idle_waited_s', 0)}s discarded={res.get('discarded_contaminated_attempts', 0)}",
                        file=sys.stderr,
                        flush=True,
                    )
                elif eng == "xcloom" and xc_ready and args.xcloom_bin:
                    xr = _run_clean_xcloom(
                        args.xcloom_bin, preset, wt, sp, xc_cache, xc_dd, home_dir, fb_cfg,
                        max_load=args.max_load, no_idle_wait=args.no_idle_wait,
                        sustain_idle_s=args.idle_sustain_s, label=f"N1-xcloom/{name}/r{r}",
                    )
                    xcloom_runs.append(strip_local_app_path(xr))
                    execution_order.append(f"xc:r{r}")
                    print(
                        f"  [N1 {name} xc r{r}/{args.rounds}] wall={xr['wall_s']}s engine={xr['engine']} "
                        f"hits={xr['cache_hits']}/{xr['cache_misses']} receipt_skip={xr['receipt_skip_reason']} "
                        f"dd={xr['dd_mib']}MiB",
                        file=sys.stderr,
                        flush=True,
                    )

        # Optional -quiet A/B comparison (3 rounds)
        quiet_runs: list[dict[str, Any]] = []
        if args.quiet_ab:
            cmd_q = build_xcodebuild_cmd(preset, wt, dd, sp, quiet=True, tuned_defaults=args.tuned_defaults)
            for r in range(1, min(3, args.rounds) + 1):
                qr = run_clean_xcodebuild(
                    cmd_q, wt, env_a, out_dir / "logs" / f"n1_{name}_quiet_r{r}.log",
                    max_load=args.max_load, no_idle_wait=args.no_idle_wait,
                    sustain_idle_s=args.idle_sustain_s, label=f"N1-quiet/{name}/r{r}",
                )
                quiet_runs.append(qr)

        # Optional XCLoom ablations: receipt=0 and rust_car=0
        xcloom_ablations: dict[str, Any] = {}
        if xc_ready and args.xcloom_bin and not args.no_ablate_xcloom:
            ablate_n = min(3, args.rounds)
            for abl_name, abl_env in (
                ("receipt_disabled", {"XCLOOM_DIRECT_RECEIPT": "0"}),
                ("apple_actool", {"XCLOOM_DIRECT_USE_RUST_CAR": "0"}),
            ):
                abl_runs = []
                try:
                    # 1 stabilization round under ablation env before timing
                    run_xcloom_direct(
                        args.xcloom_bin, preset, wt, sp, xc_cache, xc_dd, home_dir, fb_cfg,
                        extra_env=abl_env,
                    )
                    for r in range(1, ablate_n + 1):
                        ar = _run_clean_xcloom(
                            args.xcloom_bin, preset, wt, sp, xc_cache, xc_dd, home_dir, fb_cfg,
                            max_load=args.max_load, no_idle_wait=args.no_idle_wait,
                            sustain_idle_s=args.idle_sustain_s, label=f"N1-xc-{abl_name}/{name}/r{r}",
                            extra_env=abl_env,
                        )
                        abl_runs.append(strip_local_app_path(ar))
                    xcloom_ablations[abl_name] = {
                        "wall_s": summarize_series([x["wall_s"] for x in abl_runs if x["rc"] == 0]),
                        "runs": abl_runs,
                    }
                except Exception as exc:
                    xcloom_ablations[abl_name] = {"error": str(exc)}

        # N1-H: Single-factor session handoff (separated PATH order vs extra env var)
        env_path_only = xcode_env({"PATH": "/sbin:/usr/sbin:/bin:/usr/bin"})
        env_var_only = xcode_env({"AGENT_SESSION_ID": "session-handoff-2"})

        handoff_path_runs: list[dict[str, Any]] = []
        for r in range(1, args.handoff_rounds + 1):
            run_env = env_path_only if r % 2 == 1 else env_a
            res = run_clean_xcodebuild(
                cmd, wt, run_env, out_dir / "logs" / f"n1_{name}_handoff_path_r{r}.log",
                max_load=args.max_load, no_idle_wait=args.no_idle_wait,
                sustain_idle_s=args.idle_sustain_s, label=f"N1-H-path/{name}/r{r}",
            )
            handoff_path_runs.append(res)

        if args.handoff_rounds % 2 == 1:
            # Restore DerivedData back to baseline env_a so round 1 of handoff_env_runs
            # measures AGENT_SESSION_ID in isolation rather than reverting PATH simultaneously.
            run_xcodebuild_timed(cmd, wt, env_a, monitor_foreign=False)

        handoff_env_runs: list[dict[str, Any]] = []
        for r in range(1, args.handoff_rounds + 1):
            run_env = env_var_only if r % 2 == 1 else env_a
            res = run_clean_xcodebuild(
                cmd, wt, run_env, out_dir / "logs" / f"n1_{name}_handoff_env_r{r}.log",
                max_load=args.max_load, no_idle_wait=args.no_idle_wait,
                sustain_idle_s=args.idle_sustain_s, label=f"N1-H-env/{name}/r{r}",
            )
            handoff_env_runs.append(res)

        # Symmetric xcloom handoff check (extra env var)
        xc_handoff_runs: list[dict[str, Any]] = []
        if xc_ready and args.xcloom_bin:
            for r in range(1, args.handoff_rounds + 1):
                extra_h = {"AGENT_SESSION_ID": f"session-handoff-{r % 2}"}
                xr = _run_clean_xcloom(
                    args.xcloom_bin, preset, wt, sp, xc_cache, xc_dd, home_dir, fb_cfg,
                    max_load=args.max_load, no_idle_wait=args.no_idle_wait,
                    sustain_idle_s=args.idle_sustain_s, label=f"N1-H-xc/{name}/r{r}",
                    extra_env=extra_h,
                )
                xc_handoff_runs.append(strip_local_app_path(xr))

        noop_tasks_med = summarize_series([float(x["summary_task_count"]) for x in noop_runs])["median"]
        converged_noop = (noop_tasks_med == 0.0)
        pure_non_task = [
            round(
                x["phases"]["cli_startup_s"]
                + x["phases"]["project_and_pkg_graph_s"]
                + x["phases"]["build_description_s"],
                3,
            )
            for x in noop_runs
            if x["rc"] == 0
        ]

        handoff_path_sum = _summarize_handoff(handoff_path_runs)
        handoff_env_sum = _summarize_handoff(handoff_env_runs)

        summary = {
            "project_metrics": project_metrics,
            "warm_scheme_metrics": warm_scheme_metrics,
            "converged_noop": converged_noop,
            "noop_classification": "converged_noop" if converged_noop else "dirty_noop",
            "warm_build_s": warm["wall_s"],
            "stabilization_walls_s": [x["wall_s"] for x in stabilize_runs],
            "first_noop_wall_s": first_noop["wall_s"],
            "first_noop_tasks": first_noop["summary_task_count"],
            "first_noop_task_sum_s": first_noop["summary_task_sum_s"],
            "noop_wall_s": summarize_series([x["wall_s"] for x in noop_runs if x["rc"] == 0]),
            "pure_non_task_phases_s": summarize_series(pure_non_task),
            "noop_task_sum_s": summarize_series([x["summary_task_sum_s"] for x in noop_runs]),
            "noop_non_task_overhead_s": summarize_series([x["non_task_overhead_s"] for x in noop_runs if x["non_task_overhead_s"] is not None]),
            "noop_task_count_median": noop_tasks_med,
            "phases_median_s": {
                k: summarize_series([x["phases"][k] for x in noop_runs])["median"]
                for k in ("cli_startup_s", "project_and_pkg_graph_s", "build_description_s", "task_execution_wall_s", "teardown_s", "clang_stat_cache_wall_s")
            },
            "idle_wait_total_s": round(sum(x.get("idle_waited_s", 0.0) for x in noop_runs), 2),
            "discarded_contaminated_total": sum(x.get("discarded_contaminated_attempts", 0) for x in noop_runs),
            "quiet_ab_wall_s": summarize_series([x["wall_s"] for x in quiet_runs if x["rc"] == 0]) if quiet_runs else None,
            # Keep handoff_wall_s alias mapped to PATH-order handoff + expose both single-factor arms
            "handoff_wall_s": handoff_path_sum["all_wall_s"],
            "handoff_task_count_median": handoff_path_sum["task_count_median"],
            "handoff_task_sum_s": handoff_path_sum["task_sum_s"],
            "handoff_path_order": handoff_path_sum,
            "handoff_extra_env": handoff_env_sum,
            "noop_sample_tasks_by_type": noop_runs[0]["tasks_by_type"] if noop_runs else {},
            "xcloom_direct_noop_s": summarize_series([x["wall_s"] for x in xcloom_runs if x["rc"] == 0]) if xcloom_runs else None,
            "xcloom_warm_error": xc_warm_error,
            "xcloom_ablations": {k: v.get("wall_s") or v.get("error") for k, v in xcloom_ablations.items()} if xcloom_ablations else None,
            "xcloom_handoff_env_s": summarize_series([x["wall_s"] for x in xc_handoff_runs if x["rc"] == 0]) if xc_handoff_runs else None,
            "app_parity": app_parity,
            "execution_order": execution_order,
        }
        report["apps"][name] = sanitize_obj_paths({
            "project_metrics": project_metrics,
            "warm_scheme_metrics": warm_scheme_metrics,
            "summary": summary,
            "noop_runs": noop_runs,
            "handoff_path_runs": handoff_path_runs,
            "handoff_env_runs": handoff_env_runs,
            "xcloom_runs": xcloom_runs,
            "xcloom_ablations": xcloom_ablations,
            "xcloom_handoff_runs": xc_handoff_runs,
        })
        out_json.write_text(json.dumps(report, indent=2), encoding="utf-8")
        shutil.rmtree(app_work, ignore_errors=True)

    print(f"\n[N1] Wrote {out_json}", file=sys.stderr)


if __name__ == "__main__":
    main()
