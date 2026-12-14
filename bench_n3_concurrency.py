#!/usr/bin/env python3
"""Experiment N3: Synchronous burst concurrency scaling across N = 1, 2, 4, 8, 12, 16, 20 parallel worktrees.

Measures burst makespan throughput (builds/hr = ok_count / batch_wall_s * 3600), worker p50/p95,
host load, and failure rate when N independent git worktrees invoke xcodebuild simultaneously
on one Mac (typed edit per worktree, isolated DerivedData), plus an optional --xcloom-bin
Direct Engine comparison curve in ABBA repeat order using one shared <= 1 Hz monitor and
file-redirected logs (zero Python GIL pipe parsing overhead).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_common import (
    DEFAULT_IDLE_SUSTAIN_S,
    DEFAULT_MAX_LOAD,
    EDIT_E2_INTERNAL_SIG,
    ContaminationMonitor,
    add_worktree,
    apply_typed_edit,
    build_xcodebuild_cmd,
    clone_source_packages,
    collect_host_env,
    compute_provenance,
    load_presets,
    prepare_repo_checkout,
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


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--presets-file", default=None)
    ap.add_argument("--presets", default="food-truck,swiftfin")
    ap.add_argument("--levels", default="1,2,4,8,12,16,20")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--edit-kind", default=EDIT_E2_INTERNAL_SIG)
    ap.add_argument("--tuned-defaults", action="store_true")
    ap.add_argument("--tuned-jobs", action="store_true", help="Pass -jobs max(1, ceil(ncpu/N)) to xcodebuild")
    ap.add_argument("--max-load", type=float, default=DEFAULT_MAX_LOAD)
    ap.add_argument("--idle-sustain-s", type=float, default=DEFAULT_IDLE_SUSTAIN_S)
    ap.add_argument("--no-idle-wait", action="store_true")
    ap.add_argument("--work-root", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--project-root", default=None)
    ap.add_argument("--sp-cache-root", default=None)
    ap.add_argument("--xcloom-bin", default=None)
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    presets = load_presets(here, presets_file=args.presets_file)
    selected = [p.strip() for p in args.presets.split(",") if p.strip()]
    levels = [int(x.strip()) for x in args.levels.split(",") if x.strip()]
    max_n = max(levels)
    work_root = Path(args.work_root).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    home_dir = work_root / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    proj_root = Path(args.project_root).resolve() if args.project_root else None
    sp_root = Path(args.sp_cache_root).resolve() if args.sp_cache_root else None

    host_env = collect_host_env(args.xcloom_bin)
    logical_cpus = int(host_env.get("logical_cpus") or os.cpu_count() or 1)

    report: dict[str, Any] = {
        "experiment": "N3_burst_concurrency_scaling",
        "provenance": compute_provenance(here, args.presets_file, args.xcloom_bin),
        "host": host_env,
        "levels": levels,
        "repeats": args.repeats,
        "edit_kind": args.edit_kind,
        "tuned_defaults": args.tuned_defaults,
        "tuned_jobs": args.tuned_jobs,
        "apps": {},
    }

    for name in selected:
        preset = presets[name]
        print(f"\n=== [N3] {name} (N={levels}, repeats={args.repeats}, edit={args.edit_kind}) ===", file=sys.stderr, flush=True)
        app_dir = work_root / "n3" / name
        base_repo = prepare_repo_checkout(name, preset, work_root / "repos", home_dir, proj_root)
        env = xcode_env()

        sp_master = app_dir / "sp-master"
        wt0 = add_worktree(base_repo, app_dir / "wt_0", preset, home_dir)
        has_spm = seed_source_packages(name, preset, wt0, sp_master, home_dir, sp_root)

        wts: list[Path] = [wt0]
        dds: list[Path] = [app_dir / "dd_0"]
        sps: list[Path | None] = []
        sp0 = app_dir / "dd_0" / "SourcePackages" if has_spm else None
        if sp0 is not None and not sp0.exists():
            clone_source_packages(sp_master, sp0)
        sps.append(sp0)

        print(f"[N3 {name}] warming wt_0...", file=sys.stderr, flush=True)
        w0 = run_xcodebuild_timed(
            build_xcodebuild_cmd(preset, wt0, dds[0], sp0, tuned_defaults=args.tuned_defaults),
            wt0, env, monitor_foreign=False, use_file_redirect=True,
        )
        if w0["rc"] != 0:
            report["apps"][name] = {"error": f"wt_0 warm failed rc={w0['rc']}"}
            (out_dir / "n3_concurrency_results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            shutil.rmtree(app_dir, ignore_errors=True)
            continue

        for i in range(1, max_n):
            wti = add_worktree(base_repo, app_dir / f"wt_{i}", preset, home_dir)
            ddi = app_dir / f"dd_{i}"
            spi = ddi / "SourcePackages" if has_spm else None
            if spi is not None and not spi.exists():
                clone_source_packages(sp_master, spi)
            wts.append(wti)
            dds.append(ddi)
            sps.append(spi)

        print(f"[N3 {name}] warming wt_1..wt_{max_n - 1} (4 workers)...", file=sys.stderr, flush=True)
        warm_failures: list[tuple[int, int]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = {
                ex.submit(
                    run_xcodebuild_timed,
                    build_xcodebuild_cmd(preset, wts[i], dds[i], sps[i], tuned_defaults=args.tuned_defaults),
                    wts[i], env, monitor_foreign=False, use_file_redirect=True,
                ): i
                for i in range(1, max_n)
            }
            for fut, idx in futs.items():
                wr = fut.result()
                if wr["rc"] != 0:
                    warm_failures.append((idx, wr["rc"]))
        if warm_failures:
            report["apps"][name] = {"error": f"xcodebuild warm failures: {warm_failures[:5]}"}
            (out_dir / "n3_concurrency_results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            shutil.rmtree(app_dir, ignore_errors=True)
            continue

        # Optional XCLoom warm slots (checking every return code)
        xc_cache = app_dir / "xc-cache"
        xc_dds = [app_dir / f"xc_dd_{i}" for i in range(max_n)]
        fb_cfg = write_xcloom_fallback_config(preset, app_dir / "fallback.xcloom.json")
        xc_ready = False
        xc_warm_error: str | None = None
        if args.xcloom_bin:
            print(f"[N3 {name}] warming xcloom Direct for wt_0..wt_{max_n - 1}...", file=sys.stderr, flush=True)
            try:
                wxc0 = run_xcloom_direct(args.xcloom_bin, preset, wts[0], sps[0], xc_cache, xc_dds[0], home_dir, fb_cfg)
                if wxc0["rc"] != 0:
                    raise RuntimeError(f"xcloom warm slot 0 failed rc={wxc0['rc']}")
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                    futs = {
                        ex.submit(run_xcloom_direct, args.xcloom_bin, preset, wts[i], sps[i], xc_cache, xc_dds[i], home_dir, fb_cfg): i
                        for i in range(1, max_n)
                    }
                    for fut, idx in futs.items():
                        wr = fut.result()
                        if wr["rc"] != 0:
                            raise RuntimeError(f"xcloom warm slot {idx} failed rc={wr['rc']}")
                xc_ready = True
            except Exception as exc:
                xc_warm_error = str(exc)
                print(f"  [N3 {name}] xcloom warm failed: {xc_warm_error}", file=sys.stderr, flush=True)

        base_edit_contents = [(wts[i] / preset["edit_file"]).read_text(encoding="utf-8") for i in range(max_n)]
        app_levels: dict[str, Any] = {}

        for n in levels:
            xb_batches: list[dict[str, Any]] = []
            xc_batches: list[dict[str, Any]] = []
            jobs_n = max(1, math.ceil(logical_cpus / n)) if args.tuned_jobs else None

            for rep in range(1, args.repeats + 1):
                order = ["xcodebuild", "xcloom"] if (rep % 2 == 1) else ["xcloom", "xcodebuild"]
                for eng in order:
                    if eng == "xcloom" and not xc_ready:
                        continue
                    idle_info: dict[str, Any] = {}
                    if not args.no_idle_wait:
                        idle_info = wait_for_idle(
                            args.max_load, True, label=f"N3/{name}/{eng}/N={n}/r{rep}",
                            sustain_idle_s=args.idle_sustain_s,
                        )
                    for i in range(n):
                        ep = wts[i] / preset["edit_file"]
                        apply_typed_edit(ep, base_edit_contents[i], f"n3_{eng}_N{n}_r{rep}_w{i}", args.edit_kind)
                    try:
                        lb = round(os.getloadavg()[0], 2)
                        t0 = time.monotonic()
                        with ContaminationMonitor(poll_interval_s=1.0) as mon:
                            with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
                                if eng == "xcodebuild":
                                    futs = [
                                        ex.submit(
                                            run_xcodebuild_timed,
                                            build_xcodebuild_cmd(
                                                preset, wts[i], dds[i], sps[i],
                                                jobs=jobs_n, tuned_defaults=args.tuned_defaults,
                                            ),
                                            wts[i], env, monitor_foreign=False, use_file_redirect=True,
                                        )
                                        for i in range(n)
                                    ]
                                else:
                                    assert args.xcloom_bin is not None
                                    futs = [
                                        ex.submit(
                                            run_xcloom_direct,
                                            args.xcloom_bin, preset, wts[i], sps[i], xc_cache, xc_dds[i], home_dir, fb_cfg,
                                            monitor_foreign=False,
                                        )
                                        for i in range(n)
                                    ]
                                res_list = [f.result() for f in futs]
                        batch_wall = round(time.monotonic() - t0, 3)
                        la = round(os.getloadavg()[0], 2)
                        contaminated = mon.contaminated
                        foreign_seen = sorted(mon.foreign_seen)[:5]
                    finally:
                        for i in range(n):
                            (wts[i] / preset["edit_file"]).write_text(base_edit_contents[i], encoding="utf-8")

                    ok_walls = [r["wall_s"] for r in res_list if r["rc"] == 0]
                    fails = sum(1 for r in res_list if r["rc"] != 0)
                    stats = summarize_series(ok_walls)
                    tput_hr = round((len(ok_walls) / batch_wall) * 3600.0, 1) if batch_wall > 0 else 0.0
                    batch_rec = {
                        "repeat": rep,
                        "batch_wall_s": batch_wall,
                        "ok_count": len(ok_walls),
                        "fail_count": fails,
                        "worker_wall_s": stats,
                        "batch_makespan_builds_per_hr": tput_hr,
                        "throughput_builds_per_hr": tput_hr,
                        "load_before": lb,
                        "load_after": la,
                        "idle_waited_s": idle_info.get("waited_s", 0.0),
                        "contaminated": contaminated,
                        "foreign_builds_seen": foreign_seen,
                    }
                    if eng == "xcodebuild":
                        xb_batches.append(batch_rec)
                    else:
                        batch_rec["dd_mib_median"] = summarize_series([r["dd_mib"] for r in res_list if "dd_mib" in r])["median"]
                        xc_batches.append(batch_rec)
                    print(
                        f"  [N3 {name} {eng:10s} N={n:2d} r{rep}] batch={batch_wall}s "
                        f"p50={stats['median']}s p95={stats['p95']}s makespan_tput={tput_hr}/hr fails={fails} "
                        f"contaminated={contaminated}",
                        file=sys.stderr,
                        flush=True,
                    )

            app_levels[str(n)] = {
                "xcodebuild": {
                    "p50_median_s": summarize_series([b["worker_wall_s"]["median"] for b in xb_batches if b["worker_wall_s"]["median"] is not None])["median"],
                    "p95_median_s": summarize_series([b["worker_wall_s"]["p95"] for b in xb_batches if b["worker_wall_s"]["p95"] is not None])["median"],
                    "batch_wall_median_s": summarize_series([b["batch_wall_s"] for b in xb_batches])["median"],
                    "throughput_builds_per_hr_median": summarize_series([b["throughput_builds_per_hr"] for b in xb_batches])["median"],
                    "total_fails": sum(b["fail_count"] for b in xb_batches),
                    "contaminated_batches": sum(1 for b in xb_batches if b["contaminated"]),
                    "batches": xb_batches,
                },
                "xcloom_direct": (
                    {
                        "p50_median_s": summarize_series([b["worker_wall_s"]["median"] for b in xc_batches if b["worker_wall_s"]["median"] is not None])["median"],
                        "p95_median_s": summarize_series([b["worker_wall_s"]["p95"] for b in xc_batches if b["worker_wall_s"]["p95"] is not None])["median"],
                        "batch_wall_median_s": summarize_series([b["batch_wall_s"] for b in xc_batches])["median"],
                        "throughput_builds_per_hr_median": summarize_series([b["throughput_builds_per_hr"] for b in xc_batches])["median"],
                        "total_fails": sum(b["fail_count"] for b in xc_batches),
                        "contaminated_batches": sum(1 for b in xc_batches if b["contaminated"]),
                        "batches": xc_batches,
                    }
                    if xc_batches else ({"error": xc_warm_error} if xc_warm_error else None)
                ),
            }
            report["apps"][name] = sanitize_obj_paths(app_levels)
            (out_dir / "n3_concurrency_results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

        shutil.rmtree(app_dir, ignore_errors=True)

    print(f"\n[N3] Wrote {out_dir / 'n3_concurrency_results.json'}", file=sys.stderr)


if __name__ == "__main__":
    main()
