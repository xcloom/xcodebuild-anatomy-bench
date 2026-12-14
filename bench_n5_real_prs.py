#!/usr/bin/env python3
"""Experiment N5: Realistic daily iOS development replaying real merged open-source PRs.

Replays real public GitHub PRs across 5 realistic categories (exact base -> merge
commits verified against real_prs.json, zero synthetic edits):
  1. Real UI View PRs (IceCubesApp #2508, Swiftfin #2506)
  2. Real .xcstrings localization PR (IceCubesApp #2503)
  3. Real cross-SwiftPM-package + unit test PRs (IceCubesApp #2514, NetNewsWire #5588)
  4. Real 13-file 4-module Public Model + .xcstrings + tests PR (IceCubesApp #2494)
     + authentic mid-PR broken build (asserting rc != 0 and recording time-to-first-error)
  5. Real multi-file Storyboard + JS + file-deletion refactor (NetNewsWire #5556)
  6. Branch round-trip (base -> PR -> base) separating first-apply (round 1 cold PR)
     from repeat-apply (rounds 2..N cached replay) and preserving prep file mtimes
     when generated contents are unchanged.
"""
from __future__ import annotations

import argparse
import hashlib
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
    build_xcodebuild_cmd,
    clean_env,
    clone_source_packages,
    collect_host_env,
    compute_provenance,
    load_presets,
    run_clean_xcodebuild,
    run_git,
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


def fetch_exact_commit_pair(repo_url: str, pr_item: dict[str, Any], repo_dir: Path, home_dir: Path) -> tuple[str, str]:
    """Fetch exact base_sha and merge_sha from GitHub (fails closed if merge^1 != pinned base_sha)."""
    base_sha = pr_item["base_sha"]
    merge_sha = pr_item["merge_sha"]
    if len(base_sha) != 40 or len(merge_sha) != 40:
        raise ValueError(f"PR {pr_item.get('id')} must pin full 40-char base_sha and merge_sha")

    run_git(["fetch", "--quiet", "--depth", "2", repo_url, merge_sha], home_dir, cwd=repo_dir, allow_proxy=True)
    parents = run_git(["rev-list", "--parents", "-n", "1", merge_sha], home_dir, cwd=repo_dir).stdout.strip().split()
    if len(parents) >= 2 and parents[1] != base_sha:
        # Fetch base_sha explicitly too so we can verify whether it's an ancestor or mismatch
        run_git(["fetch", "--quiet", "--depth", "1", repo_url, base_sha], home_dir, cwd=repo_dir, allow_proxy=True)
        raise RuntimeError(
            f"PR {pr_item['id']} base_sha mismatch: pinned base_sha={base_sha} != merge^1={parents[1]}"
        )
    if len(parents) < 2:
        run_git(["fetch", "--quiet", "--depth", "1", repo_url, base_sha], home_dir, cwd=repo_dir, allow_proxy=True)
    return base_sha, merge_sha


def _snapshot_untracked_prep_files(repo_dir: Path) -> dict[Path, tuple[bytes, float, float]]:
    """Snapshot untracked generated files (bytes + atime/mtime) so unchanged prep outputs keep their mtime."""
    out: dict[Path, tuple[bytes, float, float]] = {}
    p = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "ls-files", "--others"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    for rel in p.stdout.splitlines():
        rel_s = rel.strip()
        if not rel_s:
            continue
        fp = repo_dir / rel_s
        if fp.is_file() and fp.stat().st_size <= 1_048_576:
            st = fp.stat()
            out[fp] = (fp.read_bytes(), st.st_atime, st.st_mtime)
    return out


def checkout_clean(repo_dir: Path, sha: str, preset: dict[str, Any], home_dir: Path) -> None:
    """Switch commit cleanly while preserving mtime on unchanged prep_cmd outputs (avoids xcodebuild mtime penalty)."""
    prev_prep = _snapshot_untracked_prep_files(repo_dir) if preset.get("prep_cmd") else {}
    run_git(["checkout", "--quiet", "--force", sha], home_dir, cwd=repo_dir)
    run_git(["clean", "-fdq"], home_dir, cwd=repo_dir)
    if preset.get("prep_cmd"):
        prep_env = clean_env(home_dir, {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"})
        subprocess.run(
            ["/bin/bash", "-euo", "pipefail", "-c", preset["prep_cmd"]],
            cwd=str(repo_dir),
            env=prep_env,
            check=True,
        )
        for fp, (old_bytes, old_atime, old_mtime) in prev_prep.items():
            if fp.is_file() and fp.read_bytes() == old_bytes:
                os.utime(fp, (old_atime, old_mtime))


def run_pr_scenario(
    pr: dict[str, Any],
    preset: dict[str, Any],
    rounds: int,
    work_root: Path,
    out_dir: Path,
    home_dir: Path,
    project_root: Path | None,
    sp_root: Path | None,
    max_load: float,
    sustain_idle_s: float,
    no_idle_wait: bool,
    xcloom_bin: str | None,
) -> dict[str, Any]:
    pr_id = pr["id"]
    print(f"\n=== [N5] {pr_id} ({pr['repo']}#{pr['pr_number']}: {pr['title']}) ===", file=sys.stderr, flush=True)
    pdir = work_root / "n5" / pr_id
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True, exist_ok=True)
    wt = pdir / "repo"

    local_src = (project_root / preset["local_dir"]) if project_root else None
    if local_src and (local_src / ".git").exists():
        run_git(["clone", "--quiet", "--no-hardlinks", str(local_src), str(wt)], home_dir)
    else:
        run_git(["init", "--quiet", str(wt)], home_dir)

    base_sha, merge_sha = fetch_exact_commit_pair(pr["repo"], pr, wt, home_dir)
    diff_stat = run_git(["diff", "--shortstat", base_sha, merge_sha], home_dir, cwd=wt).stdout.strip()
    changed_files = [
        l.strip() for l in run_git(["diff", "--name-only", base_sha, merge_sha], home_dir, cwd=wt).stdout.splitlines() if l.strip()
    ]
    print(f"  [N5 {pr_id}] base={base_sha[:10]} merge={merge_sha[:10]} ({diff_stat})", file=sys.stderr, flush=True)

    checkout_clean(wt, base_sha, preset, home_dir)
    sp_master = pdir / "sp-master"
    has_spm = seed_source_packages(pr["preset"], preset, wt, sp_master, home_dir, sp_root)

    def clone_sp(dst: Path) -> Path | None:
        if not has_spm:
            return None
        return clone_source_packages(sp_master, dst)

    env = xcode_env()
    out: dict[str, Any] = {
        "pr": pr,
        "resolved_base_sha": base_sha,
        "resolved_merge_sha": merge_sha,
        "diff_shortstat": diff_stat,
        "changed_files_count": len(changed_files),
        "changed_files": changed_files,
        "modes": {},
    }

    # Test 2 Apple modes: plain xcodebuild vs tuned xcodebuild (compilation cache enabled, remarks OFF when timed)
    for mode_name, extra_fn in [
        ("xcodebuild_default", lambda cas: []),
        (
            "xcodebuild_cached",
            lambda cas: [
                "COMPILATION_CACHE_ENABLE_CACHING=YES",
                "COMPILATION_CACHE_ENABLE_DIAGNOSTIC_REMARKS=NO",
                f"COMPILATION_CACHE_CAS_PATH={cas}",
                "COMPILER_INDEX_STORE_ENABLE=NO",
            ],
        ),
    ]:
        dd = pdir / f"dd_{mode_name}"
        cas = pdir / f"cas_{mode_name}"
        sp = clone_sp(dd / "SourcePackages")
        extra = extra_fn(cas)
        cmd = build_xcodebuild_cmd(preset, wt, dd, sp, extra_settings=extra)

        checkout_clean(wt, base_sha, preset, home_dir)
        print(f"  [N5 {pr_id}/{mode_name}] warming base {base_sha[:8]}...", file=sys.stderr, flush=True)
        w = run_xcodebuild_timed(cmd, wt, env, out_dir / "logs" / f"n5_{pr_id}_{mode_name}_warm.log", monitor_foreign=False)
        if w["rc"] != 0:
            print(f"  [N5 {pr_id}/{mode_name}] WARM FAILED rc={w['rc']}", file=sys.stderr, flush=True)
            out["modes"][mode_name] = {"error": f"warm base failed rc={w['rc']}"}
            shutil.rmtree(dd, ignore_errors=True)
            shutil.rmtree(cas, ignore_errors=True)
            continue

        apply_runs: list[dict[str, Any]] = []
        revert_runs: list[dict[str, Any]] = []
        broken_runs: list[dict[str, Any]] = []

        for r in range(1, rounds + 1):
            # Optional: authentic mid-PR broken build (asserts rc != 0 and captures time-to-first-error)
            if pr.get("broken_paths") and r == 1:
                def _setup_broken() -> None:
                    checkout_clean(wt, base_sha, preset, home_dir)
                    run_git(["checkout", "--quiet", merge_sha, "--", *pr["broken_paths"]], home_dir, cwd=wt)

                _setup_broken()
                rb = run_clean_xcodebuild(
                    cmd, wt, env, out_dir / "logs" / f"n5_{pr_id}_{mode_name}_broken_r{r}.log",
                    max_load=max_load, no_idle_wait=no_idle_wait, sustain_idle_s=sustain_idle_s,
                    label=f"N5/{pr_id}/{mode_name}/broken", reset_before_retry=_setup_broken,
                )
                if rb["rc"] == 0:
                    raise RuntimeError(f"N5 {pr_id} {mode_name} broken_paths unexpectedly succeeded (rc=0)")
                broken_runs.append(rb)
                print(
                    f"    [N5 {pr_id} {mode_name} broken] rc={rb['rc']} wall={rb['wall_s']}s "
                    f"first_error={rb['milestones'].get('t_first_error')}s tasks={rb['summary_task_count']}",
                    file=sys.stderr,
                    flush=True,
                )
                checkout_clean(wt, base_sha, preset, home_dir)
                run_xcodebuild_timed(cmd, wt, env, monitor_foreign=False)

            # Snapshot DD before apply so contaminated retries are 100% idempotent
            dd_snap = pdir / f"dd_{mode_name}_snap"
            shutil.rmtree(dd_snap, ignore_errors=True)
            subprocess.run(["cp", "-cR", str(dd), str(dd_snap)], check=True)

            def _reset_apply() -> None:
                shutil.rmtree(dd, ignore_errors=True)
                subprocess.run(["cp", "-cR", str(dd_snap), str(dd)], check=True)
                checkout_clean(wt, merge_sha, preset, home_dir)

            checkout_clean(wt, merge_sha, preset, home_dir)
            ra = run_clean_xcodebuild(
                cmd, wt, env, out_dir / "logs" / f"n5_{pr_id}_{mode_name}_apply_r{r}.log",
                max_load=max_load, no_idle_wait=no_idle_wait, sustain_idle_s=sustain_idle_s,
                label=f"N5/{pr_id}/{mode_name}/apply/r{r}", reset_before_retry=_reset_apply,
            )
            apply_runs.append(ra)

            # Snapshot DD after apply before revert
            shutil.rmtree(dd_snap, ignore_errors=True)
            subprocess.run(["cp", "-cR", str(dd), str(dd_snap)], check=True)

            def _reset_revert() -> None:
                shutil.rmtree(dd, ignore_errors=True)
                subprocess.run(["cp", "-cR", str(dd_snap), str(dd)], check=True)
                checkout_clean(wt, base_sha, preset, home_dir)

            checkout_clean(wt, base_sha, preset, home_dir)
            rr = run_clean_xcodebuild(
                cmd, wt, env, out_dir / "logs" / f"n5_{pr_id}_{mode_name}_revert_r{r}.log",
                max_load=max_load, no_idle_wait=no_idle_wait, sustain_idle_s=sustain_idle_s,
                label=f"N5/{pr_id}/{mode_name}/revert/r{r}", reset_before_retry=_reset_revert,
            )
            revert_runs.append(rr)
            shutil.rmtree(dd_snap, ignore_errors=True)
            print(
                f"    [N5 {pr_id} {mode_name} r{r}/{rounds}] apply={ra['wall_s']}s(rc={ra['rc']},tasks={ra['summary_task_count']}) "
                f"revert={rr['wall_s']}s(rc={rr['rc']},tasks={rr['summary_task_count']})",
                file=sys.stderr,
                flush=True,
            )

        ok_apply = [x for x in apply_runs if x["rc"] == 0]
        ok_revert = [x for x in revert_runs if x["rc"] == 0]
        out["modes"][mode_name] = {
            "warm_base_s": w["wall_s"],
            "first_apply_wall_s": apply_runs[0]["wall_s"] if apply_runs and apply_runs[0]["rc"] == 0 else None,
            "repeat_apply_wall_s": summarize_series([x["wall_s"] for x in apply_runs[1:] if x["rc"] == 0]),
            "apply_wall_s": summarize_series([x["wall_s"] for x in ok_apply]),
            "apply_tasks_median": summarize_series([float(x["summary_task_count"]) for x in ok_apply])["median"],
            "apply_task_sum_s": summarize_series([x["summary_task_sum_s"] for x in ok_apply]),
            "revert_wall_s": summarize_series([x["wall_s"] for x in ok_revert]),
            "revert_tasks_median": summarize_series([float(x["summary_task_count"]) for x in ok_revert])["median"],
            "broken_compile_error": (
                {
                    "rc": broken_runs[0]["rc"],
                    "wall_s": broken_runs[0]["wall_s"],
                    "first_error_s": broken_runs[0]["milestones"].get("t_first_error"),
                    "tasks": broken_runs[0]["summary_task_count"],
                }
                if broken_runs else None
            ),
            "apply_runs": apply_runs,
            "revert_runs": revert_runs,
        }
        shutil.rmtree(dd, ignore_errors=True)
        shutil.rmtree(cas, ignore_errors=True)

    # Optional XCLoom Direct Engine comparison on the exact same real PRs
    if xcloom_bin:
        xc_cache = pdir / "xc_cache"
        xc_dd = pdir / "xc_dd"
        xc_sp = clone_sp(pdir / "xc_sp")
        fb_cfg = write_xcloom_fallback_config(preset, pdir / "fallback.xcloom.json")
        checkout_clean(wt, base_sha, preset, home_dir)
        try:
            w_xc = run_xcloom_direct(xcloom_bin, preset, wt, xc_sp, xc_cache, xc_dd, home_dir, fb_cfg)
        except Exception as exc:
            w_xc = {"rc": 1, "error": str(exc)}

        if w_xc["rc"] == 0:
            xc_apply: list[dict[str, Any]] = []
            xc_revert: list[dict[str, Any]] = []
            xc_broken: dict[str, Any] | None = None
            for r in range(1, rounds + 1):
                if pr.get("broken_paths") and r == 1:
                    checkout_clean(wt, base_sha, preset, home_dir)
                    run_git(["checkout", "--quiet", merge_sha, "--", *pr["broken_paths"]], home_dir, cwd=wt)
                    if not no_idle_wait:
                        wait_for_idle(max_load, True, label=f"N5-xcloom/{pr_id}/broken", sustain_idle_s=sustain_idle_s)
                    rb = run_xcloom_direct(
                        xcloom_bin, preset, wt, xc_sp, xc_cache, xc_dd, home_dir, fb_cfg,
                        monitor_foreign=not no_idle_wait,
                    )
                    if rb["rc"] == 0:
                        raise RuntimeError(f"N5 {pr_id} xcloom broken_paths unexpectedly succeeded (rc=0)")
                    xc_broken = {"rc": rb["rc"], "wall_s": rb["wall_s"]}
                    checkout_clean(wt, base_sha, preset, home_dir)
                    run_xcloom_direct(xcloom_bin, preset, wt, xc_sp, xc_cache, xc_dd, home_dir, fb_cfg)

                checkout_clean(wt, merge_sha, preset, home_dir)
                if not no_idle_wait:
                    wait_for_idle(max_load, True, label=f"N5-xcloom/{pr_id}/apply/r{r}", sustain_idle_s=sustain_idle_s)
                xa = run_xcloom_direct(
                    xcloom_bin, preset, wt, xc_sp, xc_cache, xc_dd, home_dir, fb_cfg,
                    monitor_foreign=not no_idle_wait,
                )
                xc_apply.append(strip_local_app_path(xa))

                checkout_clean(wt, base_sha, preset, home_dir)
                if not no_idle_wait:
                    wait_for_idle(max_load, True, label=f"N5-xcloom/{pr_id}/revert/r{r}", sustain_idle_s=sustain_idle_s)
                xr = run_xcloom_direct(
                    xcloom_bin, preset, wt, xc_sp, xc_cache, xc_dd, home_dir, fb_cfg,
                    monitor_foreign=not no_idle_wait,
                )
                xc_revert.append(strip_local_app_path(xr))
                print(
                    f"    [N5 {pr_id} xcloom r{r}/{rounds}] apply={xa['wall_s']}s(rc={xa['rc']}) revert={xr['wall_s']}s(rc={xr['rc']})",
                    file=sys.stderr,
                    flush=True,
                )
            out["modes"]["xcloom_direct"] = {
                "warm_base_s": w_xc["wall_s"],
                "first_apply_wall_s": xc_apply[0]["wall_s"] if xc_apply and xc_apply[0]["rc"] == 0 else None,
                "repeat_apply_wall_s": summarize_series([x["wall_s"] for x in xc_apply[1:] if x["rc"] == 0]),
                "apply_wall_s": summarize_series([x["wall_s"] for x in xc_apply if x["rc"] == 0]),
                "revert_wall_s": summarize_series([x["wall_s"] for x in xc_revert if x["rc"] == 0]),
                "broken_compile_error": xc_broken,
                "apply_runs": xc_apply,
                "revert_runs": xc_revert,
            }
        else:
            out["modes"]["xcloom_direct"] = {"error": w_xc.get("error") or f"warm direct failed rc={w_xc['rc']}"}

    shutil.rmtree(pdir, ignore_errors=True)
    return sanitize_obj_paths(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prs", default="all", help="Comma-separated PR ids from real_prs.json or 'all'")
    ap.add_argument("--rounds", type=int, default=3)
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
    presets = load_presets(here)
    all_prs = json.loads((here / "real_prs.json").read_text(encoding="utf-8"))
    if args.prs != "all":
        want = {x.strip() for x in args.prs.split(",") if x.strip()}
        all_prs = [p for p in all_prs if p["id"] in want]

    work_root = Path(args.work_root).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    home_dir = work_root / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    proj_root = Path(args.project_root).resolve() if args.project_root else None
    sp_root = Path(args.sp_cache_root).resolve() if args.sp_cache_root else None

    report: dict[str, Any] = {
        "experiment": "N5_real_oss_pr_replay",
        "provenance": compute_provenance(here, None, args.xcloom_bin),
        "host": collect_host_env(args.xcloom_bin),
        "rounds": args.rounds,
        "prs": {},
    }

    for pr in all_prs:
        preset = presets[pr["preset"]]
        try:
            res = run_pr_scenario(
                pr, preset, args.rounds, work_root, out_dir, home_dir, proj_root, sp_root,
                args.max_load, args.idle_sustain_s, args.no_idle_wait, args.xcloom_bin,
            )
            report["prs"][pr["id"]] = res
        except Exception as e:
            print(f"  [N5 {pr['id']}] ERROR: {e}", file=sys.stderr, flush=True)
            report["prs"][pr["id"]] = sanitize_obj_paths({"pr": pr, "error": str(e)})
        (out_dir / "n5_real_prs_results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"\n[N5] Wrote {out_dir / 'n5_real_prs_results.json'}", file=sys.stderr)


if __name__ == "__main__":
    main()
