#!/usr/bin/env python3
"""Experiment N2: Cross-worktree strategy ladder + .priors edit-after-replay probe.

Tests how Xcode 27's compilation cache and DerivedData behave when building a second
git worktree (wt2) at the exact same commit after wt1 is built:
  S1_separate_dd          Default per-worktree DerivedData (no compilation cache)
  S1_edit_in_wt1          Baseline typed edit in wt1 (warm .priors intact, uncached)
  S2_shared_dd_alt        wt2 building directly into wt1's live DerivedData path (true alternating shared DD)
  S3_shared_dd_concurrent wt1 and wt2 building simultaneously into one DerivedData
  S4_apfs_clone_dd        APFS copy-on-write clone (cp -cR) of wt1's DerivedData into a new path
  S5_apple_cache          COMPILATION_CACHE_ENABLE_CACHING=YES + shared CAS (remarks OFF when timed)
  S6_apple_sdk_prefix     S5 + SWIFT/CLANG_ENABLE_PREFIX_MAPPING=YES
  S7_apple_proj_prefix    S6 + SWIFT/CLANG_ENABLE_PROJECT_PREFIX_MAPPING=YES
  S8_full_prefix_shared   S6 + explicit SWIFT/CLANG_OTHER_PREFIX_MAPPINGS + shared SDK/module caches
  S8_edit_in_wt1          Control: typed edit in wt1 with S8 cache enabled (isolates cache vs .priors loss)
  S8_edit_after_replay    Typed edit in wt2 immediately after S8 replay (exposes .priors loss)
  S9_xcloom_direct        Optional (--xcloom-bin): Direct Engine wt2 sharing CAS with wt1 + .app parity
  S9b_xcloom_apple_actool Optional: S9 with XCLOOM_DIRECT_USE_RUST_CAR=0 (isolates actool vs Rust CAR)
"""
from __future__ import annotations

import argparse
import concurrent.futures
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
    EDIT_E2_INTERNAL_SIG,
    add_worktree,
    apply_typed_edit,
    both_path_spellings,
    build_xcodebuild_cmd,
    clone_source_packages,
    collect_host_env,
    compare_app_reports,
    inspect_app_bundle,
    compute_provenance,
    dir_size_bytes,
    checked_xcode_app,
    load_presets,
    prefix_map_setting,
    prepare_repo_checkout,
    relocate_source_packages_state,
    run_clean_xcodebuild,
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

# Public alias kept for unit test imports
both_spellings = both_path_spellings


def inspect_dwarf_comp_dir(dd: Path) -> str | None:
    """Extract DW_AT_comp_dir from compiled Debug .o files (falling back to .debug.dylib / executable)."""
    inter = dd / "Build" / "Intermediates.noindex"
    candidates: list[Path] = []
    if inter.is_dir():
        for obj in sorted(inter.rglob("Objects-normal/arm64/*.o")):
            if obj.is_file() and obj.stat().st_size > 0:
                candidates.append(obj)
                if len(candidates) >= 8:
                    break
    products = dd / "Build" / "Products" / "Debug-iphonesimulator"
    if products.is_dir():
        for app in sorted(products.glob("*.app")):
            for dylib in sorted(app.glob("*.debug.dylib")):
                if dylib.is_file():
                    candidates.append(dylib)
            exe = app / app.stem
            if exe.is_file():
                candidates.append(exe)

    for target in candidates:
        try:
            out = subprocess.check_output(
                ["xcrun", "dwarfdump", "--debug-info", str(target)],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            for line in out.splitlines():
                if "DW_AT_comp_dir" in line:
                    return sanitize_host_paths(line.strip()[:160])
        except Exception:
            continue
    return None


def filter_s3_error_snippets(log_text: str, limit: int = 6) -> list[str]:
    """Extract genuine database-lock / build-error lines without matching filenames like UnlockFeatureView.swift."""
    out: list[str] = []
    for raw in log_text.splitlines():
        s = raw.strip()
        low = s.lower()
        if (
            "database is locked" in low
            or "unable to attach db" in low
            or low.startswith("error:")
            or ": error:" in low
            or "** build failed **" in low
        ):
            out.append(sanitize_host_paths(s[:220]))
            if len(out) >= limit:
                break
    return out


def run_ladder_once(
    preset_name: str,
    preset: dict[str, Any],
    round_idx: int,
    base_repo: Path,
    work_root: Path,
    out_dir: Path,
    home_dir: Path,
    sp_root: Path | None,
    max_load: float,
    sustain_idle_s: float,
    no_idle_wait: bool,
    xcloom_bin: str | None,
    edit_kind: str,
    with_remarks_probe: bool,
) -> dict[str, Any]:
    rdir = work_root / "n2" / preset_name / f"r{round_idx}"
    if rdir.exists():
        shutil.rmtree(rdir)
    rdir.mkdir(parents=True, exist_ok=True)
    env = xcode_env()

    wt1 = add_worktree(base_repo, rdir / "wt1", preset, home_dir)
    wt2 = add_worktree(base_repo, rdir / "wt2", preset, home_dir)

    sp_master = rdir / "sp-master"
    has_spm = seed_source_packages(preset_name, preset, wt1, sp_master, home_dir, sp_root)

    def clone_sp(dst: Path) -> Path | None:
        if not has_spm:
            return None
        return clone_source_packages(sp_master, dst)

    def gate(tag: str) -> None:
        if not no_idle_wait:
            wait_for_idle(max_load, True, label=f"N2/{preset_name}/r{round_idx}/{tag}", sustain_idle_s=sustain_idle_s)

    def run_timed(
        cmd: list[str],
        cwd: Path,
        log_name: str,
        tag: str,
        reset_fn: Any = None,
    ) -> dict[str, Any]:
        row = run_clean_xcodebuild(
            cmd, cwd, env, out_dir / "logs" / log_name,
            max_load=max_load, no_idle_wait=no_idle_wait,
            sustain_idle_s=sustain_idle_s,
            label=f"N2/{preset_name}/r{round_idx}/{tag}",
            # A retry on a mutated cache changes the measured workload.
            max_retries=8 if reset_fn else 0, reset_before_retry=reset_fn,
        )
        if row["rc"] != 0:
            raise RuntimeError(f"N2 {tag} failed rc={row['rc']}")
        return row

    results: dict[str, Any] = {}

    # --- S1: Separate DerivedData (Xcode default) ---
    dd1_s1 = rdir / "dd_s1_wt1"
    dd2_s1 = rdir / "dd_s1_wt2"
    sp1_s1 = clone_sp(dd1_s1 / "SourcePackages")
    sp2_s1 = clone_sp(dd2_s1 / "SourcePackages")
    gate("S1_wt1")
    r_wt1 = run_xcodebuild_timed(build_xcodebuild_cmd(preset, wt1, dd1_s1, sp1_s1), wt1, env, monitor_foreign=False)

    def reset_s1_wt2() -> None:
        shutil.rmtree(dd2_s1, ignore_errors=True)
        clone_sp(dd2_s1 / "SourcePackages")

    r_s1 = run_timed(
        build_xcodebuild_cmd(preset, wt2, dd2_s1, sp2_s1),
        wt2, f"n2_{preset_name}_r{round_idx}_S1.log", "S1_wt2", reset_fn=reset_s1_wt2,
    )
    r_s1["dd_mib"] = round(dir_size_bytes(dd2_s1) / (1024 ** 2), 2)
    r_s1["wt1_cold_s"] = r_wt1["wall_s"]
    results["S1_separate_dd"] = r_s1

    # --- S1_edit_in_wt1: Baseline typed edit inside wt1 (warm .priors intact, uncached) ---
    edit_path_wt1 = wt1 / preset["edit_file"]
    orig_wt1 = edit_path_wt1.read_text(encoding="utf-8")
    apply_typed_edit(edit_path_wt1, orig_wt1, f"s1wt1_r{round_idx}_try0", edit_kind)
    try:
        r_s1_edit = run_timed(
            build_xcodebuild_cmd(preset, wt1, dd1_s1, sp1_s1),
            wt1, f"n2_{preset_name}_r{round_idx}_S1_edit_wt1.log", "S1_edit_wt1",
        )
        results["S1_edit_in_wt1"] = r_s1_edit
    finally:
        edit_path_wt1.write_text(orig_wt1, encoding="utf-8")
        run_xcodebuild_timed(build_xcodebuild_cmd(preset, wt1, dd1_s1, sp1_s1), wt1, env, monitor_foreign=False)

    # Snapshot clean dd1_s1 before mutating it in S2/S3/S4
    dd1_snap = rdir / "dd_s1_snap"
    subprocess.run(["cp", "-cR", str(dd1_s1), str(dd1_snap)], check=True)

    # --- S4: APFS clone (cp -cR) of wt1's DerivedData into a NEW path ---
    dd2_s4 = rdir / "dd_s4_cloned"

    def prepare_s4() -> Path | None:
        shutil.rmtree(dd2_s4, ignore_errors=True)
        subprocess.run(["cp", "-cR", str(dd1_snap), str(dd2_s4)], check=True)
        sp_out = (dd2_s4 / "SourcePackages") if has_spm else None
        if sp_out is not None:
            relocate_source_packages_state(sp_out)
        return sp_out

    sp2_s4 = prepare_s4()
    r_s4 = run_timed(
        build_xcodebuild_cmd(preset, wt2, dd2_s4, sp2_s4),
        wt2, f"n2_{preset_name}_r{round_idx}_S4.log", "S4_apfs_clone", reset_fn=prepare_s4,
    )
    r_s4["dd_mib"] = round(dir_size_bytes(dd2_s4) / (1024 ** 2), 2)
    r_s4["dd_mib_note"] = "logical st_blocks (APFS CoW clone shares underlying extents with dd1_s1)"
    results["S4_apfs_clone_dd"] = r_s4
    shutil.rmtree(dd2_s4, ignore_errors=True)

    # --- S2: TRUE Shared DerivedData alternating (wt2 builds directly into wt1's LIVE dd1_s1 path) ---
    def reset_s2() -> None:
        shutil.rmtree(dd1_s1, ignore_errors=True)
        subprocess.run(["cp", "-cR", str(dd1_snap), str(dd1_s1)], check=True)
        if sp1_s1 is not None:
            relocate_source_packages_state(sp1_s1)

    r_s2 = run_timed(
        build_xcodebuild_cmd(preset, wt2, dd1_s1, sp1_s1),
        wt2, f"n2_{preset_name}_r{round_idx}_S2.log", "S2_shared_alt", reset_fn=reset_s2,
    )
    results["S2_shared_dd_alt"] = r_s2

    # --- S3: Shared DerivedData concurrent (wt1 & wt2 build simultaneously into dd1_s1) ---
    reset_s2()
    gate("S3_shared_concurrent")
    log_s3_1_path = out_dir / "logs" / f"n2_{preset_name}_r{round_idx}_S3_wt1.log"
    log_s3_2_path = out_dir / "logs" / f"n2_{preset_name}_r{round_idx}_S3_wt2.log"
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(
            run_xcodebuild_timed,
            build_xcodebuild_cmd(preset, wt1, dd1_s1, sp1_s1), wt1, env, log_s3_1_path,
            monitor_foreign=False,
        )
        f2 = ex.submit(
            run_xcodebuild_timed,
            build_xcodebuild_cmd(preset, wt2, dd1_s1, sp1_s1), wt2, env, log_s3_2_path,
            monitor_foreign=False,
        )
        r3_1, r3_2 = f1.result(), f2.result()
    err_lines = filter_s3_error_snippets(
        log_s3_1_path.read_text(errors="replace") + "\n" + log_s3_2_path.read_text(errors="replace")
    )
    results["S3_shared_dd_concurrent"] = {
        "wt1_rc": r3_1["rc"],
        "wt2_rc": r3_2["rc"],
        "wt1_wall_s": r3_1["wall_s"],
        "wt2_wall_s": r3_2["wall_s"],
        "any_failed": (r3_1["rc"] != 0 or r3_2["rc"] != 0),
        "error_snippets": err_lines,
    }
    shutil.rmtree(dd1_s1, ignore_errors=True)
    shutil.rmtree(dd1_snap, ignore_errors=True)
    shutil.rmtree(dd2_s1, ignore_errors=True)

    # Helper for S5/S6/S7: timed run with remarks OFF + optional untimed remarks probe on round 1
    def run_cached_step(step_key: str, tag: str, make_flags: Any, check_dwarf: bool = False) -> dict[str, Any]:
        cas_dir = rdir / f"cas_{tag}"
        dd1 = rdir / f"dd_{tag}_wt1"
        dd2 = rdir / f"dd_{tag}_wt2"
        sp1, sp2 = clone_sp(dd1 / "SourcePackages"), clone_sp(dd2 / "SourcePackages")
        flags_timed = make_flags(cas_dir, False)

        gate(f"{tag}_wt1")
        run_xcodebuild_timed(
            build_xcodebuild_cmd(preset, wt1, dd1, sp1, extra_settings=flags_timed),
            wt1, env, monitor_foreign=False,
        )

        res = run_timed(
            build_xcodebuild_cmd(preset, wt2, dd2, sp2, extra_settings=flags_timed),
            wt2, f"n2_{preset_name}_r{round_idx}_{tag}.log", f"{tag}_wt2",
        )
        res["dd_mib"] = round(dir_size_bytes(dd2) / (1024 ** 2), 2)
        if check_dwarf:
            res["dwarf_comp_dir"] = inspect_dwarf_comp_dir(dd2)

        # Untimed diagnostic remarks probe on round 1 so hit/miss rate is measured without biasing timed wall_s
        if with_remarks_probe and round_idx == 1:
            dd2_diag = rdir / f"dd_{tag}_diag"
            sp2_diag = clone_sp(dd2_diag / "SourcePackages")
            diag = run_xcodebuild_timed(
                build_xcodebuild_cmd(preset, wt2, dd2_diag, sp2_diag, extra_settings=make_flags(cas_dir, True)),
                wt2, env, out_dir / "logs" / f"n2_{preset_name}_r{round_idx}_{tag}_remarks.log",
                monitor_foreign=False,
            )
            res["cache_hits"] = diag["cache_hits"]
            res["cache_misses"] = diag["cache_misses"]
            res["cacheable_total"] = diag["cacheable_total"]
            shutil.rmtree(dd2_diag, ignore_errors=True)

        shutil.rmtree(dd1, ignore_errors=True)
        shutil.rmtree(dd2, ignore_errors=True)
        shutil.rmtree(cas_dir, ignore_errors=True)
        return res

    # --- S5: Plain Apple Compilation Cache ---
    results["S5_apple_cache"] = run_cached_step(
        "S5_apple_cache", "S5",
        lambda cas, rem: [
            "COMPILATION_CACHE_ENABLE_CACHING=YES",
            f"COMPILATION_CACHE_ENABLE_DIAGNOSTIC_REMARKS={'YES' if rem else 'NO'}",
            f"COMPILATION_CACHE_CAS_PATH={cas}",
        ],
    )

    # --- S6: Apple Cache + SDK Prefix Mapping ---
    results["S6_apple_sdk_prefix"] = run_cached_step(
        "S6_apple_sdk_prefix", "S6",
        lambda cas, rem: [
            "COMPILATION_CACHE_ENABLE_CACHING=YES",
            f"COMPILATION_CACHE_ENABLE_DIAGNOSTIC_REMARKS={'YES' if rem else 'NO'}",
            f"COMPILATION_CACHE_CAS_PATH={cas}",
            "SWIFT_ENABLE_PREFIX_MAPPING=YES",
            "CLANG_ENABLE_PREFIX_MAPPING=YES",
        ],
    )

    # --- S7: Apple Cache + SDK + Project Prefix Mapping ---
    results["S7_apple_proj_prefix"] = run_cached_step(
        "S7_apple_proj_prefix", "S7",
        lambda cas, rem: [
            "COMPILATION_CACHE_ENABLE_CACHING=YES",
            f"COMPILATION_CACHE_ENABLE_DIAGNOSTIC_REMARKS={'YES' if rem else 'NO'}",
            f"COMPILATION_CACHE_CAS_PATH={cas}",
            "SWIFT_ENABLE_PREFIX_MAPPING=YES",
            "CLANG_ENABLE_PREFIX_MAPPING=YES",
            "SWIFT_ENABLE_PROJECT_PREFIX_MAPPING=YES",
            "CLANG_ENABLE_PROJECT_PREFIX_MAPPING=YES",
        ],
        check_dwarf=True,
    )

    # --- S8: Full Prefix Mapping + Shared SDK/Module Caches (Best Pure-Apple Tuned Config) ---
    shared_s8 = rdir / "shared_s8"
    dd1_s8, dd2_s8 = rdir / "dd_s8_wt1", rdir / "dd_s8_wt2"
    sp1_s8, sp2_s8 = clone_sp(dd1_s8 / "SourcePackages"), clone_sp(dd2_s8 / "SourcePackages")

    def s8_flags(wt: Path, dd: Path, rem: bool = False) -> list[str]:
        return tuned_xcodebuild_settings(
            wt, dd, shared_s8, remarks=rem, disable_index_store=True, disable_debug_dylib=False
        )

    gate("S8_wt1")
    warm_s8 = run_xcodebuild_timed(
        build_xcodebuild_cmd(preset, wt1, dd1_s8, sp1_s8, extra_settings=s8_flags(wt1, dd1_s8)),
        wt1, env, monitor_foreign=False,
    )

    if warm_s8["rc"]:
        raise RuntimeError("S8 worktree 1 failed to populate the shared cache")
    r_s8 = run_timed(
        build_xcodebuild_cmd(preset, wt2, dd2_s8, sp2_s8, extra_settings=s8_flags(wt2, dd2_s8)),
        wt2, f"n2_{preset_name}_r{round_idx}_S8.log", "S8_wt2",
    )
    r_s8["dd_mib"] = round(dir_size_bytes(dd2_s8) / (1024 ** 2), 2)
    r_s8["dwarf_comp_dir"] = inspect_dwarf_comp_dir(dd2_s8)

    if with_remarks_probe and round_idx == 1:
        dd2_s8_diag = rdir / "dd_s8_diag"
        sp2_s8_diag = clone_sp(dd2_s8_diag / "SourcePackages")
        diag = run_xcodebuild_timed(
            build_xcodebuild_cmd(preset, wt2, dd2_s8_diag, sp2_s8_diag, extra_settings=s8_flags(wt2, dd2_s8_diag, rem=True)),
            wt2, env, out_dir / "logs" / f"n2_{preset_name}_r{round_idx}_S8_remarks.log", monitor_foreign=False,
        )
        r_s8["cache_hits"] = diag["cache_hits"]
        r_s8["cache_misses"] = diag["cache_misses"]
        r_s8["cacheable_total"] = diag["cacheable_total"]
        shutil.rmtree(dd2_s8_diag, ignore_errors=True)

    results["S8_full_prefix_shared"] = r_s8
    # The next edit overwrites this bundle in place. Capture the baseline now.
    s8_report = None
    if xcloom_bin and round_idx == 1:
        s8_report = inspect_app_bundle(checked_xcode_app(dd2_s8, preset["scheme"]))

    # --- S8_edit_in_wt1 (control: local S8-cached edit with intact .priors) ---
    apply_typed_edit(edit_path_wt1, orig_wt1, f"s8wt1_r{round_idx}_try0", edit_kind)
    try:
        r_s8_edit_wt1 = run_timed(
            build_xcodebuild_cmd(preset, wt1, dd1_s8, sp1_s8, extra_settings=s8_flags(wt1, dd1_s8)),
            wt1, f"n2_{preset_name}_r{round_idx}_S8_edit_wt1.log", "S8_edit_in_wt1",
        )
        results["S8_edit_in_wt1"] = r_s8_edit_wt1
    finally:
        edit_path_wt1.write_text(orig_wt1, encoding="utf-8")

    # --- S8_edit_after_replay (1-line typed edit in wt2 after cache replay: exposes .priors loss) ---
    edit_path_wt2 = wt2 / preset["edit_file"]
    orig_wt2 = edit_path_wt2.read_text(encoding="utf-8")
    apply_typed_edit(edit_path_wt2, orig_wt2, f"s8wt2_r{round_idx}_try0", edit_kind)
    try:
        r_s8_edit = run_timed(
            build_xcodebuild_cmd(preset, wt2, dd2_s8, sp2_s8, extra_settings=s8_flags(wt2, dd2_s8)),
            wt2, f"n2_{preset_name}_r{round_idx}_S8_edit.log", "S8_edit_after_replay",
        )
        results["S8_edit_after_replay"] = r_s8_edit
    finally:
        edit_path_wt2.write_text(orig_wt2, encoding="utf-8")

    # --- S9 (optional): XCLoom Direct Engine wt2 sharing Direct CAS + .app parity + Rust CAR ablation ---
    if xcloom_bin:
        for s9_key, extra_env in (
            ("S9_xcloom_direct", None),
            ("S9b_xcloom_apple_actool", {"XCLOOM_DIRECT_USE_RUST_CAR": "0"}),
        ):
            xc_cache = rdir / f"xc_cache_{s9_key}"
            xc_dd1, xc_dd2 = rdir / f"xc_dd1_{s9_key}", rdir / f"xc_dd2_{s9_key}"
            sp_xc1, sp_xc2 = clone_sp(rdir / f"sp_xc1_{s9_key}"), clone_sp(rdir / f"sp_xc2_{s9_key}")
            fb_cfg = write_xcloom_fallback_config(preset, rdir / f"fallback_{s9_key}.xcloom.json")
            try:
                gate(f"{s9_key}_wt1")
                warm = run_xcloom_direct(xcloom_bin, preset, wt1, sp_xc1, xc_cache, xc_dd1, home_dir, fb_cfg, extra_env=extra_env)
                if warm["rc"]:
                    raise RuntimeError(f"{s9_key} warm-up failed rc={warm['rc']}")
                gate(f"{s9_key}_wt2")
                r_s9 = run_xcloom_direct(
                    xcloom_bin, preset, wt2, sp_xc2, xc_cache, xc_dd2, home_dir, fb_cfg,
                    extra_env=extra_env, monitor_foreign=not no_idle_wait,
                )
                if r_s9["rc"] == 0 and s8_report is not None:
                    r_s9["app_parity_vs_s8"] = compare_app_reports(
                        s8_report, inspect_app_bundle(Path(r_s9["app_path_local"]))
                    )
                results[s9_key] = strip_local_app_path(r_s9)
            except Exception as exc:
                results[s9_key] = {"error": sanitize_host_paths(str(exc)), "rc": 1}
            finally:
                shutil.rmtree(xc_cache, ignore_errors=True)
                shutil.rmtree(xc_dd1, ignore_errors=True)
                shutil.rmtree(xc_dd2, ignore_errors=True)

    shutil.rmtree(dd1_s8, ignore_errors=True)
    shutil.rmtree(dd2_s8, ignore_errors=True)
    shutil.rmtree(shared_s8, ignore_errors=True)
    shutil.rmtree(rdir, ignore_errors=True)
    return sanitize_obj_paths(results)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--presets-file", default=None)
    ap.add_argument("--presets", default="food-truck,swiftfin,icecubes")
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--edit-kind", default=EDIT_E2_INTERNAL_SIG)
    ap.add_argument("--max-load", type=float, default=DEFAULT_MAX_LOAD)
    ap.add_argument("--idle-sustain-s", type=float, default=DEFAULT_IDLE_SUSTAIN_S)
    ap.add_argument("--no-idle-wait", action="store_true")
    ap.add_argument("--no-remarks-probe", action="store_true")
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
        "experiment": "N2_worktree_strategy_ladder",
        "provenance": compute_provenance(here, args.presets_file, args.xcloom_bin),
        "host": collect_host_env(args.xcloom_bin),
        "rounds": args.rounds,
        "edit_kind": args.edit_kind,
        "apps": {},
    }

    steps_timed = [
        "S1_separate_dd",
        "S2_shared_dd_alt",
        "S4_apfs_clone_dd",
        "S5_apple_cache",
        "S6_apple_sdk_prefix",
        "S7_apple_proj_prefix",
        "S8_full_prefix_shared",
        "S8_edit_in_wt1",
        "S8_edit_after_replay",
        "S1_edit_in_wt1",
    ]
    if args.xcloom_bin:
        steps_timed.extend(["S9_xcloom_direct", "S9b_xcloom_apple_actool"])

    for name in selected:
        preset = presets[name]
        print(f"\n=== [N2] {name} ({args.rounds} rounds, edit={args.edit_kind}) ===", file=sys.stderr, flush=True)
        base_repo = prepare_repo_checkout(name, preset, work_root / "repos", home_dir, proj_root)
        round_rows = []
        for r in range(1, args.rounds + 1):
            row = run_ladder_once(
                name, preset, r, base_repo, work_root, out_dir, home_dir, sp_root,
                args.max_load, args.idle_sustain_s, args.no_idle_wait, args.xcloom_bin,
                args.edit_kind, not args.no_remarks_probe,
            )
            round_rows.append(row)
            s5 = row["S5_apple_cache"]
            s8 = row["S8_full_prefix_shared"]
            print(
                f"  [N2 {name} r{r}] S1={row['S1_separate_dd']['wall_s']}s "
                f"S2={row['S2_shared_dd_alt']['wall_s']}s S3_fail={row['S3_shared_dd_concurrent']['any_failed']} "
                f"S4={row['S4_apfs_clone_dd']['wall_s']}s S5={s5['wall_s']}s S8={s8['wall_s']}s "
                f"S8_edit_wt1={row['S8_edit_in_wt1']['wall_s']}s(scq={row['S8_edit_in_wt1']['swift_compile_queries']}) "
                f"S8_edit_replay={row['S8_edit_after_replay']['wall_s']}s(scq={row['S8_edit_after_replay']['swift_compile_queries']}) "
                f"S1_edit={row['S1_edit_in_wt1']['wall_s']}s(scq={row['S1_edit_in_wt1']['swift_compile_queries']})",
                file=sys.stderr,
                flush=True,
            )

        summary: dict[str, Any] = {}
        for k in steps_timed:
            vals = [row[k]["wall_s"] for row in round_rows if k in row and row[k].get("rc", 0) == 0 and "wall_s" in row[k]]
            entry: dict[str, Any] = {"wall_s": summarize_series(vals)}
            if not k.startswith("S9"):
                hits = [row[k].get("cache_hits", 0) for row in round_rows if k in row]
                tot = [row[k].get("cacheable_total", 0) for row in round_rows if k in row]
                tasks = [row[k].get("summary_task_count", 0) for row in round_rows if k in row]
                scq = [row[k].get("swift_compile_queries", 0) for row in round_rows if k in row]
                entry["cache_hits_median"] = summarize_series([float(x) for x in hits])["median"]
                entry["cacheable_total_median"] = summarize_series([float(x) for x in tot])["median"]
                entry["tasks_median"] = summarize_series([float(x) for x in tasks])["median"]
                entry["swift_compile_queries_median"] = summarize_series([float(x) for x in scq])["median"]
                if "dd_mib" in round_rows[0].get(k, {}):
                    entry["dd_mib_median"] = summarize_series([float(row[k]["dd_mib"]) for row in round_rows])["median"]
                if "dwarf_comp_dir" in round_rows[0].get(k, {}):
                    entry["dwarf_comp_dir"] = round_rows[0][k]["dwarf_comp_dir"]
            else:
                if "dd_mib" in round_rows[0].get(k, {}):
                    entry["dd_mib_median"] = summarize_series([float(row[k]["dd_mib"]) for row in round_rows if "dd_mib" in row.get(k, {})])["median"]
                if "app_parity_vs_s8" in round_rows[0].get(k, {}):
                    entry["app_parity_vs_s8"] = round_rows[0][k]["app_parity_vs_s8"]
            summary[k] = entry

        s3_fails = sum(1 for row in round_rows if row["S3_shared_dd_concurrent"]["any_failed"])
        summary["S3_shared_dd_concurrent"] = {
            "rounds": len(round_rows),
            "failed_rounds": s3_fails,
            "sample_errors": next(
                (row["S3_shared_dd_concurrent"]["error_snippets"] for row in round_rows if row["S3_shared_dd_concurrent"]["error_snippets"]),
                [],
            ),
        }

        report["apps"][name] = {"summary": summary, "rounds": round_rows}
        (out_dir / "n2_worktree_ladder_results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"\n[N2] Wrote {out_dir / 'n2_worktree_ladder_results.json'}", file=sys.stderr)


if __name__ == "__main__":
    main()
