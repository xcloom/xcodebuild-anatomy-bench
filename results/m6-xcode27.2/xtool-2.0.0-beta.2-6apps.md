# xtool 2.0.0-beta.2 Six-Repo Cross-Worktree Observation

Recorded 2026-12-12 using the official `xtool-org/xtool` `2.0.0-beta.2` release archive (`SHA-256: 93e780e4b4f96ba6d48b365bdfe9ae501f111f5dbb751a0d34b9e1317f5428db`, strict `codesign` verified) under Xcode 27.2 (`27B52`), targeting `arm64-apple-ios-simulator`.

Each pinned commit from `presets.json` was run in an isolated clone (`Worktree A`) and a second `git worktree` at the exact same commit (`Worktree B`), sharing `HOME` and `TMPDIR` per repo:

```bash
xtool dev build --scheme <scheme> --triple arm64-apple-ios-simulator
```

| Project | Commit | First build (Worktree A) | No-op rebuild (Worktree A) | Fresh Worktree B (same commit) |
| --- | --- | --- | --- | --- |
| food-truck | `3954a769e9` | pass 28.68s | pass 3.02s | pass 25.46s |
| icecubes | `98098b9c4b` | pass 105.62s | pass 6.89s | pass 118.28s |
| netnewswire | `cf07204cce` | pass 70.13s | pass 8.26s | pass 66.57s |
| swiftfin | `5d48ca973c` | fail 124.89s | n/a | fail 119.17s |
| signal-ios | `a690a26d2c` | fail 77.40s | n/a | fail 57.82s |
| wikipedia-ios | `11a763dea0` | timeout 240.05s | n/a | pass 142.67s |

## Scope and Caveats

- Outcome counts: `3/6` first build in Worktree A, `3/3` in-place rebuild in Worktree A, `4/6` in Worktree B (240s per-command timeout).
- Success requires exit code 0, exactly one `.app` bundle in output, `Info.plist` with `APPL`, a non-empty Mach-O executable, and `vtool` reporting `IOSSIMULATOR`. Signing, simulator installation, runtime launch, and `.app` structural parity were not tested in this pass.
- **Host load caveat:** This observation ran on a busy shared development host (1-minute load average `16.8` to `165.5` before launches, single observation per cell, global dependency cache and network not frozen). Timed runs also included live SwiftPM dependency resolution/checkouts and `.bsp/xtool.json` setup (unlike the pre-resolved `-disableAutomaticPackageResolution` M6 runs), and `xtool 2.0.0-beta.2` is a prerelease beta run with a bare untuned command. Treat this record as exploratory compatibility and cross-worktree behavior notes rather than a head-to-head speed comparison.
