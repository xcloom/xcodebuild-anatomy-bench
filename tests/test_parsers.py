"""Unit tests for xcodebuild-anatomy-bench parsers, parity checks, telemetry, and queueing guards.

Fixtures mirror real Xcode 27.2 (Build 27B52), macOS 26.6.2 (Build 25G83), and xcloom --json
outputs with all host paths anonymized.
"""
from __future__ import annotations

import csv
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bench_common  # noqa: E402
import bench_n2_worktree_ladder as n2  # noqa: E402
import bench_n6_agent_workload as n6  # noqa: E402
import bench_n6_sim_ram_wall as n6_sim  # noqa: E402

SAMPLE_XCODE_27_2_LOG = """\
Command line invocation:
    /Applications/Xcode-27.2.app/Contents/Developer/usr/bin/xcodebuild -project App.xcodeproj -scheme App -showBuildTimingSummary build

Build settings from command line:
    ARCHS = arm64
    CODE_SIGNING_ALLOWED = NO

ComputePackagePrebuildTargetDependencyGraph
Prepare packages
CreateBuildRequest
SendProjectDescription
CreateBuildOperation
ComputeTargetDependencyGraph
note: Building targets in dependency order
GatherProvisioningInputs
CreateBuildDescription
ClangStatCache /Applications/Xcode-27.2.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/clang-stat-cache /Applications/Xcode-27.2.app/Contents/Developer/Platforms/iPhoneSimulator.platform/Developer/SDKs/iPhoneSimulator27.2.sdk /tmp/dd/SDKStatCaches.noindex/iphonesimulator27.2.sdkstatcache
    cd /tmp/work/app
SwiftCompile normal arm64 Compiling\\ Main.swift /tmp/work/app/Main.swift (in target 'App' from project 'App')
    cd /tmp/work/app
Cache hit

SwiftCompile normal arm64 Compiling\\ Row.swift /tmp/work/app/Row.swift (in target 'App' from project 'App')
    cd /tmp/work/app
Cache miss

Ld /tmp/dd/Build/Products/Debug-iphonesimulator/App.app/App normal (in target 'App' from project 'App')
    cd /tmp/work/app

Build Timing Summary

SwiftCompile (2 tasks) | 0.412 seconds
Ld (1 task) | 0.088 seconds
ClangStatCache (1 task) | 0.031 seconds

** BUILD SUCCEEDED ** [1.842 sec]
"""

# Real multi-line pretty JSON structure emitted by `xcloom build --local --engine direct --json`
# (crates/xcloom-worker/src/local_pipeline/report.rs:316-377 via serde_json::to_string_pretty).
SAMPLE_XCLOOM_PRETTY_STDOUT = """\
note: pre-flight log line before JSON payload
{
  "build_id": "local_direct",
  "status": "succeeded",
  "ok": true,
  "engine": "direct",
  "engine_requested": "direct",
  "engine_fallback_reason": null,
  "mode": "build",
  "scheme": "Food Truck",
  "configuration": "Debug",
  "platform": "ios-simulator",
  "bundle_id": "com.example.food-truck",
  "app_path": "/tmp/dd/direct-build/Products/Debug-iphonesimulator/Food Truck.app",
  "total_seconds": 1.42,
  "cas_hits": 14,
  "cas_misses": 2,
  "cache_hits": 14,
  "cache_misses": 2,
  "cache_hit_rate": 0.875,
  "compiled_swift_targets": 1,
  "cached_swift_targets": 2,
  "compiled_spm_targets": 0,
  "cached_spm_targets": 1,
  "compiled_actool_catalogs": 0,
  "cached_actool_catalogs": 1,
  "delegated_targets": [],
  "fallbacks": [],
  "always_run_scripts": [],
  "receipt_skip_reason": null,
  "phase_timings_ms": {
    "plan_ms": 18,
    "compile_ms": 620,
    "link_ms": 140,
    "bundle_sign_ms": 95
  }
}
"""


class TestParsersAndGuards(unittest.TestCase):
    def test_parse_xcodebuild_log_counts_tasks_cache_hits_and_scheme_metrics(self) -> None:
        parsed = bench_common.parse_xcodebuild_log(SAMPLE_XCODE_27_2_LOG)
        self.assertEqual(parsed["summary_task_count"], 4)
        self.assertAlmostEqual(parsed["summary_task_sum_s"], 0.531, places=3)
        self.assertEqual(parsed["cache_hits"], 1)
        self.assertEqual(parsed["cache_misses"], 1)
        self.assertEqual(parsed["cacheable_total"], 2)
        self.assertEqual(parsed["compiled_swift_files_count"], 2)
        self.assertEqual(parsed["tasks_by_type"]["SwiftCompile"]["count"], 2)
        self.assertAlmostEqual(parsed["tasks_by_type"]["Ld"]["seconds"], 0.088, places=3)

        wm = bench_common.parse_warm_log_scheme_metrics(SAMPLE_XCODE_27_2_LOG)
        self.assertEqual(wm["scheme_target_count"], 1)
        self.assertEqual(wm["warm_swift_compile_tasks"], 2)
        self.assertEqual(wm["warm_ld_tasks"], 1)

    def test_parse_xcloom_pretty_multiline_json_and_fail_closed_validation(self) -> None:
        parsed = bench_common.parse_xcloom_json(SAMPLE_XCLOOM_PRETTY_STDOUT)
        self.assertEqual(parsed["status"], "succeeded")
        self.assertIs(parsed["ok"], True)
        self.assertEqual(parsed["engine"], "direct")
        self.assertEqual(parsed["cache_hits"], 14)
        self.assertEqual(parsed["cache_misses"], 2)
        self.assertEqual(parsed["compiled_swift_targets"], 1)
        self.assertEqual(parsed["phase_timings_ms"]["link_ms"], 140)

        with self.assertRaises(ValueError):
            bench_common.parse_xcloom_json("")
        with self.assertRaises(ValueError):
            bench_common.parse_xcloom_json("not json at all")

        # Verify run_xcloom_direct sets XCLOOM_LOCAL_DERIVED_DATA_DIR & XCLOOM_LOCAL_CACHE_DIR
        # and fails closed if engine != direct or app_path escapes dd_dir.
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            cache_dir = tdp / "xc-cache"
            dd_dir = tdp / "xc-dd"
            app_dir = dd_dir / "direct-build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
            app_dir.mkdir(parents=True)
            (app_dir / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.example.demo", "CFBundleExecutable": "Demo"}))
            (app_dir / "Demo").write_bytes(b"\x00" * (64 * 1024))
            (app_dir / "Demo").chmod(0o755)
            fb = tdp / "fb.json"
            fb.write_text("{}", encoding="utf-8")
            preset = {"scheme": "Demo", "container_kind": "project", "container_path": "Demo.xcodeproj"}

            captured_env: dict[str, str] = {}

            def fake_popen(cmd, env=None, stdout=None, stderr=None, **_kw):
                captured_env.update(env or {})
                payload = {
                    "status": "succeeded",
                    "ok": True,
                    "engine": "direct",
                    "engine_fallback_reason": None,
                    "app_path": str(app_dir),
                    "cache_hits": 7,
                    "cache_misses": 1,
                    "compiled_swift_targets": 1,
                }
                stdout.write(json.dumps(payload, indent=2).encode("utf-8"))
                stdout.flush()
                m = mock.MagicMock()
                m.pid = 12345
                m.returncode = 0
                return m

            with (
                mock.patch.object(subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(["pgrep"], 1, "", "")),
                mock.patch.object(bench_common, "_wait4_proc", return_value=(0, 0.4, 0.1)),
            ):
                res = bench_common.run_xcloom_direct(
                    "/usr/bin/true", preset, tdp, None, cache_dir, dd_dir, tdp, fb
                )
            self.assertEqual(captured_env["XCLOOM_LOCAL_DERIVED_DATA_DIR"], str(dd_dir))
            self.assertEqual(captured_env["XCLOOM_LOCAL_CACHE_DIR"], str(cache_dir))
            self.assertNotIn("XCLOOM_DERIVED_DATA_DIR", captured_env)
            self.assertIs(res["ok"], True)
            self.assertEqual(res["engine"], "direct")
            self.assertEqual(res["cache_hits"], 7)
            self.assertTrue(res["app_under_dd"])
            self.assertGreater(res["dd_mib"], 0.0)
            self.assertNotIn("app_path_local", bench_common.sanitize_obj_paths(res))

            # Both engines share one pinned DEVELOPER_DIR so xcloom never follows a repo's .xcode-version elsewhere
            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(bench_common, "_RESOLVED_DEVELOPER_DIR", None),
                mock.patch.object(subprocess, "check_output", return_value="/Applications/Xcode-27.2.app/Contents/Developer\n"),
            ):
                os.environ.pop("DEVELOPER_DIR", None)
                env_pinned = bench_common.xcode_env({"XCLOOM_NO_GLOBAL_CAS": "1"})
            self.assertEqual(env_pinned["DEVELOPER_DIR"], "/Applications/Xcode-27.2.app/Contents/Developer")
            with mock.patch.dict(os.environ, {"DEVELOPER_DIR": "/opt/OtherXcode.app/Contents/Developer"}):
                self.assertEqual(bench_common.xcode_env()["DEVELOPER_DIR"], "/opt/OtherXcode.app/Contents/Developer")

            # Fail closed when engine reports fallback
            def fake_popen_fallback(cmd, env=None, stdout=None, stderr=None, **_kw):
                payload = {
                    "status": "succeeded",
                    "ok": True,
                    "engine": "xcodebuild",
                    "engine_fallback_reason": "unsupported build phase",
                    "app_path": str(app_dir),
                }
                stdout.write(json.dumps(payload, indent=2).encode("utf-8"))
                stdout.flush()
                m = mock.MagicMock()
                m.pid = 12346
                return m

            with (
                mock.patch.object(subprocess, "Popen", side_effect=fake_popen_fallback),
                mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(["pgrep"], 1, "", "")),
                mock.patch.object(bench_common, "_wait4_proc", return_value=(0, 0.1, 0.1)),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    bench_common.run_xcloom_direct(
                        "/usr/bin/true", preset, tdp, None, cache_dir, dd_dir, tdp, fb
                    )
            self.assertIn("direct", str(ctx.exception).lower())

    def test_summarize_series_empty_returns_none_not_zero(self) -> None:
        empty = bench_common.summarize_series([])
        self.assertEqual(empty["n"], 0)
        self.assertIsNone(empty["median"])
        self.assertIsNone(empty["min"])
        self.assertIsNone(empty["max"])
        self.assertIsNone(empty["p90"])
        self.assertIsNone(empty["p95"])
        self.assertIsNone(empty["iqr"])
        self.assertIsNone(empty["ci95_low"])
        self.assertIsNone(empty["mean"])

    def test_summarize_series_stats_iqr_p95_and_ci(self) -> None:
        vals = [float(i) for i in range(1, 21)]  # 1..20 (n=20 -> p95_is_max=False)
        s = bench_common.summarize_series(vals)
        self.assertEqual(s["n"], 20)
        self.assertEqual(s["median"], 10.5)
        self.assertEqual(s["min"], 1.0)
        self.assertEqual(s["max"], 20.0)
        self.assertEqual(s["p95"], 19.0)
        self.assertIs(s["p95_is_max"], False)
        self.assertGreater(s["iqr"], 0.0)
        self.assertLessEqual(s["ci95_low"], s["median"])
        self.assertGreaterEqual(s["ci95_high"], s["median"])

        small = bench_common.summarize_series([4.0, 1.0, 2.0, 3.0, 5.0])
        self.assertIs(small["p95_is_max"], True)
        self.assertEqual(small["p95"], 5.0)

    def test_count_package_swift_targets_ignores_dependencies_and_comments(self) -> None:
        pkg_swift = """\
// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "Demo",
    products: [
        .library(name: "Core", targets: ["Core"]),
        .library(name: "Support", targets: ["Support"]),
    ],
    targets: [
        // .target(name: "CommentedOut"),
        /* .target(name: "BlockCommented"), */
        .target(
            name: "Core",
            dependencies: [
                .target(name: "Support"),
                .product(name: "Foo", package: "foo"),
            ],
            plugins: [
                .plugin(name: "LintPlugin")
            ]
        ),
        .target(name: "Support"),
        .testTarget(
            name: "CoreTests",
            dependencies: [.target(name: "Core")]
        ),
        .macro(name: "CoreMacros", dependencies: []),
    ]
)
"""
        self.assertEqual(bench_common.count_package_swift_targets(pkg_swift), 4)

    def test_agent_validation_does_not_depend_on_directory_scan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dd = root / "dd"
            app = dd / "Target.app"
            app.mkdir(parents=True)
            exe = app / "Target"
            meta = {"CFBundleIdentifier": "org.example.target", "CFBundleExecutable": "Target"}
            (app / "Info.plist").write_bytes(plistlib.dumps(meta))
            exe.write_bytes(b"fixture")
            exe.chmod(0o755)
            report = {"ok": True, "status": "succeeded", "engine": "direct", "app_path": str(app)}

            def run(payload, rc=0):
                def emit(cmd, env, stdout, stderr):
                    stdout.write(payload.encode())
                    return mock.Mock()

                with (
                    mock.patch.object(subprocess, "Popen", side_effect=emit),
                    mock.patch.object(bench_common, "_wait4_proc", return_value=(rc, 0.1, 0.0)),
                    mock.patch.object(bench_common, "dir_size_bytes", side_effect=AssertionError("DD scan")),
                ):
                    return bench_common.run_xcloom_direct(
                        "xcloom", {"scheme": "Target"}, root, None, root / "cache", dd, root,
                        root / "fb.json", collect_diagnostics=False,
                    )

            good = json.dumps(report)
            self.assertNotIn("dd_mib", run(good))
            self.assertEqual(run("compile error", 1)["rc"], 1)
            for payload in [
                "{", "[" + good + "]", '{"nested":' + good, good + "{}", "not JSON",
                *(json.dumps({**report, **override}) for override in [
                    {"engine": "xcodebuild"}, {"ok": False}, {"status": "failed"},
                    {"engine_fallback_reason": "fallback"}, {"app_path": str(root)},
                    {"bundle_id": "org.example.other"},
                ]),
            ]:
                with self.subTest(payload=payload), self.assertRaises(RuntimeError):
                    run(payload)
            exe.write_bytes(b"")
            with self.assertRaises(RuntimeError):
                run(good)
            exe.unlink()
            exe.symlink_to(sys.executable)
            with self.assertRaises(RuntimeError):
                run(good)

    def test_agent_edits_are_identical_across_concurrency_levels(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "App.swift"
            def edits(count):
                schedule = n6.DeterministicAgentSchedule(15, count, 0, 1.0, fresh_prob=0)
                files = []
                for _ in range(12):
                    action = schedule.next_action()
                    if action.action_kind == n6.ACTION_SINGLE_EDIT:
                        bench_common.apply_typed_edit(path, "func f() {}", action.edit_tag(0), action.edit_kind)
                        files.append(path.read_bytes())
                return files
            small = edits(1)
            self.assertTrue(small)
            self.assertEqual(small, edits(12))

    def test_apply_typed_edits_and_legacy_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "a.swift"
            p2 = Path(td) / "b.swift"
            base_swift = "struct S {\n    func render() -> Int {\n        return 1\n    }\n}\n"
            p1.write_text(base_swift, encoding="utf-8")
            p2.write_text(base_swift, encoding="utf-8")
            bench_common.edit_swift_file_one_line(p1, "round-1")
            bench_common.edit_swift_file_one_line(p2, "round-1")
            self.assertEqual(p1.read_text(encoding="utf-8"), p2.read_text(encoding="utf-8"))

            # E1 body-only modifies existing func body
            meta1 = bench_common.apply_typed_edit(p1, base_swift, "t1", bench_common.EDIT_E1_BODY_ONLY)
            self.assertTrue(meta1["matched_body"])
            self.assertIn("_benchBody_t1", p1.read_text(encoding="utf-8"))

            # E2 internal signature change emits internal symbol (not private IsolatedAdditive)
            meta2 = bench_common.apply_typed_edit(p1, base_swift, "t2", bench_common.EDIT_E2_INTERNAL_SIG)
            self.assertEqual(meta2["edit_kind"], bench_common.EDIT_E2_INTERNAL_SIG)
            self.assertIn("internal enum _BenchInternalAPI_t2", p1.read_text(encoding="utf-8"))

            # E3 stored property
            bench_common.apply_typed_edit(p1, base_swift, "t3", bench_common.EDIT_E3_STORED_PROPERTY)
            self.assertIn("internal struct _BenchLayout_t3", p1.read_text(encoding="utf-8"))

            # E5 xcstrings JSON mutation
            xc = Path(td) / "Localizable.xcstrings"
            base_xc = json.dumps({"sourceLanguage": "en", "strings": {}})
            xc.write_text(base_xc, encoding="utf-8")
            bench_common.apply_typed_edit(xc, base_xc, "t5", bench_common.EDIT_E5_RESOURCE)
            parsed_xc = json.loads(xc.read_text(encoding="utf-8"))
            self.assertIn("_bench_e5_t5", parsed_xc["strings"])

    def test_compare_app_bundles_detects_parity_and_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            a = tdp / "A.app"
            b = tdp / "B.app"
            for d in (a, b):
                (d / "Frameworks" / "Core.framework").mkdir(parents=True)
                (d / "Info.plist").write_bytes(
                    plistlib.dumps({
                        "CFBundleIdentifier": "com.example.app",
                        "CFBundleExecutable": "App",
                        "MinimumOSVersion": "18.0",
                        "DTPlatformName": "iphonesimulator",
                    })
                )
                (d / "Assets.car").write_bytes(b"fake")
            missing_arch = bench_common.compare_app_bundles(a, b)
            self.assertFalse(missing_arch["equivalent_core"])
            baseline = bench_common.inspect_app_bundle(a)
            other = bench_common.inspect_app_bundle(b)
            baseline["macho_archs"] = other["macho_archs"] = ["ARM64"]
            same = bench_common.compare_app_reports(baseline, other)
            self.assertTrue(same["equivalent_core"])
            self.assertEqual(same["info_plist_diffs"], {})

            # Introduce drift in B's Info.plist and Frameworks
            (b / "Info.plist").write_bytes(
                plistlib.dumps({
                    "CFBundleIdentifier": "com.example.other",
                    "CFBundleExecutable": "App",
                    "MinimumOSVersion": "18.0",
                    "DTPlatformName": "iphonesimulator",
                })
            )
            self.assertTrue(bench_common.compare_app_reports(baseline, other)["equivalent_core"])
            diff = bench_common.compare_app_bundles(a, b)
            self.assertFalse(diff["equivalent_core"])
            self.assertIn("CFBundleIdentifier", diff["info_plist_diffs"])

    def test_both_spellings_and_s3_error_filter_and_path_sanitization(self) -> None:
        spellings = n2.both_spellings(Path("/private/tmp/work/wt1"))
        self.assertIn("/private/tmp/work/wt1", spellings)
        self.assertIn("/tmp/work/wt1", spellings)

        fake_s3_log = (
            "SwiftCompile normal arm64 Compiling\\ UnlockFeatureView.swift /tmp/wt/UnlockFeatureView.swift\n"
            "error: unable to attach DB: error: accessing build database "
            '"/' + "Users" + '/alice/work/dd/build.db": database is locked\n'
        )
        snips = n2.filter_s3_error_snippets(fake_s3_log)
        self.assertEqual(len(snips), 1)
        self.assertIn("database is locked", snips[0])
        self.assertNotIn("UnlockFeatureView", snips[0])
        self.assertIn("/<redacted-user>/work/dd/build.db", snips[0])

    def test_provenance_and_resume_guard_fails_closed_on_drift(self) -> None:
        prov = bench_common.compute_provenance(ROOT)
        self.assertIn("bench_common.py", prov["script_sha256"])
        self.assertEqual(len(prov["presets_sha256"]), 64)
        # Matching provenance succeeds
        bench_common.check_resume_provenance({"provenance": prov}, prov)
        # Missing provenance fails closed
        with self.assertRaises(RuntimeError):
            bench_common.check_resume_provenance({}, prov)
        # Drifted script hash fails closed
        drifted = json.loads(json.dumps(prov))
        drifted["script_sha256"]["bench_common.py"] = "0" * 64
        with self.assertRaises(RuntimeError):
            bench_common.check_resume_provenance({"provenance": drifted}, prov)

    def test_run_clean_xcodebuild_idempotent_retry_and_exhaustion(self) -> None:
        contaminated = {
            "rc": 0,
            "wall_s": 9.9,
            "contaminated": True,
            "foreign_builds_seen": ["999:xcodebuild"],
            "summary_task_count": 10,
        }
        clean_low_tasks = {
            "rc": 0,
            "wall_s": 1.1,
            "contaminated": False,
            "foreign_builds_seen": [],
            "summary_task_count": 0,
        }
        resets = [0]

        def on_reset() -> None:
            resets[0] += 1

        # Retry invokes reset_before_retry and fails closed if task count dropped below min_expected_tasks
        with (
            mock.patch.object(bench_common, "wait_for_idle", return_value={"waited_s": 0.5}),
            mock.patch.object(bench_common, "run_xcodebuild_timed", side_effect=[contaminated, clean_low_tasks]),
        ):
            with self.assertRaises(RuntimeError) as ctx_tasks:
                bench_common.run_clean_xcodebuild(
                    ["xcodebuild"], Path("."), {}, None,
                    max_load=5.0, max_retries=2, label="non-idempotent",
                    reset_before_retry=on_reset, min_expected_tasks=5,
                )
        self.assertEqual(resets[0], 1)
        self.assertIn("non-idempotent", str(ctx_tasks.exception))

        # Exhausted retries fail closed
        with (
            mock.patch.object(bench_common, "wait_for_idle", return_value={"waited_s": 0.0}),
            mock.patch.object(bench_common, "run_xcodebuild_timed", return_value=contaminated),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                bench_common.run_clean_xcodebuild(
                    ["xcodebuild"], Path("."), {}, None,
                    max_load=5.0, max_retries=1, label="test-round",
                )
        self.assertIn("contaminated", str(ctx.exception))

    def test_presets_and_real_prs_have_full_40_char_shas_and_no_local_paths(self) -> None:
        sha_re = re.compile(r"^[0-9a-f]{40}$")
        required_keys = {
            "repo", "commit", "local_dir", "container_kind",
            "container_path", "scheme", "edit_file", "has_remote_spm", "prep_cmd",
        }
        valid_categories = {"sample", "small", "medium", "large", "monorepo"}

        host_path_re = re.compile(r"/(?:Users|Volumes)/")
        presets_raw = (ROOT / "presets.json").read_text(encoding="utf-8")
        wide_raw = (ROOT / "presets_wide_n1.json").read_text(encoding="utf-8")
        prs_raw = (ROOT / "real_prs.json").read_text(encoding="utf-8")
        for label, raw in (("presets.json", presets_raw), ("presets_wide_n1.json", wide_raw), ("real_prs.json", prs_raw)):
            self.assertNotRegex(raw, host_path_re, f"{label} must not contain local host paths")

        presets = bench_common.load_presets(ROOT)
        wide_presets = bench_common.load_presets(ROOT, presets_file="presets_wide_n1.json")
        prs = json.loads(prs_raw)

        self.assertGreaterEqual(len(wide_presets), 18)
        self.assertLessEqual(len(wide_presets), 20)

        for label, table in (("presets.json", presets), ("presets_wide_n1.json", wide_presets)):
            for name, cfg in table.items():
                self.assertTrue(required_keys.issubset(cfg.keys()), f"{label}:{name} missing keys")
                self.assertRegex(cfg["commit"], sha_re, f"{label}:{name} commit must be 40-char hex SHA")
                self.assertTrue(
                    cfg["repo"].startswith("https://github.com/"),
                    f"{label}:{name} repo must be a public https://github.com/ URL",
                )
                self.assertFalse(cfg["repo"].endswith(".git"), f"{label}:{name} repo URL should not end with .git")
                self.assertIn(cfg["container_kind"], {"project", "workspace"}, f"{label}:{name} invalid container_kind")
                self.assertIsInstance(cfg["has_remote_spm"], bool, f"{label}:{name} has_remote_spm must be bool")
                self.assertFalse(Path(cfg["local_dir"]).is_absolute(), f"{label}:{name} local_dir must be relative")
                self.assertFalse(Path(cfg["container_path"]).is_absolute(), f"{label}:{name} container_path must be relative")
                self.assertFalse(Path(cfg["edit_file"]).is_absolute(), f"{label}:{name} edit_file must be relative")
                if label == "presets_wide_n1.json":
                    self.assertIn(cfg.get("category"), valid_categories, f"{label}:{name} invalid category")

        for name, core_cfg in presets.items():
            self.assertIn(name, wide_presets, f"flagship {name} must be included in presets_wide_n1.json")
            for k in required_keys:
                self.assertEqual(
                    wide_presets[name][k],
                    core_cfg[k],
                    f"flagship {name}.{k} diverged between presets.json and presets_wide_n1.json",
                )

        for pr in prs:
            self.assertIn(pr["preset"], presets)
            self.assertRegex(pr["base_sha"], sha_re, f"{pr['id']} base_sha must be 40-char hex SHA")
            self.assertRegex(pr["merge_sha"], sha_re, f"{pr['id']} merge_sha must be 40-char hex SHA")

    def test_load_presets_accepts_absolute_path(self) -> None:
        loaded = bench_common.load_presets(presets_file=ROOT / "presets_wide_n1.json")
        self.assertIn("wordpress-ios", loaded)
        self.assertIn("food-truck", loaded)

    def test_collect_project_metrics_pbxproj_local_spm_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            proj = wt / "Demo.xcodeproj"
            (proj / "project.xcworkspace" / "xcshareddata" / "swiftpm").mkdir(parents=True)
            (proj / "project.pbxproj").write_text(
                "\n".join([
                    "/* Begin PBXNativeTarget section */",
                    "  AA01 = { isa = PBXNativeTarget; name = Demo; };",
                    "  AA02 = { isa = PBXNativeTarget; name = DemoWidget; };",
                    "  AA03 = { isa = PBXAggregateTarget; name = Lint; };",
                ]),
                encoding="utf-8",
            )
            (proj / "project.xcworkspace" / "xcshareddata" / "swiftpm" / "Package.resolved").write_text(
                json.dumps({"pins": [{"identity": "a"}, {"identity": "b"}], "version": 2}),
                encoding="utf-8",
            )
            (wt / "Sources").mkdir()
            (wt / "Sources" / "App.swift").write_text("struct App {}\n", encoding="utf-8")
            (wt / "Sources" / "Legacy.m").write_text("int x = 1;\n", encoding="utf-8")
            (wt / "Sources" / "Crypto.c").write_text("int c = 1;\n", encoding="utf-8")
            (wt / "LocalPkg").mkdir()
            (wt / "LocalPkg" / "Package.swift").write_text(
                'let p = Package(targets: [.target(name: "Core", dependencies: [.target(name: "Sub")]), .testTarget(name: "CoreTests")])\n',
                encoding="utf-8",
            )
            (wt / "LocalPkg" / "Core.swift").write_text("struct Core {}\n", encoding="utf-8")
            for ignored in (".git", "Pods", "DerivedData", "SourcePackages", ".build"):
                d = wt / ignored
                d.mkdir()
                (d / "Ignored.swift").write_text("struct Ignored {}\n", encoding="utf-8")
                (d / "Package.swift").write_text('let p = Package(targets: [.target(name: "Bad")])\n', encoding="utf-8")

            preset = {
                "container_kind": "project",
                "container_path": "Demo.xcodeproj",
                "category": "small",
                "ui_stack": "swiftui",
            }
            m = bench_common.collect_project_metrics(wt, preset)
            self.assertEqual(m["category"], "small")
            self.assertEqual(m["xcode_project_count"], 1)
            self.assertEqual(m["xcode_target_count"], 3)
            self.assertEqual(m["local_spm_package_count"], 1)
            self.assertEqual(m["local_spm_target_count"], 2)  # must NOT count dependencies:[.target("Sub")]
            self.assertEqual(m["total_target_count"], 5)
            self.assertEqual(m["spm_resolved_package_count"], 2)
            self.assertEqual(m["spm_binary_artifact_count"], 0)
            self.assertEqual(m["swift_file_count"], 2)
            self.assertEqual(m["objc_file_count"], 1)
            self.assertEqual(m["c_cpp_file_count"], 1)
            self.assertEqual(m["source_file_count"], 4)  # swift + objc + c_cpp

    def test_collect_project_metrics_workspace_and_xcode27_xcproj(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            ws = wt / "App.xcworkspace"
            ws.mkdir()
            (ws / "contents.xcworkspacedata").write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<Workspace version="1.0">
  <FileRef location="group:Main.xcodeproj"></FileRef>
  <Group location="group:Sub">
    <FileRef location="group:Lib.xcodeproj"></FileRef>
  </Group>
</Workspace>
""",
                encoding="utf-8",
            )
            main_proj = wt / "Main.xcodeproj"
            main_proj.mkdir()
            (main_proj / "project.xcproj").write_text(
                '{\n  "targets": [\n    {"name": "Main",},\n    {"name": "NSE",},\n  ],\n}\n',
                encoding="utf-8",
            )
            lib_proj = wt / "Sub" / "Lib.xcodeproj"
            lib_proj.mkdir(parents=True)
            (lib_proj / "project.pbxproj").write_text(
                "BB01 = { isa = PBXNativeTarget; name = Lib; };\n",
                encoding="utf-8",
            )
            sp_dir = wt / "SourcePackages"
            sp_dir.mkdir()
            (sp_dir / "workspace-state.json").write_text(
                json.dumps({
                    "object": {
                        "dependencies": [{"name": "dep1"}, {"name": "dep2"}, {"name": "dep3"}],
                        "artifacts": [{"path": "/tmp/a.xcframework"}],
                    }
                }),
                encoding="utf-8",
            )

            preset = {
                "container_kind": "workspace",
                "container_path": "App.xcworkspace",
                "category": "large",
            }
            m = bench_common.collect_project_metrics(wt, preset, sp_dir=sp_dir)
            self.assertEqual(m["xcode_project_count"], 2)
            self.assertEqual(m["xcode_target_count"], 3)
            self.assertEqual(m["spm_resolved_package_count"], 3)
            self.assertEqual(m["spm_binary_artifact_count"], 1)

    def test_relocate_source_packages_state_rewrites_foreign_xcframework_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sp_dir = Path(td) / "dd_s1" / "SourcePackages"
            sp_dir.mkdir(parents=True)
            ws = sp_dir / "workspace-state.json"
            ws.write_text(
                json.dumps({
                    "object": {
                        "artifacts": [
                            {"path": "/other-host/cache/swiftfin/SourcePackages/artifacts/mpvui/Libmpv.xcframework"}
                        ]
                    }
                }),
                encoding="utf-8",
            )
            bench_common.relocate_source_packages_state(sp_dir)
            rewritten = json.loads(ws.read_text(encoding="utf-8"))
            self.assertEqual(
                rewritten["object"]["artifacts"][0]["path"],
                f"{sp_dir.resolve()}/artifacts/mpvui/Libmpv.xcframework",
            )

    def test_n6_nestable_schedule_replay_and_action_mix(self) -> None:
        # Nestable seed: agents 0..3 at A=4 produce the EXACT same action/think stream as agents 0..3 at A=8.
        def agent_stream(seed: int, agents: int, aid: int, steps: int, fresh_prob: float = 0.15) -> list[tuple[str, str, float, int]]:
            sched = n6.DeterministicAgentSchedule(seed, agents, aid, mean_think_s=30.0, fresh_prob=fresh_prob)
            return [(a.action_kind, a.edit_kind, a.think_after_s, a.fresh_commit_idx) for a in (sched.next_action() for _ in range(steps))]

        for aid in range(4):
            self.assertEqual(agent_stream(42, 4, aid, 30), agent_stream(42, 8, aid, 30))

        # fresh_prob=0.0 produces zero fresh_worktree actions
        no_fresh = agent_stream(42, 4, 0, 200, fresh_prob=0.0)
        self.assertTrue(all(x[0] != n6.ACTION_FRESH_WORKTREE for x in no_fresh))

        # Empirical distribution over 10,000 draws matches 60% / 25% / 15% within ±2%.
        sched = n6.DeterministicAgentSchedule(seed=42, agent_count=1, agent_id=0, mean_think_s=10.0)
        counts = {k: 0 for k in n6.ACTION_KINDS}
        n_draws = 10000
        for _ in range(n_draws):
            counts[sched.next_action().action_kind] += 1
        self.assertAlmostEqual(counts[n6.ACTION_SINGLE_EDIT] / n_draws, 0.60, delta=0.02)
        self.assertAlmostEqual(counts[n6.ACTION_MULTI_EDIT] / n_draws, 0.25, delta=0.02)
        self.assertAlmostEqual(counts[n6.ACTION_FRESH_WORKTREE] / n_draws, 0.15, delta=0.02)

    def test_n6_parse_macos_telemetry_fixtures_and_pe_ticks(self) -> None:
        vm_fixture = """\
Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                 15111622.
Pages active:                                8335208.
Pages wired down:                            1179297.
Pages occupied by compressor:                 540263.
Compressions:                              109548735.
Decompressions:                             16431400.
Pageins:                                  6566295104.
Pageouts:                                     313298.
Swapins:                                         648.
Swapouts:                                       1776.
"""
        vm = n6.parse_vm_stat(vm_fixture)
        self.assertEqual(vm["page_size_bytes"], 16384)
        self.assertAlmostEqual(vm["host_compressed_mib"], round(540263 * 16384 / (1024 ** 2), 2), places=2)
        self.assertEqual(vm["pageouts"], 313298)
        self.assertEqual(vm["compressions"], 109548735)
        self.assertEqual(vm["swapouts"], 1776)

        swap_m = n6.parse_swapusage("vm.swapusage: total = 1024.00M  used = 19.75M  free = 1004.25M  (encrypted)")
        self.assertEqual(swap_m["swap_used_mib"], 19.75)
        swap_units = n6.parse_swapusage("vm.swapusage: total = 2.00G  used = 1.50G  free = 512.00K  (encrypted)")
        self.assertEqual(swap_units["swap_total_mib"], 2048.0)
        self.assertEqual(swap_units["swap_used_mib"], 1536.0)
        self.assertEqual(swap_units["swap_free_mib"], 0.5)

        iostat_fixture = """\
      cpu    load average
 us sy id   1m   5m   15m
 60 24 16  61.20 53.88 56.32
 77 23  0  61.20 53.88 56.32
"""
        cpu = n6.parse_iostat_cpu(iostat_fixture)
        self.assertEqual(cpu["cpu_used_pct"], 100.0)
        self.assertEqual(cpu["iostat_load_1m"], 61.2)

        disk_fixture = """\
              disk0              disk11
    KB/t  tps  MB/s     KB/t  tps  MB/s
   21.33 2201 45.83    31.15    2  0.05
   78.60  142 10.88     0.00    0  0.00
"""
        disk = n6.parse_iostat_disk(disk_fixture)
        self.assertEqual(disk["disk_tps"], 142.0)
        self.assertEqual(disk["disk_mb_per_s"], 10.88)

        # P/E cluster busy% from host_processor_info ticks (2 E-cores at 25% busy, 2 P-cores at 100% busy)
        prev = [(0, 0, 0, 0)] * 4
        cur = [
            (25, 0, 75, 0),
            (20, 5, 75, 0),
            (80, 20, 0, 0),
            (90, 10, 0, 0),
        ]
        pe = bench_common.compute_cpu_busy_from_ticks(prev, cur, p_core_count=2, e_core_count=2)
        self.assertEqual(pe["e_core_busy_pct"], 25.0)
        self.assertEqual(pe["p_core_busy_pct"], 100.0)
        self.assertEqual(pe["cpu_used_pct"], 62.5)
        self.assertIsNone(pe["super_core_busy_pct"])

        # 3-tier Apple Silicon (e.g. 6 E + 4 P + 2 Super = 12 cores)
        prev12 = [(0, 0, 0, 0)] * 12
        cur12 = [(10, 0, 90, 0)] * 6 + [(50, 0, 50, 0)] * 4 + [(90, 10, 0, 0)] * 2
        pe3 = bench_common.compute_cpu_busy_from_ticks(
            prev12, cur12, p_core_count=4, e_core_count=6, super_core_count=2
        )
        self.assertEqual(pe3["e_core_busy_pct"], 10.0)
        self.assertEqual(pe3["super_core_busy_pct"], 100.0)
        self.assertAlmostEqual(pe3["p_core_busy_pct"], 66.67, places=2)

        # Runtime host/IP token redaction via BENCH_REDACT_TOKENS
        with mock.patch.dict(os.environ, {"BENCH_REDACT_TOKENS": "198.51.100.42,lab-host-99"}):
            red = bench_common.sanitize_host_paths("ssh 198.51.100.42 on lab-host-99")
            self.assertNotIn("198.51.100.42", red)
            self.assertNotIn("lab-host-99", red)

        # Resident idle daemons (0% CPU) must not trigger false contamination; active daemons & any build tool must
        ps_idle_vs_busy = (
            "  PID  PPID  %CPU COMM\n"
            "  273     1   0.0 /System/Library/CoreServices/TimeMachine/backupd\n"
            "  300     1   0.2 /System/Library/PrivateFrameworks/XprotectFramework/XprotectService\n"
            "  401     1  42.5 /System/Library/Frameworks/CoreServices/mdworker_shared\n"
            "  501     1   0.0 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild\n"
        )
        with mock.patch.object(subprocess, "check_output", return_value=ps_idle_vs_busy):
            found = bench_common.competing_build_procs(exclude_tree_of=99999)
        self.assertEqual(found, ["401:mdworker_shared(42%)", "501:xcodebuild"])

        ps_fixture = """\
  PID    RSS  %CPU COMM
    1  35872   2.8 /sbin/launchd
  401 204800  85.5 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild
  402 512000 120.0 /Applications/Xcode.app/Contents/SharedFrameworks/SwiftBuild.framework/SWBBuildService
  403 307200  99.5 /Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swift-frontend
"""
        ps = n6.parse_ps_build_rss(ps_fixture)
        self.assertEqual(ps["build_proc_count"], 3)
        self.assertAlmostEqual(ps["build_rss_mib"], 1000.0, places=2)

    def test_n6_classify_saturation_walls_and_ram_wall_model(self) -> None:
        ok = n6.classify_saturation(
            logical_cpus=16, cpu_used_median=42.0, cpu_used_p95=70.0, p_core_busy_median=50.0,
            load_1m_max=8.0, swap_delta_mib_max=10.0, swapouts_per_s_max=0.0, vm_pressure_level_max=1,
            thermal_throttled=False, relative_slo_breached_actions=[], fail_count=0,
        )
        self.assertFalse(ok["saturated"])
        self.assertEqual(ok["primary_wall"], "none")

        all_walls = n6.classify_saturation(
            logical_cpus=16, cpu_used_median=70.0, cpu_used_p95=80.0, p_core_busy_median=95.0,
            load_1m_max=40.0, swap_delta_mib_max=0.0, swapouts_per_s_max=12.0, vm_pressure_level_max=2,
            thermal_throttled=True, relative_slo_breached_actions=["single_edit"], fail_count=1,
        )
        self.assertTrue(all_walls["saturated"])
        self.assertEqual(
            all_walls["flags"],
            ["ram_pressure", "thermal_throttled", "cpu_saturated", "runqueue_overloaded", "latency_slo_breached", "build_failures"],
        )

        # Analytical RAM-wall capacity check for N6-Sim
        cap = n6_sim.compute_analytical_ram_wall(
            total_ram_gib=128.0, baseline_used_gib=16.0, headroom_gib=12.0,
            per_sim_footprint_mib=3072.0, per_agent_build_peak_mib=2048.0, sims_per_agent=1.0,
        )
        self.assertEqual(cap["analytical_max_agents"], 20)

    def test_n6_closed_loop_warmup_measure_cooldown_littles_law_and_fail_closed(self) -> None:
        class FakeSampler:
            def __init__(self, snaps: list[dict[str, float]]) -> None:
                self.samples = snaps

            def __enter__(self) -> "FakeSampler":
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

        # Fail closed when measurement window yields zero builds (warmup_s=0, window_s=0 -> immediate exit)
        with self.assertRaises(RuntimeError) as ctx:
            n6.run_closed_loop_window(
                engine="engine_a",
                agents=2,
                warmup_s=0.0,
                window_s=0.0,
                think_s=0.0,
                seed=42,
                logical_cpus=16,
                execute_action=lambda _aid, _act, on_s, on_e: (on_s(), on_e(), {"wall_s": 1.0, "rc": 0})[2],
                sample_baseline=lambda: {"swap_used_mib": 10.0},
                start_sampler=lambda _g: FakeSampler([]),
                sleep_fn=lambda _s: None,
                clock_fn=lambda: 100.0,
            )
        self.assertIn("zero measured builds", str(ctx.exception).lower())

        # Deterministic 3-phase run (warmup [0, 10) -> measure [10, 70) -> cooldown) with neutral engine configs
        def run_neutral(engine: str, wall_map: dict[str, float], snaps: list[dict[str, float]], baseline_a1: dict | None = None) -> dict:
            lock = threading.Lock()
            now_s = [0.0]

            def fake_clock() -> float:
                with lock:
                    return now_s[0]

            def fake_exec(agent_id: int, action: n6.ScheduledAction, on_s, on_e) -> dict:
                on_s()
                w = wall_map[action.action_kind]
                with lock:
                    now_s[0] += w
                on_e()
                return {"wall_s": w, "rc": 0, "task_count": 3, "cpu_user_s": 0.5, "cpu_sys_s": 0.1}

            return n6.run_closed_loop_window(
                engine=engine,
                agents=2,
                warmup_s=10.0,
                window_s=60.0,
                think_s=0.0,
                seed=42,
                logical_cpus=16,
                execute_action=fake_exec,
                sample_baseline=lambda: {"swap_used_mib": 20.0},
                start_sampler=lambda _g: FakeSampler(snaps),
                sleep_fn=lambda _s: None,
                clock_fn=fake_clock,
                baseline_a1=baseline_a1,
            )

        a1_ref = {
            "goodput_builds_per_hour": 360.0,
            "wall_s": {"mean": 5.0},
            "by_action_kind": {
                n6.ACTION_SINGLE_EDIT: {"wall_s": {"p90": 5.0}},
                n6.ACTION_MULTI_EDIT: {"wall_s": {"p90": 7.0}},
                n6.ACTION_FRESH_WORKTREE: {"wall_s": {"p90": 15.0}},
            },
        }
        res_hi = run_neutral(
            "engine_a",
            {n6.ACTION_SINGLE_EDIT: 12.0, n6.ACTION_MULTI_EDIT: 14.0, n6.ACTION_FRESH_WORKTREE: 20.0},
            [
                {"t_s": 20.0, "cpu_used_pct": 92.0, "p_core_busy_pct": 96.0, "e_core_busy_pct": 70.0, "load_1m": 36.0, "build_rss_mib": 4000.0, "build_phys_footprint_mib": 3200.0, "swap_used_mib": 400.0, "host_compressed_mib": 2048.0, "vm_pressure_level": 2, "swapouts_per_s": 1.5},
            ],
            baseline_a1=a1_ref,
        )
        res_lo = run_neutral(
            "engine_b",
            {n6.ACTION_SINGLE_EDIT: 5.0, n6.ACTION_MULTI_EDIT: 6.0, n6.ACTION_FRESH_WORKTREE: 10.0},
            [
                {"t_s": 20.0, "cpu_used_pct": 40.0, "p_core_busy_pct": 45.0, "e_core_busy_pct": 25.0, "load_1m": 6.0, "build_rss_mib": 1200.0, "build_phys_footprint_mib": 900.0, "swap_used_mib": 20.0, "host_compressed_mib": 1024.0, "vm_pressure_level": 1, "swapouts_per_s": 0.0},
            ],
            baseline_a1=a1_ref,
        )

        # Warmup events were excluded from steady-state measured events
        self.assertGreater(res_hi["warmup_events_count"], 0)
        self.assertGreater(res_hi["completed_total"], 0)
        self.assertIsNotNone(res_hi["littles_law"]["expected_agents"])
        self.assertTrue(res_hi["saturation_classification"]["saturated"])
        self.assertIn("ram_pressure", res_hi["saturation_classification"]["flags"])
        self.assertIn("latency_slo_breached", res_hi["saturation_classification"]["flags"])

        self.assertFalse(res_lo["saturation_classification"]["saturated"])
        self.assertEqual(res_lo["saturation_classification"]["primary_wall"], "none")

        # Verify summarize.py renders N6 markdown table and CSV cleanly (and handles N3/N4 missing modes without crashing)
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            report = {
                "experiment": "N6_closed_loop_agent_workload",
                "host": {"cpu_brand": "Apple M3 Max", "logical_cpus": 16, "memory_gib": 128.0},
                "warmup_s": 10.0,
                "window_s": 60.0,
                "think_s": 0.0,
                "fresh_prob": 0.15,
                "seed": 42,
                "apps": {
                    "swiftfin": {
                        "levels": {
                            "2": {"xcodebuild_default": res_hi, "xcodebuild_tuned": res_lo},
                        }
                    }
                },
            }
            (tdp / "n6_agent_workload_results.json").write_text(json.dumps(report), encoding="utf-8")
            # Also feed N3 error & None p50 + N4 missing mode to prove summarize.py never crashes or prints 0.00s
            (tdp / "n3_concurrency_results.json").write_text(json.dumps({
                "apps": {
                    "broken_app": {"error": "warm failed"},
                    "ok_app": {"4": {"xcodebuild": {"p50_median_s": None, "p95_median_s": None, "throughput_builds_per_hr_median": 0.0, "total_fails": 4}, "xcloom_direct": None}},
                }
            }), encoding="utf-8")
            (tdp / "n4_edit_to_pixel_results.json").write_text(json.dumps({
                "apps": {
                    "swiftfin": {
                        "modes": {"debug_dylib_no": {"error": "warm failed"}, "debug_dylib_yes": {"error": "warm failed"}},
                        "debug_dylib_delta": {"ld_delta_ms": None, "wall_delta_ms": None},
                    }
                }
            }), encoding="utf-8")
            subprocess.run([sys.executable, "-I", str(ROOT / "summarize.py"), "--results-dir", str(tdp)], check=True)
            md = (tdp / "SUMMARY.md").read_text(encoding="utf-8")
            self.assertIn("## N6: Closed-Loop Multi-Agent Workload & Mac Saturation", md)
            self.assertIn("xcodebuild_tuned", md)
            self.assertNotIn("0.00s / 0.00s", md)
            with (tdp / "n6_agent_workload.csv").open(encoding="utf-8") as fh:
                csv_rows = list(csv.DictReader(fh))
            self.assertEqual(len(csv_rows), 2)

    def test_n6_select_secondary_edit_file_prefers_cross_module_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / "App" / "Main").mkdir(parents=True)
            (wt / "App" / "Views").mkdir(parents=True)
            (wt / "AppTests").mkdir(parents=True)
            (wt / "App" / "Main" / "App.swift").write_text("struct App {}\n", encoding="utf-8")
            (wt / "App" / "Views" / "HomeView.swift").write_text("struct HomeView {}\n", encoding="utf-8")
            (wt / "AppTests" / "AppTests.swift").write_text("struct T {}\n", encoding="utf-8")
            (wt / "Package.swift").write_text("// root\n", encoding="utf-8")
            # Local SwiftPM package should be preferred for genuine cross-module edits
            (wt / "Packages" / "Models" / "Sources" / "Models").mkdir(parents=True)
            (wt / "Packages" / "Models" / "Package.swift").write_text("// pkg\n", encoding="utf-8")
            (wt / "Packages" / "Models" / "Sources" / "Models" / "Item.swift").write_text("public struct Item {}\n", encoding="utf-8")

            preset = {
                "container_kind": "project",
                "container_path": "App.xcodeproj",
                "edit_file": "App/Main/App.swift",
            }
            sec = n6.select_secondary_edit_file(wt, preset)
            self.assertEqual(sec, Path("Packages/Models/Sources/Models/Item.swift"))
            self.assertTrue(n6.is_cross_module_secondary(wt, Path(preset["edit_file"]), sec))

            # Remove local package -> falls back to app secondary file
            (wt / "Packages" / "Models" / "Sources" / "Models" / "Item.swift").unlink()
            sec2 = n6.select_secondary_edit_file(wt, preset)
            self.assertEqual(sec2, Path("App/Views/HomeView.swift"))
            self.assertFalse(n6.is_cross_module_secondary(wt, Path(preset["edit_file"]), sec2))

            # Remove last secondary -> must fail closed rather than picking Tests/ or Package.swift
            (wt / "App" / "Views" / "HomeView.swift").unlink()
            with self.assertRaises(RuntimeError):
                n6.select_secondary_edit_file(wt, preset)


if __name__ == "__main__":
    unittest.main()
