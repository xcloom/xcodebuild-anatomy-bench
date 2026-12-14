# xcodebuild-anatomy-bench

Reproducible, Apple-only benchmark suite for measuring where wall-clock time goes inside headless CLI `xcodebuild` invocations on real open-source iOS projects.

All default scripts use standard macOS and Xcode tools only (`xcodebuild`, `xcrun`, `git`, `python3`, `swift`, `dwarfdump`, `otool`, `assetutil`, `codesign`, `iostat`, `vm_stat`, `sysctl`, `pmset`, `ps`). No third-party build engine is required. Optional comparison columns stay disabled unless `--xcloom-bin` is supplied explicitly.

## Experiments

| Suite | Script | What it measures |
| --- | --- | --- |
| N1 | `bench_n1_noop.py` | 10-round no-op `xcodebuild` phase breakdown (after 3 stabilization no-ops; separates converged 0-task no-ops from dirty script-running builds), plus single-factor N1-H environment handoff (`PATH` order only vs extra `AGENT_SESSION_ID` env var, reporting `h1` separately from steady `h2..hN`). |
| N2 | `bench_n2_worktree_ladder.py` | Cross-worktree strategy ladder (`S1` separate DerivedData, `S2` true shared DerivedData alternating, `S3` concurrent shared DD failure, `S4` APFS clone, `S5–S8` compilation cache + prefix maps + shared SDK/module caches with remarks off during timed rounds), `.o` DWARF `DW_AT_comp_dir` inspection, and `.priors` edit comparison (`S8_edit_in_wt1` vs `S8_edit_after_replay`). |
| N3 | `bench_n3_concurrency.py` | Synchronous burst concurrency scaling at `N = 1, 2, 4, 8, 12, 16, 20` worktrees (`p50`, `p95`, burst makespan builds/hour, failure count), with file-redirected logs and one shared `<= 1 Hz` host monitor. |
| N4 | `bench_n4_edit_to_pixel.py` | Typed incremental Swift edit-to-launch latency broken down into `SwiftCompile`, `Ld`, and pre-task wall time, comparing `ENABLE_DEBUG_DYLIB=NO` vs `YES` in ABBA order, plus optional simulator `simctl install` and process launch timing (`--with-sim`; note `simctl launch` returns on process spawn rather than first rendered frame). |
| N5 | `bench_n5_real_prs.py` | Replay of 7 merged public GitHub pull requests (preserving unchanged `prep_cmd` file mtimes, verifying pinned `base_sha == merge^1`, separating round-1 cold apply from repeat cached apply, and measuring time-to-first-error on mid-PR compile failures). |
| N6 | `bench_n6_agent_workload.py` | Closed-loop multi-agent workload at `A = 1, 4, 8, 12, 16, 24` parallel agents comparing `E0` default `xcodebuild`, `E1` S8-tuned `xcodebuild`, `E1b` `-jobs`-throttled `xcodebuild`, and optional `E2`/`E2b` Direct Engine. Uses warmup + steady-state window + non-draining tail completion, Little's Law self-check, distinct-commit `fresh_worktree` turnover, typed edits, relative per-action SLOs, and 1 Hz Apple Silicon telemetry (`host_processor_info` P/E split, `phys_footprint`, `vm_stat` paging rates, `memorystatus` pressure, thermal state, disk I/O). |
| N6-Sim | `bench_n6_sim_ram_wall.py` | Separate 2x2 Simulator + Build RAM-wall benchmark (`build_only`, `sim_only`, `build_plus_sim_slim`, `build_plus_sim_stock`, plus an anonymous-memory `ram_ballast_control`) separating RAM pressure from CoreSimulator daemon CPU/IO overhead. |

## Pinned Corpora

Every benchmark pins exact 40-character commits in `presets.json`, `presets_wide_n1.json`, and `real_prs.json`:

- Core 6-repo suite (`presets.json`): `apple/sample-food-truck`, `Dimillian/IceCubesApp`, `Ranchero-Software/NetNewsWire`, `jellyfin/Swiftfin`, `signalapp/Signal-iOS`, `wikimedia/wikipedia-ios`
- Wide 20-repo N1 scaling corpus (`presets_wide_n1.json`): the 6 core repos plus 14 additional public SPM-era open-source iOS apps spanning `sample`, `small`, `medium`, `large`, and `monorepo` tiers (`apple/sample-backyard-birds`, `argmaxinc/WhisperKit`, `thunderbird/thunderbird-ios`, `BLeeEZ/amperfy`, `owncloud/ios-app`, `yattee/yattee`, `mastodon/mastodon-ios`, `TortugaPower/BookPlayer`, `damus-io/damus`, `keepassium/KeePassium`, `element-hq/element-x-ios`, `kickstarter/ios-oss`, `home-assistant/iOS`, `wordpress-mobile/WordPress-iOS`).

## Quick Start

Requires macOS with Xcode command-line tools and Python 3.10+.

```bash
# Run parser, parity, telemetry, and queueing unit tests
python3 -I -m unittest discover -s tests -v

# Run N1 no-op anatomy on sample-food-truck
python3 -I bench_n1_noop.py \
  --work-root /tmp/xb-bench-work \
  --out-dir /tmp/xb-bench-out \
  --presets food-truck \
  --rounds 5

# Run Wide-N1 scaling sweep across all 20 pinned repos
python3 -I bench_n1_noop.py \
  --presets-file presets_wide_n1.json \
  --work-root /tmp/xb-bench-work \
  --out-dir /tmp/xb-bench-out \
  --rounds 10

# Run N6 closed-loop multi-agent saturation benchmark (E0 vs E1 Apple-only)
python3 -I bench_n6_agent_workload.py \
  --work-root /tmp/xb-bench-work \
  --out-dir /tmp/xb-bench-out \
  --presets swiftfin,icecubes \
  --agents 1,4,8,12,16,24 \
  --warmup-s 120 \
  --window-s 600 \
  --think-s 30 \
  --seed 42
```

## Measurement, Isolation, and Provenance Rules

- Every sequential timed round waits for host 1-minute load average below `--max-load`, instantaneous `host_processor_info` CPU busy below 5% sustained for 10s, zero competing build/indexing processes outside the benchmark process tree, and nominal thermal state (`pmset -g therm`). Wait duration and discarded attempts are persisted in the output JSON.
- N2 retries a contaminated sample only when it can restore the starting state. For edits or a shared cache that changed during the run, discard the round and start it again. Compare S9 with the S8 bundle report captured before either edit.
- N6 uses the same edit tag for each agent and action index at every concurrency level and on every engine. A fixed time window can still yield different action counts. Check the bundle and executable for each successful build. Omit directory size walks and process counts from the agent loop.
- Concurrent suites (N3, N6) redirect build stdout to files and use one shared `<= 1 Hz` monitor symmetrically across engines.
- Every output JSON records SHA-256 provenance of all benchmark scripts, preset files, and optional `--xcloom-bin`; `--resume` fails closed on provenance drift.
- Empty series report `null` statistics rather than `0.0`.
- Optional `--xcloom-bin` runs parse full multi-line JSON, verify `ok == true` and `engine == "direct"` inside `XCLOOM_LOCAL_DERIVED_DATA_DIR`, run `.app` structural parity checks, and expose `XCLOOM_DIRECT_RECEIPT=0` and `XCLOOM_DIRECT_USE_RUST_CAR=0` ablations.
- All exported JSON error snippets redact local user/volume prefixes; raw logs (`results/logs/`) are gitignored.

## Recorded Datasets (`results/m6-xcode27.2/`)

Recorded on an idle Apple M6 (12 cores: 2 Super, 4 Performance, 6 Efficiency; 32.0 GiB RAM), macOS 27.2.1, Xcode 27.2 (`27B52`), Swift 6.4.2:

| Path | Scope | Notes |
| --- | --- | --- |
| `results/m6-xcode27.2/core/SUMMARY.md` | Core 6 apps (`N1`, `N2`, `N3`, `N5`) | Raw JSONs in `core/*.json`. `N3` `wikipedia-ios` optional Direct had `fail_count = N-1` for `N >= 2` (documented honestly in raw JSON). `N5` succeeded on `2/7` before the `real_prs.json` SHA fixes in this repo. |
| `results/m6-xcode27.2/wide/SUMMARY.md` | Wide `N1` (`14/15` attempted succeeded; `thunderbird-ios` warm `rc=65`) | Combined with `signal-ios` and `wikipedia-ios` from `core/`, covers `16` distinct open-source iOS apps on the same M6 / Xcode 27.2 host (`rho = 0.900` SPM packages, `rho = 0.901` scheme targets vs pure non-task overhead). |
| `results/m6-xcode27.2/xtool-2.0.0-beta.2-6apps.md` | `xtool 2.0.0-beta.2` on the 6 core presets (`Worktree A` and `Worktree B`) | Run on a busy shared host (`1m` load `16.8–165.5`); reported for compatibility and cross-worktree cache behavior, not as an isolated speed ratio. |
| `results/m6-xcode27.2/corpus-69-summary.json` | 69-repo open-source iOS build and structural parity sweep (Xcode 27.2 `27B52`) | `33` Direct (`28/31` comparable strict structural equivalence), `2` auto-fallback, `9` non-iOS/skipped, `1` prep_failed, `2` timeout, `22` failed (`13` confirmed `xcodebuild_also_failed`, `1` `xcodebuild_succeeded`). |

## License

MIT (`LICENSE`).
