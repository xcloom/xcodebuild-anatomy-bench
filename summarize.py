#!/usr/bin/env python3
"""Summarize raw N1-N6 JSON results into concise markdown tables and CSV exports.

Reports attempted/succeeded/failed coverage honestly (no silent survivorship drops),
renders missing metrics as `-` (never `0.00s`), and computes univariate Spearman rank
correlations on pure non-task phases for Wide-N1 scaling regressions.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path
from typing import Any


def fmt_rng(stat: dict | None) -> str:
    if not stat or not stat.get("n") or stat.get("median") is None:
        return "-"
    return f"{stat['median']:.2f}s ({stat['min']:.2f}–{stat['max']:.2f}s)"


def fmt_num(val: float | int | None, fmt: str = ".2f", suffix: str = "") -> str:
    if val is None:
        return "-"
    return f"{val:{fmt}}{suffix}"


def _spearman_rho(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 4:
        return None

    def ranks(vals: list[float]) -> list[float]:
        indexed = sorted(enumerate(vals), key=lambda p: p[1])
        out = [0.0] * len(vals)
        i = 0
        while i < len(indexed):
            j = i
            while j + 1 < len(indexed) and indexed[j + 1][1] == indexed[i][1]:
                j += 1
            avg_rank = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                out[indexed[k][0]] = avg_rank
            i = j + 1
        return out

    rx, ry = ranks(xs), ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if dx == 0.0 or dy == 0.0:
        return None
    return round(num / (dx * dy), 3)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results-dir", required=True)
    args = ap.parse_args()
    rdir = Path(args.results_dir).resolve()
    md: list[str] = ["# xcodebuild Anatomy Benchmark Summary\n"]

    n1_path = rdir / "n1_noop_results.json"
    if n1_path.exists():
        n1 = json.loads(n1_path.read_text(encoding="utf-8"))
        md.append("## N1: No-Op xcodebuild Anatomy\n")
        host = n1.get("host", {})
        md.append(
            f"Host: {host.get('cpu_brand', '?')} ({host.get('logical_cpus', '?')} cores, "
            f"{host.get('memory_gib', '?')} GiB), macOS {host.get('macos_product_version', '?')}, "
            f"{host.get('xcodebuild_version', '?')}\n"
        )
        apps_map = n1.get("apps", {})
        attempted = len(n1.get("attempted_presets") or apps_map)
        succeeded = sum(1 for v in apps_map.values() if isinstance(v, dict) and "summary" in v)
        failed = sum(1 for v in apps_map.values() if isinstance(v, dict) and "error" in v)
        converged_n = sum(
            1 for v in apps_map.values()
            if isinstance(v, dict) and v.get("summary", {}).get("noop_task_count_median") == 0.0
        )
        md.append(f"Coverage: attempted={attempted}, succeeded={succeeded} (converged 0-task={converged_n}, dirty={succeeded - converged_n}), failed={failed}\n")
        md.append(
            "| App | Status | Category | Targets (xc+pkg) | Scheme tgts | SPM pkgs | Files (Sw/ObjC) | "
            "No-op wall (med, range) | Pure non-task | Tasks | Task sum | CLI | Proj+Pkg | BuildDesc | "
            "Task wall | ClangStat | Handoff PATH / Env | Discarded / Wait | Optional Direct |"
        )
        md.append("| --- | --- | --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |")

        rows_csv: list[dict[str, Any]] = []
        reg_pure: list[float] = []
        reg_spm: list[float] = []
        reg_tgts: list[float] = []
        reg_scheme_tgts: list[float] = []

        for app, data in apps_map.items():
            if not isinstance(data, dict):
                continue
            pm = data.get("project_metrics") or data.get("summary", {}).get("project_metrics") or {}
            wm = data.get("warm_scheme_metrics") or data.get("summary", {}).get("warm_scheme_metrics") or {}
            if "error" in data and "summary" not in data:
                md.append(
                    f"| {app} | failed | {pm.get('category') or '-'} | - | - | - | - | "
                    f"ERROR: {data['error']} | - | - | - | - | - | - | - | - | - | - | - |"
                )
                continue
            s = data.get("summary")
            if not s:
                continue
            ph = s["phases_median_s"]
            xc = fmt_rng(s.get("xcloom_direct_noop_s"))
            if xc == "-" and s.get("xcloom_warm_error"):
                xc = "err"
            cat_s = str(pm.get("category") or "-")
            tgt_s = (
                f"{pm['total_target_count']} ({pm['xcode_target_count']}+{pm['local_spm_target_count']})"
                if "total_target_count" in pm
                else "-"
            )
            stgt_s = str(wm["scheme_target_count"]) if "scheme_target_count" in wm else "-"
            spm_s = str(pm["spm_resolved_package_count"]) if "spm_resolved_package_count" in pm else "-"
            files_s = (
                f"{pm['source_file_count']} ({pm['swift_file_count']}/{pm['objc_file_count']})"
                if "source_file_count" in pm
                else "-"
            )
            noop_tasks = s.get("noop_task_count_median")
            status_s = s.get("noop_classification") or ("converged_noop" if noop_tasks == 0 else "dirty_noop")
            pure_med = (
                s.get("pure_non_task_phases_s", {}).get("median")
                if isinstance(s.get("pure_non_task_phases_s"), dict)
                else (
                    round((ph.get("cli_startup_s") or 0) + (ph.get("project_and_pkg_graph_s") or 0) + (ph.get("build_description_s") or 0), 3)
                    if ph else None
                )
            )
            hp = s.get("handoff_path_order", {}).get("all_wall_s", {}).get("median") if s.get("handoff_path_order") else s.get("handoff_wall_s", {}).get("median")
            he = s.get("handoff_extra_env", {}).get("all_wall_s", {}).get("median") if s.get("handoff_extra_env") else None
            handoff_s = f"{fmt_num(hp, '.2f', 's')} / {fmt_num(he, '.2f', 's')}" if he is not None else f"{fmt_num(hp, '.2f', 's')} ({fmt_num(s.get('handoff_task_count_median'), '.0f')})"
            disc_s = f"{s.get('discarded_contaminated_total', 0)} / {fmt_num(s.get('idle_wait_total_s'), '.0f', 's')}"

            md.append(
                f"| {app} | {status_s} | {cat_s} | {tgt_s} | {stgt_s} | {spm_s} | {files_s} | "
                f"{fmt_rng(s['noop_wall_s'])} | {fmt_num(pure_med, '.2f', 's')} | {fmt_num(noop_tasks, '.0f')} | "
                f"{fmt_num(s['noop_task_sum_s'].get('median'), '.2f', 's')} | {fmt_num(ph.get('cli_startup_s'), '.2f', 's')} | "
                f"{fmt_num(ph.get('project_and_pkg_graph_s'), '.2f', 's')} | {fmt_num(ph.get('build_description_s'), '.2f', 's')} | "
                f"{fmt_num(ph.get('task_execution_wall_s'), '.2f', 's')} | {fmt_num(ph.get('clang_stat_cache_wall_s'), '.2f', 's')} | "
                f"{handoff_s} | {disc_s} | {xc} |"
            )

            if pure_med is not None and "spm_resolved_package_count" in pm and "total_target_count" in pm:
                reg_pure.append(float(pure_med))
                reg_spm.append(float(pm["spm_resolved_package_count"]))
                reg_tgts.append(float(pm["total_target_count"]))
                if "scheme_target_count" in wm:
                    reg_scheme_tgts.append(float(wm["scheme_target_count"]))

            rows_csv.append({
                "app": app,
                "status": status_s,
                "category": pm.get("category", ""),
                "container_kind": pm.get("container_kind", ""),
                "xcode_target_count": pm.get("xcode_target_count", ""),
                "local_spm_package_count": pm.get("local_spm_package_count", ""),
                "local_spm_target_count": pm.get("local_spm_target_count", ""),
                "total_target_count": pm.get("total_target_count", ""),
                "scheme_target_count": wm.get("scheme_target_count", ""),
                "spm_resolved_package_count": pm.get("spm_resolved_package_count", ""),
                "spm_binary_artifact_count": pm.get("spm_binary_artifact_count", ""),
                "swift_file_count": pm.get("swift_file_count", ""),
                "objc_file_count": pm.get("objc_file_count", ""),
                "c_cpp_file_count": pm.get("c_cpp_file_count", ""),
                "source_file_count": pm.get("source_file_count", ""),
                "noop_wall_median_s": s["noop_wall_s"]["median"],
                "noop_wall_min_s": s["noop_wall_s"]["min"],
                "noop_wall_max_s": s["noop_wall_s"]["max"],
                "pure_non_task_phases_median_s": pure_med if pure_med is not None else "",
                "noop_tasks_median": noop_tasks,
                "noop_task_sum_median_s": s["noop_task_sum_s"]["median"],
                "noop_non_task_overhead_median_s": s.get("noop_non_task_overhead_s", {}).get("median", ""),
                **ph,
                "handoff_path_median_s": hp if hp is not None else "",
                "handoff_env_median_s": he if he is not None else "",
                "handoff_tasks_median": s.get("handoff_task_count_median", ""),
                "discarded_contaminated_total": s.get("discarded_contaminated_total", 0),
                "idle_wait_total_s": s.get("idle_wait_total_s", ""),
                "direct_noop_median_s": (s["xcloom_direct_noop_s"]["median"] if s.get("xcloom_direct_noop_s") else ""),
            })
        if len(reg_pure) >= 4:
            rho_spm = _spearman_rho(reg_spm, reg_pure)
            rho_tgts = _spearman_rho(reg_tgts, reg_pure)
            rho_stgt = _spearman_rho(reg_scheme_tgts, reg_pure) if len(reg_scheme_tgts) == len(reg_pure) else None
            md.append(
                f"\nUnivariate Spearman rank correlation vs pure non-task phases (n={len(reg_pure)}): "
                f"SPM packages rho={fmt_num(rho_spm, '.3f')}, total targets rho={fmt_num(rho_tgts, '.3f')}, "
                f"scheme targets rho={fmt_num(rho_stgt, '.3f')}\n"
            )
        if rows_csv:
            with (rdir / "n1_noop.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=list(rows_csv[0].keys()))
                w.writeheader()
                w.writerows(rows_csv)
        md.append("")

    n2_path = rdir / "n2_worktree_ladder_results.json"
    if n2_path.exists():
        n2 = json.loads(n2_path.read_text(encoding="utf-8"))
        md.append("## N2: Cross-Worktree Strategy Ladder\n")
        for app, data in n2.get("apps", {}).items():
            s = data.get("summary", {})
            md.append(f"### {app}\n")
            md.append("| Strategy | Wall (med, range) | Cache hits / total | Tasks | SwiftCompile queries | DD MiB |")
            md.append("| --- | --- | --- | ---: | ---: | ---: |")
            for step in (
                "S1_separate_dd", "S2_shared_dd_alt", "S4_apfs_clone_dd",
                "S5_apple_cache", "S6_apple_sdk_prefix", "S7_apple_proj_prefix",
                "S8_full_prefix_shared", "S8_edit_in_wt1", "S8_edit_after_replay",
                "S1_edit_in_wt1", "S9_xcloom_direct", "S9b_xcloom_apple_actool",
            ):
                if step not in s:
                    continue
                e = s[step]
                hit_s = (
                    f"{fmt_num(e.get('cache_hits_median'), '.0f')}/{fmt_num(e.get('cacheable_total_median'), '.0f')}"
                    if "cache_hits_median" in e
                    else "-"
                )
                md.append(
                    f"| {step} | {fmt_rng(e.get('wall_s'))} | {hit_s} | "
                    f"{fmt_num(e.get('tasks_median'), '.0f')} | "
                    f"{fmt_num(e.get('swift_compile_queries_median'), '.0f')} | "
                    f"{fmt_num(e.get('dd_mib_median'), '.1f')} |"
                )
            s3 = s.get("S3_shared_dd_concurrent", {})
            md.append(
                f"\n`S3_shared_dd_concurrent`: failed {s3.get('failed_rounds', 0)}/{s3.get('rounds', 0)} rounds; "
                f"sample errors: `{s3.get('sample_errors', [])[:2]}`\n"
            )

    n3_path = rdir / "n3_concurrency_results.json"
    if n3_path.exists():
        n3 = json.loads(n3_path.read_text(encoding="utf-8"))
        md.append("## N3: Synchronous Burst Concurrency Scaling\n")
        for app, levels in n3.get("apps", {}).items():
            md.append(f"### {app}\n")
            if isinstance(levels, dict) and "error" in levels:
                md.append(f"ERROR: {levels['error']}\n")
                continue
            md.append("| N | xcodebuild p50 | xcodebuild p95 | xcodebuild burst builds/hr | xcodebuild fails | Optional Direct p50 | Direct burst builds/hr |")
            md.append("| ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
            for n_str, d in levels.items():
                xb = d.get("xcodebuild", {})
                xc = d.get("xcloom_direct")
                xc_p50 = fmt_num(xc.get("p50_median_s"), ".2f", "s") if isinstance(xc, dict) and "p50_median_s" in xc else ("err" if isinstance(xc, dict) and "error" in xc else "-")
                xc_tput = fmt_num(xc.get("throughput_builds_per_hr_median"), ".0f") if isinstance(xc, dict) and "throughput_builds_per_hr_median" in xc else "-"
                md.append(
                    f"| {n_str} | {fmt_num(xb.get('p50_median_s'), '.2f', 's')} | "
                    f"{fmt_num(xb.get('p95_median_s'), '.2f', 's')} | "
                    f"{fmt_num(xb.get('throughput_builds_per_hr_median'), '.0f')} | "
                    f"{xb.get('total_fails', 0)} | {xc_p50} | {xc_tput} |"
                )
            md.append("")

    n4_path = rdir / "n4_edit_to_pixel_results.json"
    if n4_path.exists():
        n4 = json.loads(n4_path.read_text(encoding="utf-8"))
        md.append("## N4: Edit-to-Launch Latency & ENABLE_DEBUG_DYLIB Link Negative Result\n")
        md.append("| App | ENABLE_DEBUG_DYLIB=NO (wall / SwiftCompile / Ld / pre-task) | ENABLE_DEBUG_DYLIB=YES (wall / SwiftCompile / Ld) | Ld delta | Wall delta | Sim install+launch | Optional Direct |")
        md.append("| --- | --- | --- | ---: | ---: | --- | --- |")
        for app, d in n4.get("apps", {}).items():
            m_no = d.get("modes", {}).get("debug_dylib_no", {}).get("summary", {})
            m_yes = d.get("modes", {}).get("debug_dylib_yes", {}).get("summary", {})
            delta = d.get("debug_dylib_delta", {})
            sim_s = (
                f"{fmt_rng(m_no.get('sim_install_s'))} + {fmt_rng(m_no.get('sim_launch_s'))}"
                if m_no.get("sim_install_s")
                else "-"
            )
            xc_obj = d.get("xcloom_direct")
            if isinstance(xc_obj, dict) and "summary" in xc_obj:
                xc_s = fmt_rng(xc_obj["summary"].get("wall_s"))
            elif isinstance(xc_obj, dict) and "error" in xc_obj:
                xc_s = "err"
            else:
                xc_s = "-"
            no_pre = m_no.get("pre_task_wall_s", {}).get("median")
            if no_pre is None:
                no_pre = m_no.get("non_task_overhead_s", {}).get("median")
            no_col = (
                f"{fmt_num(m_no.get('wall_s', {}).get('median'), '.2f', 's')} / "
                f"{fmt_num(m_no.get('swift_compile_s', {}).get('median'), '.2f', 's')} / "
                f"{fmt_num(m_no.get('ld_s', {}).get('median'), '.2f', 's')} ({fmt_num(m_no.get('ld_share_pct_median'), '.1f', '%')}) / "
                f"{fmt_num(no_pre, '.2f', 's')}"
            ) if m_no else "err"
            yes_col = (
                f"{fmt_num(m_yes.get('wall_s', {}).get('median'), '.2f', 's')} / "
                f"{fmt_num(m_yes.get('swift_compile_s', {}).get('median'), '.2f', 's')} / "
                f"{fmt_num(m_yes.get('ld_s', {}).get('median'), '.2f', 's')}"
            ) if m_yes else "err"
            ld_d = fmt_num(delta.get("ld_delta_ms"), "+.0f", " ms")
            wl_d = fmt_num(delta.get("wall_delta_ms"), "+.0f", " ms")
            md.append(f"| {app} | {no_col} | {yes_col} | {ld_d} | {wl_d} | {sim_s} | {xc_s} |")
        md.append("")

    n5_path = rdir / "n5_real_prs_results.json"
    if n5_path.exists():
        n5 = json.loads(n5_path.read_text(encoding="utf-8"))
        md.append("## N5: Real Merged Open-Source PR Replay\n")
        md.append("| PR | Category | Diff | xcodebuild apply (1st/med) / revert | xcodebuild+cache apply (1st/med) / revert | Mid-PR compile error | Optional Direct apply (1st/med) / revert |")
        md.append("| --- | --- | --- | --- | --- | --- | --- |")
        for pr_id, d in n5.get("prs", {}).items():
            if "error" in d:
                md.append(f"| {pr_id} | error | {d['error']} | - | - | - | - |")
                continue
            pr = d["pr"]
            modes = d.get("modes", {})

            def fmt_m(m: dict[str, Any] | None) -> str:
                if not m or "error" in m:
                    return "-"
                first_a = fmt_num(m.get("first_apply_wall_s"), ".2f", "s")
                med_a = fmt_num(m.get("apply_wall_s", {}).get("median"), ".2f", "s")
                rev_a = fmt_num(m.get("revert_wall_s", {}).get("median"), ".2f", "s")
                if first_a != "-":
                    return f"{first_a} / {med_a} | rev {rev_a}"
                return f"{med_a} / {rev_a}"

            m_def = modes.get("xcodebuild_default", {})
            m_cas = modes.get("xcodebuild_cached", {})
            m_xc = modes.get("xcloom_direct", {})
            brk = m_def.get("broken_compile_error")
            brk_xc = m_xc.get("broken_compile_error")
            brk_s = (
                f"{brk['wall_s']:.2f}s (rc={brk['rc']})"
                + (f" vs Direct {brk_xc['wall_s']:.2f}s" if brk_xc else "")
                if brk
                else "-"
            )
            md.append(
                f"| {pr['preset']}#{pr['pr_number']} | {pr['category']} | {d['changed_files_count']} files | "
                f"{fmt_m(m_def)} | {fmt_m(m_cas)} | {brk_s} | {fmt_m(m_xc)} |"
            )
        md.append("")

    n6_path = rdir / "n6_agent_workload_results.json"
    if n6_path.exists():
        n6 = json.loads(n6_path.read_text(encoding="utf-8"))
        md.append("## N6: Closed-Loop Multi-Agent Workload & Mac Saturation\n")
        host = n6.get("host", {})
        if host:
            md.append(
                f"Host: {host.get('cpu_brand', '?')} ({host.get('logical_cpus', '?')} cores, "
                f"{host.get('memory_gib', '?')} GiB), warmup={n6.get('warmup_s', 0)}s, "
                f"window={n6.get('window_s')}s, mean think={n6.get('think_s')}s, "
                f"fresh={n6.get('fresh_prob', 0.15)}, seed={n6.get('seed')}\n"
            )
        n6_rows_csv: list[dict[str, Any]] = []
        engine_order = (
            "xcodebuild_default",
            "xcodebuild_tuned",
            "xcodebuild_tuned_jobs",
            "xcloom_direct",
            "xcloom_direct_apple_actool",
            "xcodebuild",
        )
        for app, adata in n6.get("apps", {}).items():
            md.append(f"### {app}\n")
            md.append(
                "| Agents | Engine | Goodput (/hr) | Eff | Done (ok/tot) | p50 | p90 | p95 | "
                "Single / Multi / Fresh p50 | CPU med (P/E) | FP max | VM press | Little err | Saturation |"
            )
            md.append("| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | ---: | ---: | ---: | --- |")
            levels = adata.get("levels", {})
            for a_str in sorted(levels.keys(), key=lambda x: int(x)):
                eng_map = levels[a_str]
                seen_engs = [e for e in engine_order if e in eng_map] + [e for e in eng_map if e not in engine_order]
                for eng in seen_engs:
                    d = eng_map.get(eng)
                    if not isinstance(d, dict):
                        continue
                    if "error" in d:
                        md.append(f"| {a_str} | {eng} | - | - | error | - | - | - | - | - | - | - | - | {d['error']} |")
                        continue
                    tel = d.get("telemetry", {})
                    cpu = tel.get("cpu_used_pct", {})
                    p_cpu = tel.get("p_core_busy_pct", {})
                    e_cpu = tel.get("e_core_busy_pct", {})
                    load_m = tel.get("load_1m", {})
                    rss = tel.get("build_rss_mib", {})
                    fp = tel.get("build_phys_footprint_mib", {})
                    by_act = d.get("by_action_kind", {})
                    sat = d.get("saturation_classification", {})
                    ll = d.get("littles_law", {})
                    s_p50 = fmt_num(by_act.get("single_edit", {}).get("wall_s", {}).get("median"), ".2f", "s")
                    m_p50 = fmt_num(by_act.get("multi_edit", {}).get("wall_s", {}).get("median"), ".2f", "s")
                    f_p50 = fmt_num(by_act.get("fresh_worktree", {}).get("wall_s", {}).get("median"), ".2f", "s")
                    sat_s = ", ".join(sat.get("flags", [])) if sat.get("flags") else "none"
                    pe_s = (
                        f" ({fmt_num(p_cpu.get('median'), '.0f')}/{fmt_num(e_cpu.get('median'), '.0f')}%)"
                        if p_cpu.get("median") is not None
                        else ""
                    )
                    fp_val = fp.get("max") if fp.get("max") is not None else rss.get("max")
                    md.append(
                        f"| {a_str} | {eng} | {fmt_num(d.get('goodput_builds_per_hour'), '.1f')} | "
                        f"{fmt_num(d.get('scaling_efficiency'), '.2f')} | "
                        f"{d.get('ok_count', 0)}/{d.get('completed_total', 0)} | "
                        f"{fmt_num(d.get('p50_wall_s'), '.2f', 's')} | {fmt_num(d.get('p90_wall_s'), '.2f', 's')} | "
                        f"{fmt_num(d.get('p95_wall_s'), '.2f', 's')} | {s_p50} / {m_p50} / {f_p50} | "
                        f"{fmt_num(cpu.get('median'), '.1f', '%')}{pe_s} | {fmt_num(fp_val, '.0f', ' MiB')} | "
                        f"{fmt_num(tel.get('vm_pressure_level_max'), '.0f')} | "
                        f"{fmt_num(ll.get('error_pct'), '.1f', '%')} | {sat_s} |"
                    )
                    n6_rows_csv.append({
                        "app": app,
                        "agents": int(a_str),
                        "engine": eng,
                        "warmup_s": d.get("warmup_s", 0),
                        "window_s": d.get("window_s"),
                        "actual_elapsed_s": d.get("actual_elapsed_s"),
                        "completed_total": d.get("completed_total"),
                        "ok_count": d.get("ok_count"),
                        "fail_count": d.get("fail_count"),
                        "goodput_builds_per_hour": d.get("goodput_builds_per_hour"),
                        "offered_load_lambda_per_s": d.get("offered_load_lambda_per_s", ""),
                        "scaling_efficiency": d.get("scaling_efficiency", ""),
                        "littles_law_error_pct": ll.get("error_pct", ""),
                        "p50_wall_s": d.get("p50_wall_s"),
                        "p90_wall_s": d.get("p90_wall_s", ""),
                        "p95_wall_s": d.get("p95_wall_s"),
                        "max_wall_s": d.get("max_wall_s"),
                        "single_edit_count": by_act.get("single_edit", {}).get("count", 0),
                        "single_edit_p50_s": by_act.get("single_edit", {}).get("wall_s", {}).get("median", ""),
                        "multi_edit_count": by_act.get("multi_edit", {}).get("count", 0),
                        "multi_edit_p50_s": by_act.get("multi_edit", {}).get("wall_s", {}).get("median", ""),
                        "fresh_worktree_count": by_act.get("fresh_worktree", {}).get("count", 0),
                        "fresh_worktree_p50_s": by_act.get("fresh_worktree", {}).get("wall_s", {}).get("median", ""),
                        "cpu_used_pct_median": cpu.get("median", ""),
                        "cpu_used_pct_p95": cpu.get("p95", ""),
                        "p_core_busy_pct_median": p_cpu.get("median", ""),
                        "e_core_busy_pct_median": e_cpu.get("median", ""),
                        "load_1m_median": load_m.get("median", ""),
                        "load_1m_max": load_m.get("max", ""),
                        "build_rss_mib_max": rss.get("max", ""),
                        "build_phys_footprint_mib_max": fp.get("max", ""),
                        "swap_used_mib_max": tel.get("swap_used_mib_max", ""),
                        "swap_delta_mib_max": tel.get("swap_delta_mib_max", ""),
                        "swapouts_per_s_max": tel.get("swapouts_per_s_max", ""),
                        "vm_pressure_level_max": tel.get("vm_pressure_level_max", ""),
                        "host_compressed_mib_max": tel.get("host_compressed_mib_max", ""),
                        "active_builds_max": tel.get("active_builds_max", ""),
                        "saturated": sat.get("saturated", False),
                        "primary_wall": sat.get("primary_wall", "none"),
                        "saturation_flags": ";".join(sat.get("flags", [])),
                    })
            md.append("")
        if n6_rows_csv:
            with (rdir / "n6_agent_workload.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=list(n6_rows_csv[0].keys()))
                w.writeheader()
                w.writerows(n6_rows_csv)

    out_md = rdir / "SUMMARY.md"
    out_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"Wrote {out_md}")


if __name__ == "__main__":
    main()
