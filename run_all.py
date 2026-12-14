#!/usr/bin/env python3
"""Run the full xcodebuild anatomy benchmark suite (N1-N6) and generate SUMMARY.md.

By default this script uses ONLY Apple's standard Xcode/macOS tools.
Pass --xcloom-bin <path> to add optional Direct Engine lower-bound columns.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work-root", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--project-root", default=None)
    ap.add_argument("--sp-cache-root", default=None)
    ap.add_argument("--xcloom-bin", default=None)
    ap.add_argument("--max-load", type=float, default=5.0)
    ap.add_argument("--no-idle-wait", action="store_true")
    ap.add_argument("--n1-rounds", type=int, default=10)
    ap.add_argument("--n2-rounds", type=int, default=5)
    ap.add_argument("--n3-repeats", type=int, default=3)
    ap.add_argument("--n4-rounds", type=int, default=10)
    ap.add_argument("--n5-rounds", type=int, default=3)
    ap.add_argument("--n6-presets", default="swiftfin,icecubes")
    ap.add_argument("--n6-agents", default="1,4,8,12,16,24")
    ap.add_argument("--n6-warmup-s", type=float, default=120.0)
    ap.add_argument("--n6-window-s", type=float, default=600.0)
    ap.add_argument("--n6-think-s", type=float, default=30.0)
    ap.add_argument("--n6-seed", type=int, default=42)
    ap.add_argument("--with-sim", action="store_true")
    ap.add_argument("--only", default="n1,n2,n3,n4,n5", help="Comma-separated subset of n1,n2,n3,n4,n5,n6")
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    selected = {x.strip().lower() for x in args.only.split(",") if x.strip()}

    common = ["--work-root", args.work_root, "--out-dir", args.out_dir, "--max-load", str(args.max_load)]
    if args.no_idle_wait:
        common.append("--no-idle-wait")
    if args.project_root:
        common.extend(["--project-root", args.project_root])
    if args.sp_cache_root:
        common.extend(["--sp-cache-root", args.sp_cache_root])
    if args.xcloom_bin:
        common.extend(["--xcloom-bin", args.xcloom_bin])

    jobs = [
        ("n1", [sys.executable, "-I", str(here / "bench_n1_noop.py"), "--rounds", str(args.n1_rounds), *common]),
        ("n2", [sys.executable, "-I", str(here / "bench_n2_worktree_ladder.py"), "--rounds", str(args.n2_rounds), *common]),
        ("n3", [sys.executable, "-I", str(here / "bench_n3_concurrency.py"), "--repeats", str(args.n3_repeats), *common]),
        (
            "n4",
            [
                sys.executable, "-I", str(here / "bench_n4_edit_to_pixel.py"),
                "--rounds", str(args.n4_rounds),
                *(["--with-sim"] if args.with_sim else []),
                *common,
            ],
        ),
        ("n5", [sys.executable, "-I", str(here / "bench_n5_real_prs.py"), "--rounds", str(args.n5_rounds), *common]),
        (
            "n6",
            [
                sys.executable, "-I", str(here / "bench_n6_agent_workload.py"),
                "--presets", args.n6_presets,
                "--agents", args.n6_agents,
                "--warmup-s", str(args.n6_warmup_s),
                "--window-s", str(args.n6_window_s),
                "--think-s", str(args.n6_think_s),
                "--seed", str(args.n6_seed),
                *common,
            ],
        ),
    ]

    for key, cmd in jobs:
        if key not in selected:
            continue
        print(f"\n================ Running {key.upper()} ================", file=sys.stderr, flush=True)
        subprocess.run(cmd, check=True)

    subprocess.run([sys.executable, "-I", str(here / "summarize.py"), "--results-dir", args.out_dir], check=True)


if __name__ == "__main__":
    main()
