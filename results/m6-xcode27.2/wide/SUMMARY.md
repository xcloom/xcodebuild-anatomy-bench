# xcodebuild Anatomy Benchmark Summary

## N1: No-Op xcodebuild Anatomy

Host: Apple M6 (12 cores, 32.0 GiB), macOS 27.2.1, Xcode 27.2 / Build version 27B52

Coverage: attempted=20, succeeded=14 (converged 0-task=6, dirty=8), failed=1

| App | Status | Category | Targets (xc+pkg) | Scheme tgts | SPM pkgs | Files (Sw/ObjC) | No-op wall (med, range) | Pure non-task | Tasks | Task sum | CLI | Proj+Pkg | BuildDesc | Task wall | ClangStat | Handoff PATH / Env | Discarded / Wait | Optional Direct |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |
| food-truck | converged_noop | sample | 4 (3+1) | 4 | 0 | 81 (81/0) | 0.63s (0.63–0.65s) | 0.60s | 0 | 0.00s | 0.29s | 0.26s | 0.05s | 0.03s | 0.01s | 1.92s / 1.84s | 0 / 327s | 0.03s (0.03–0.03s) |
| apple-backyard-birds | converged_noop | sample | 6 (3+3) | 12 | 0 | 111 (111/0) | 0.99s (0.81–1.01s) | 0.74s | 0 | 0.00s | 0.29s | 0.33s | 0.12s | 0.25s | 0.17s | 4.17s / 4.07s | 0 / 66s | 0.15s (0.15–0.16s) |
| whisperkit | converged_noop | small | 17 (6+11) | 5 | 2 | 175 (175/0) | 1.60s (1.43–1.64s) | 1.38s | 0 | 0.00s | 0.29s | 0.99s | 0.10s | 0.22s | 0.04s | 2.89s / 2.85s | 0 / 62s | 0.09s (0.08–0.09s) |
| thunderbird-ios | failed | small | - | - | - | - | ERROR: warm build failed rc=65 | - | - | - | - | - | - | - | - | - | - | - |
| icecubes | converged_noop | small | 24 (5+19) | 44 | 18 | 418 (418/0) | 2.31s (2.30–2.36s) | 2.19s | 0 | 0.00s | 0.29s | 1.30s | 0.60s | 0.09s | 0.01s | 8.34s / 2.29s | 0 / 64s | 0.03s (0.03–0.03s) |
| amperfy | converged_noop | medium | 4 (3+1) | 25 | 11 | 450 (450/0) | 1.23s (1.22–1.28s) | 1.15s | 0 | 0.00s | 0.29s | 0.60s | 0.26s | 0.06s | 0.01s | 1.23s / 4.61s | 0 / 66s | 0.03s (0.03–0.03s) |
| owncloud-ios | dirty_noop | medium | 12 (11+1) | 20 | 5 | 1011 (424/583) | 1.87s (1.86–2.05s) | 1.17s | 14 | 2.01s | 0.29s | 0.63s | 0.26s | 0.68s | 0.01s | 1.86s / 3.72s | 0 / 65s | err |
| yattee | dirty_noop | medium | 4 (4+0) | 6 | 3 | 586 (584/1) | 1.18s (1.17–1.22s) | 1.04s | 1 | 0.01s | 0.29s | 0.41s | 0.34s | 0.12s | 0.01s | 4.18s / 3.55s | 0 / 62s | 0.24s (0.05–0.34s) |
| mastodon-ios | dirty_noop | medium | 17 (8+9) | 66 | 20 | 613 (613/0) | 3.23s (3.21–3.30s) | 3.01s | 1 | 0.01s | 0.29s | 2.00s | 0.73s | 0.18s | 0.01s | 3.27s / 8.76s | 0 / 65s | 0.07s (0.06–0.07s) |
| bookplayer | dirty_noop | medium | 9 (9+0) | 27 | 13 | 671 (671/0) | 2.00s (1.91–2.11s) | 1.76s | 1 | 0.01s | 0.29s | 1.07s | 0.40s | 0.21s | 0.07s | 3.31s / 7.55s | 0 / 62s | 0.46s (0.46–0.48s) |
| damus | converged_noop | medium | 8 (6+2) | 29 | 19 | 765 (700/0) | 2.37s (2.34–2.43s) | 2.21s | 0 | 0.00s | 0.29s | 1.34s | 0.58s | 0.14s | 0.01s | 6.28s / 2.37s | 0 / 60s | 0.62s (0.11–0.66s) |
| keepassium | dirty_noop | medium | 10 (10+0) | 10 | 6 | 778 (767/1) | 1.47s (1.43–1.47s) | 1.11s | 9 | 0.07s | 0.29s | 0.66s | 0.17s | 0.34s | 0.01s | 3.59s / 3.06s | 0 / 62s | err |
| netnewswire | dirty_noop | large | 42 (8+34) | 41 | 4 | 761 (751/10) | 5.46s (5.42–5.60s) | 1.50s | 41 | 4.13s | 0.29s | 0.87s | 0.35s | 3.90s | 0.01s | 9.88s / 9.40s | 0 / 64s | 1.04s (1.04–1.05s) |
| swiftfin | dirty_noop | large | 7 (4+3) | 101 | 44 | 908 (908/0) | 5.76s (5.73–5.86s) | 5.07s | 4 | 0.41s | 0.29s | 3.34s | 1.44s | 0.62s | 0.01s | 5.75s / 5.76s | 0 / 64s | 0.05s (0.05–0.62s) |
| element-x-ios | dirty_noop | large | 18 (12+6) | 93 | 40 | 1510 (1510/0) | 5.69s (5.64–5.84s) | 4.56s | 24 | 0.21s | 0.29s | 2.56s | 1.71s | 1.05s | 0.02s | 5.56s / 5.83s | 0 / 87s | err |

Univariate Spearman rank correlation vs pure non-task phases (n=14): SPM packages rho=0.902, total targets rho=0.535, scheme targets rho=0.895


