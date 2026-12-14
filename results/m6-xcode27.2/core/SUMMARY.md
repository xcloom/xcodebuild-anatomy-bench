# xcodebuild Anatomy Benchmark Summary

## N1: No-Op xcodebuild Anatomy

Host: Apple M6 (12 cores, 32.0 GiB), macOS 27.2.1, Xcode 27.2 / Build version 27B52

Coverage: attempted=6, succeeded=6 (converged 0-task=3, dirty=3), failed=0

| App | Status | Category | Targets (xc+pkg) | Scheme tgts | SPM pkgs | Files (Sw/ObjC) | No-op wall (med, range) | Pure non-task | Tasks | Task sum | CLI | Proj+Pkg | BuildDesc | Task wall | ClangStat | Handoff PATH / Env | Discarded / Wait | Optional Direct |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |
| food-truck | converged_noop | - | 4 (3+1) | 4 | 0 | 81 (81/0) | 0.61s (0.61–0.62s) | 0.58s | 0 | 0.00s | 0.29s | 0.24s | 0.05s | 0.03s | 0.01s | 1.33s / 1.32s | 0 / 214s | 0.03s (0.03–0.03s) |
| icecubes | converged_noop | - | 24 (5+19) | 44 | 18 | 418 (418/0) | 2.30s (2.27–2.45s) | 2.15s | 0 | 0.00s | 0.29s | 1.27s | 0.60s | 0.10s | 0.01s | 4.67s / 2.35s | 0 / 142s | 0.04s (0.03–0.04s) |
| netnewswire | dirty_noop | - | 42 (8+34) | 41 | 4 | 761 (751/10) | 5.39s (5.35–5.62s) | 1.46s | 41 | 4.13s | 0.29s | 0.83s | 0.34s | 3.90s | 0.01s | 7.73s / 5.20s | 1 / 174s | 1.06s (1.05–1.29s) |
| swiftfin | dirty_noop | - | 7 (4+3) | 101 | 44 | 908 (908/0) | 5.70s (5.68–5.71s) | 5.01s | 4 | 0.41s | 0.29s | 3.31s | 1.41s | 0.62s | 0.01s | 5.81s / 5.79s | 1 / 178s | 0.05s (0.05–0.60s) |
| signal-ios | converged_noop | - | 12 (8+4) | 44 | 16 | 2750 (2716/34) | 3.26s (3.12–3.27s) | 2.92s | 0 | 0.00s | 0.29s | 2.09s | 0.53s | 0.32s | 0.14s | 5.78s / 3.50s | 0 / 160s | err |
| wikipedia-ios | dirty_noop | - | 23 (12+11) | 23 | 6 | 1782 (1616/165) | 8.42s (8.23–8.43s) | 1.89s | 131 | 7.06s | 0.29s | 1.21s | 0.38s | 6.50s | 0.17s | 9.65s / 8.26s | 0 / 129s | 0.32s (0.08–0.55s) |

Univariate Spearman rank correlation vs pure non-task phases (n=6): SPM packages rho=0.943, total targets rho=-0.086, scheme targets rho=0.928


## N2: Cross-Worktree Strategy Ladder

### food-truck

| Strategy | Wall (med, range) | Cache hits / total | Tasks | SwiftCompile queries | DD MiB |
| --- | --- | --- | ---: | ---: | ---: |
| S1_separate_dd | 19.71s (19.46–19.93s) | 0/0 | 142 | 34 | 389.3 |
| S2_shared_dd_alt | 18.43s (17.99–18.55s) | 0/0 | 87 | 34 | - |
| S4_apfs_clone_dd | 18.81s (18.33–18.91s) | 0/0 | 142 | 34 | 571.6 |
| S5_apple_cache | 18.21s (17.68–18.21s) | 226/263 | 142 | 34 | 353.0 |
| S6_apple_sdk_prefix | 18.20s (17.88–18.28s) | 226/263 | 142 | 34 | 350.3 |
| S7_apple_proj_prefix | 17.45s (17.40–17.59s) | 263/263 | 142 | 34 | 348.9 |
| S8_full_prefix_shared | 17.29s (17.14–17.39s) | 37/37 | 142 | 34 | 170.6 |
| S8_edit_in_wt1 | 1.91s (1.89–1.93s) | 0/4 | 19 | 3 | - |
| S8_edit_after_replay | 2.36s (2.34–2.40s) | 0/13 | 28 | 12 | - |
| S1_edit_in_wt1 | 1.81s (1.80–1.81s) | 0/0 | 19 | 3 | - |
| S9_xcloom_direct | 0.13s (0.13–0.13s) | - | - | - | 155.9 |
| S9b_xcloom_apple_actool | 0.13s (0.12–0.13s) | - | - | - | 130.6 |

`S3_shared_dd_concurrent`: failed 3/3 rounds; sample errors: `['error: unable to attach DB: error: accessing build database "/<redacted-user>/bench-xcodebuild/work.noindex/core/n2/food-truck/r1/dd_s1_wt1/Build/Intermediates.noindex/XCBuildData/build.db": database is locked Possibly th', '** BUILD FAILED **']`

### icecubes

| Strategy | Wall (med, range) | Cache hits / total | Tasks | SwiftCompile queries | DD MiB |
| --- | --- | --- | ---: | ---: | ---: |
| S1_separate_dd | 37.84s (37.72–38.19s) | 0/0 | 1388 | 350 | 1991.7 |
| S2_shared_dd_alt | 34.53s (34.16–34.65s) | 0/0 | 813 | 350 | - |
| S4_apfs_clone_dd | 36.43s (36.25–36.64s) | 0/0 | 1388 | 350 | 2529.4 |
| S5_apple_cache | 34.20s (34.14–34.36s) | 455/892 | 1388 | 350 | 1919.8 |
| S6_apple_sdk_prefix | 34.64s (34.56–34.66s) | 455/892 | 1388 | 350 | 1896.5 |
| S7_apple_proj_prefix | 34.99s (34.96–35.15s) | 833/1265 | 1388 | 350 | 1895.2 |
| S8_full_prefix_shared | 19.58s (17.89–19.86s) | 447/447 | 1388 | 350 | 1360.6 |
| S8_edit_in_wt1 | 4.24s (4.23–4.25s) | 0/4 | 37 | 3 | - |
| S8_edit_after_replay | 5.51s (5.49–5.74s) | 0/13 | 46 | 12 | - |
| S1_edit_in_wt1 | 4.15s (4.13–4.16s) | 0/0 | 37 | 3 | - |
| S9_xcloom_direct | 8.40s (8.38–8.43s) | - | - | - | 692.9 |
| S9b_xcloom_apple_actool | 8.42s (8.42–8.43s) | - | - | - | 693.1 |

`S3_shared_dd_concurrent`: failed 3/3 rounds; sample errors: `['error: unable to attach DB: error: accessing build database "/<redacted-user>/bench-xcodebuild/work.noindex/core/n2/icecubes/r1/dd_s1_wt1/Build/Intermediates.noindex/XCBuildData/build.db": database is locked Possibly ther', '** BUILD FAILED **']`

### netnewswire

| Strategy | Wall (med, range) | Cache hits / total | Tasks | SwiftCompile queries | DD MiB |
| --- | --- | --- | ---: | ---: | ---: |
| S1_separate_dd | 17.75s (17.49–17.98s) | 0/0 | 882 | 183 | 805.0 |
| S2_shared_dd_alt | 15.67s (15.35–15.83s) | 0/0 | 535 | 183 | - |
| S4_apfs_clone_dd | 16.34s (16.08–16.41s) | 0/0 | 882 | 183 | 1173.6 |
| S5_apple_cache | 13.50s (13.47–13.53s) | 336/559 | 882 | 183 | 766.4 |
| S6_apple_sdk_prefix | 13.65s (13.63–13.77s) | 336/559 | 882 | 183 | 754.9 |
| S7_apple_proj_prefix | 13.73s (13.40–13.98s) | 401/610 | 882 | 183 | 749.0 |
| S8_full_prefix_shared | 11.82s (11.78–11.91s) | 230/298 | 882 | 183 | 438.9 |
| S8_edit_in_wt1 | 8.96s (8.93–9.16s) | 1/67 | 132 | 60 | - |
| S8_edit_after_replay | 8.99s (8.95–9.14s) | 1/67 | 132 | 60 | - |
| S1_edit_in_wt1 | 5.67s (5.63–5.68s) | 0/0 | 68 | 12 | - |
| S9_xcloom_direct | 2.97s (2.96–2.98s) | - | - | - | 152.7 |
| S9b_xcloom_apple_actool | 2.98s (2.95–2.98s) | - | - | - | 152.8 |

`S3_shared_dd_concurrent`: failed 3/3 rounds; sample errors: `['error: unable to attach DB: error: accessing build database "/<redacted-user>/bench-xcodebuild/work.noindex/core/n2/netnewswire/r1/dd_s1_wt1/Build/Intermediates.noindex/XCBuildData/build.db": database is locked Possibly t', '** BUILD FAILED **']`

## N3: Synchronous Burst Concurrency Scaling

### food-truck

| N | xcodebuild p50 | xcodebuild p95 | xcodebuild burst builds/hr | xcodebuild fails | Optional Direct p50 | Direct burst builds/hr |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1.63s | 1.63s | 2203 | 0 | 0.61s | 5788 |
| 2 | 1.62s | 1.64s | 4382 | 0 | 0.69s | 10155 |
| 4 | 2.03s | 2.13s | 6748 | 0 | 0.84s | 16725 |
| 6 | 2.53s | 2.55s | 8471 | 0 | 1.00s | 21114 |
| 8 | 3.11s | 3.18s | 9042 | 0 | 1.18s | 23684 |
| 12 | 4.42s | 4.45s | 9667 | 0 | 1.59s | 26245 |

### swiftfin

| N | xcodebuild p50 | xcodebuild p95 | xcodebuild burst builds/hr | xcodebuild fails | Optional Direct p50 | Direct burst builds/hr |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 14.99s | 14.99s | 240 | 0 | 1.56s | 2214 |
| 2 | 15.61s | 15.63s | 460 | 0 | 1.88s | 3698 |
| 4 | 18.50s | 18.56s | 776 | 0 | 2.75s | 5021 |
| 6 | 21.33s | 21.68s | 996 | 0 | 3.39s | 6152 |
| 8 | 24.92s | 25.55s | 1127 | 0 | 4.58s | 5731 |
| 12 | 32.53s | 32.67s | 1322 | 0 | 7.49s | 5586 |

### wikipedia-ios

| N | xcodebuild p50 | xcodebuild p95 | xcodebuild burst builds/hr | xcodebuild fails | Optional Direct p50 | Direct burst builds/hr |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 12.78s | 12.78s | 282 | 0 | 1.98s | 1738 |
| 2 | 13.67s | 13.67s | 527 | 0 | 2.22s | 65 |
| 4 | 16.60s | 16.62s | 866 | 0 | 2.84s | 52 |
| 6 | 19.16s | 19.26s | 1121 | 0 | 3.38s | 43 |
| 8 | 22.56s | 23.24s | 1238 | 0 | 4.32s | 35 |
| 12 | 31.13s | 31.80s | 1358 | 0 | 6.34s | 22 |

## N5: Real Merged Open-Source PR Replay

| PR | Category | Diff | xcodebuild apply (1st/med) / revert | xcodebuild+cache apply (1st/med) / revert | Mid-PR compile error | Optional Direct apply (1st/med) / revert |
| --- | --- | --- | --- | --- | --- | --- |
| icecubes_pr2508_ui_view | error | Command '['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-c', 'core.sshCommand=false', 'fetch', '--quiet', '--depth', '2', 'https://github.com/Dimillian/IceCubesApp', '26a86b6e2b4b1bc06b032e7023c6c0a2146c3cc8']' returned non-zero exit status 128. | - | - | - | - |
| icecubes_pr2503_xcstrings | error | PR icecubes_pr2503_xcstrings base_sha mismatch: pinned base_sha=9efcb16e720f337a401cf61c8e300dd043368282 != merge^1=5b52eb97f5b3994dc85fedbf8bdb187a8cefb6a6 | - | - | - | - |
| icecubes#2514 | cross_spm_package_and_test | 3 files | 10.06s / 9.40s | rev 9.46s | 10.77s / 6.70s | rev 6.67s | - | 25.25s / 0.48s | rev 0.43s |
| icecubes_pr2494_4mod_public_model | error | PR icecubes_pr2494_4mod_public_model base_sha mismatch: pinned base_sha=b2db3033fbf67a97b54d25d6dac2df8a029b26b1 != merge^1=b558bd09f6905c9a26f74a462a70f738a6388436 | - | - | - | - |
| swiftfin#2506 | app_ui_1line_real_pr | 1 files | 15.20s / 15.19s | rev 15.16s | 15.47s / 9.15s | rev 9.35s | - | 73.78s / 0.80s | rev 0.73s |
| netnewswire_pr5588_parser_and_test | error | PR netnewswire_pr5588_parser_and_test base_sha mismatch: pinned base_sha=b5f17b40a5c3dfa9bdbd3e107caa9ea33964427f != merge^1=63986f5c024a44a61b298213a9a9a28a0eba7a1f | - | - | - | - |
| netnewswire_pr5556_storyboard_delete | error | PR netnewswire_pr5556_storyboard_delete base_sha mismatch: pinned base_sha=ec4fc13da53df54a2983f1e8d1e4985be7f36109 != merge^1=80075d1dc37fb3dffdbd53959a109ce6466adee9 | - | - | - | - |

