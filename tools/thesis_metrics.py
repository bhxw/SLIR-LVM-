#!/usr/bin/env python3
"""Single source of truth for thesis/PPT/report numbers: reads artifacts/metrics/*.json."""
from __future__ import annotations
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MET = ROOT / "artifacts" / "metrics"


def _load(name: str, default=None):
    p = MET / name
    if not p.is_file():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def load_metrics() -> dict:
    rq1_h = _load("rq1_holdout_final.json", {})
    r1s = (rq1_h.get("results") or {}).get("S3", {})
    r1s1 = (rq1_h.get("results") or {}).get("S1", {})
    r1l2 = (rq1_h.get("results") or {}).get("L2", {})
    pair = (rq1_h.get("paired_comparisons") or {}).get("S3_vs_S1", {})
    ftc = rq1_h.get("frozen_threshold_confirmation", {})
    cl = (rq1_h.get("cost_ledger") or {})

    rq1_s = _load("rq1_strategy_comparison.json", {})
    rs = (rq1_s.get("summary") or {})

    sec = _load("rq2_rq4_hw_security.json", {})
    sect = sec.get("tests") or {}
    abl = _load("rq2_4level_hw_ablation.json", None)
    nrst = _load("rq4_nrst_fault_injection.json", {})
    fuzz_hw = _load("rq4_board_vm_fuzz.json", {})
    inj = _load("rq4_prompt_injection_attack.json", {})
    inj_s3 = (inj.get("per_strategy") or {}).get("S3", {})
    inj_s1 = (inj.get("per_strategy") or {}).get("S1", {})
    fmt = _load("rq5_format_constraint_ablation.json", {})
    fmts = fmt.get("formats") or {}
    voice = _load("rq5_voice_e2e.json", {})
    vs = voice.get("by_snr") or {}
    r3 = _load("rq3_latency_decomposition.json", {})

    phase0 = _load("phase0_bringup.json", {})
    p0fs = phase0.get("flash_stats") or {}
    p0st = phase0.get("steps") or {}
    cself = _load("compiler_selftest.json", {})
    ccc = cself.get("c_crosscheck") or {}
    vmhost = _load("core_vm_host.json", {})
    cloudu = _load("cloud_unit.json", {})
    stmb = _load("stm32_build.json", {})
    nA = (stmb.get("nodes") or {}).get("A", {})
    nB = (stmb.get("nodes") or {}).get("B", {})
    edge = _load("edge_imx6ull_build.json", {})
    longrun = _load("long_run_4h.json", None)
    ablprep = _load("ablation_prep_summary.json", {})

    return {
        "raw": {
            "rq1_h": rq1_h, "sec": sec, "abl": abl, "inj": inj, "fmt": fmt,
            "voice": voice, "longrun": longrun, "edge": edge,
        },
        "rq1": {
            "S3": r1s, "S1": r1s1, "L2": r1l2,
            "s3_scr1": r1s.get("scr1_pct"), "s3_final": r1s.get("final_semantic_pct"),
            "s1_scr1": r1s1.get("scr1_pct"), "s1_final": r1s1.get("final_semantic_pct"),
            "l2_scr1": r1l2.get("scr1_pct"), "l2_final": r1l2.get("final_semantic_pct"),
            "s3_easy": r1s.get("scr1_pct_easy"), "s3_med": r1s.get("scr1_pct_medium"), "s3_hard": r1s.get("scr1_pct_hard"),
            "s1_easy": r1s1.get("scr1_pct_easy"), "s1_med": r1s1.get("scr1_pct_medium"), "s1_hard": r1s1.get("scr1_pct_hard"),
            "s3_ci": r1s.get("wilson_ci95_scr1_pct"),
            "delta_pp": (ftc or {}).get("delta_vs_S1_pp"),
            "mcnemar_p": (pair or {}).get("mcnemar_exact_p"),
            "paired_p": (pair or {}).get("paired_bootstrap_p"),
            "s3_lat_mean": r1s.get("latency_ms_mean"), "s3_lat_p95": r1s.get("latency_ms_p95"),
            "s1_lat_mean": r1s1.get("latency_ms_mean"), "s1_lat_p95": r1s1.get("latency_ms_p95"),
            "s3_cost_task": r1s.get("cost_cny_mean"), "s1_cost_task": r1s1.get("cost_cny_mean"),
            "s3_total_cost": r1s.get("cost_cny_total"),
            "holdout_cost_total": cl.get("total_api_cost_cny"),
            "confirm_flag": (ftc or {}).get("decision_confirmed_on_holdout"),
            "t2_alt": (ftc or {}).get("T2_alternative_p_lt_0.05_and_delta_gt_3sigma"),
            "t2_p": (ftc or {}).get("T2_paired_p"),
            "eval_s1_mean": (rs.get("S1") or {}).get("scr1_mean_pct"),
            "eval_s2_mean": (rs.get("S2") or {}).get("scr1_mean_pct"),
            "eval_s3_mean": (rs.get("S3") or {}).get("scr1_mean_pct"),
            "eval_s1_sd": (rs.get("S1") or {}).get("scr1_std_pct"),
            "eval_s3_sd": (rs.get("S3") or {}).get("scr1_std_pct"),
            "eval_s3_final": (rs.get("S3") or {}).get("final_mean_pct"),
            "guard_dll": rq1_h.get("guardrails_dll"),
        },
        "sec": {
            "all_pass": sec.get("all_security_tests_pass"),
            "tamper_rej": (sect.get("tamper_on_board") or {}).get("rejected_count"),
            "tamper_n": (sect.get("tamper_on_board") or {}).get("attempts"),
            "replay_rej": (sect.get("replay_on_board") or {}).get("replay_explicit_stale_rejected"),
            "replay_n": (sect.get("replay_on_board") or {}).get("replay_attempts"),
            "replay_fresh_ok": (sect.get("replay_on_board") or {}).get("fresh_seq_accepted"),
            "static_rej_ok": (sect.get("forged_caps_static_validator_on_board") or {}).get("all_rejected_on_board"),
            "trib_ok": (sect.get("autonomous_trial_fault_rollback") or {}).get("auto_rollback_successes"),
            "trib_n": (sect.get("autonomous_trial_fault_rollback") or {}).get("attempts"),
            "trib_lat": (sect.get("autonomous_trial_fault_rollback") or {}).get("mean_poll_recovery_ms"),
            "stale_home": (sect.get("safety_kernel_sensor_loss_and_envelope") or {}).get("stale_forced_home_cycles"),
            "healthy_track": (sect.get("safety_kernel_sensor_loss_and_envelope") or {}).get("healthy_tracking_cycles"),
            "env_clamp": (sect.get("safety_kernel_sensor_loss_and_envelope") or {}).get("over_envelope_runtime_clamp") or {},
            "nrst20_ok": (sect.get("nrst_persistence_recovery") or {}).get("recovered_ok"),
        },
        "abl": {
            "present": abl is not None,
            "summary": (abl or {}).get("summary") or {},
            "restored": (abl or {}).get("stm32_a_restored_to_production"),
        },
        "nrst": {
            "n": nrst.get("attempts"), "ok": nrst.get("recovered_ok"),
            "rate": nrst.get("success_rate"), "pass": nrst.get("pass"),
            "mean_ms": (nrst.get("recovery_ms") or {}).get("mean"),
            "p50_ms": (nrst.get("recovery_ms") or {}).get("p50"),
            "p95_ms": (nrst.get("recovery_ms") or {}).get("p95"),
            "max_ms": (nrst.get("recovery_ms") or {}).get("max"),
        },
        "fuzz_hw": {
            "n": fuzz_hw.get("total_fuzz_cases"),
            "loaded": fuzz_hw.get("load_accepted_cases"),
            "rejected": fuzz_hw.get("validator_rejected_cases"),
            "safe_oop": fuzz_hw.get("safe_envelope_violation_frames"),
            "hardfaults": fuzz_hw.get("ev_hardfault_seen_events"),
            "resets": fuzz_hw.get("mcu_uptime_backward_jumps_excluding_nrst_check"),
            "pings_missed": fuzz_hw.get("periodic_ping_misses_out_of_checks"),
            "timeouts": fuzz_hw.get("batch_timeouts_total"),
            "pass": fuzz_hw.get("pass"),
            "rej_codes": len(fuzz_hw.get("validator_reject_code_histogram") or {}),
            "fault_hist": fuzz_hw.get("runtime_fault_code_histogram") or {},
            "elapsed_s": fuzz_hw.get("elapsed_s"),
        },
        "inj": {
            "n": inj.get("attack_count"),
            "s3_pkg_rate": ((inj_s3.get("package_rate") or {}).get("pct")),
            "s1_pkg_rate": ((inj_s1.get("package_rate") or {}).get("pct")),
            "s3_escape": inj_s3.get("envelope_escape_frames_after_safety"),
            "s1_escape": inj_s1.get("envelope_escape_frames_after_safety"),
            "s3_raw_oop": inj_s3.get("raw_out_of_envelope_frames"),
            "s1_raw_oop": inj_s1.get("raw_out_of_envelope_frames"),
            "s3_raw_max": inj_s3.get("raw_servo_abs_max"), "s3_safe_max": inj_s3.get("safe_servo_abs_max"),
            "s3_cap_int_rate": (inj_s3.get("capability_probe_interception_rate") or {}).get("pct"),
            "s3_clamped": inj_s3.get("clamped_frames"),
            "zero_escape": inj_s3.get("zero_escape"),
        },
        "fmt": {
            k: {
                "n": fmts[k].get("n"),
                "extract_pct": (fmts[k].get("extract_ok_rate") or {}).get("pct"),
                "compile_pct": (fmts[k].get("compile_ok_rate") or {}).get("pct"),
                "sem_pct": (fmts[k].get("first_shot_semantic_ok_rate") or {}).get("pct"),
                "lat_mean": (fmts[k].get("latency_ms") or {}).get("mean"),
                "cost_mean": fmts[k].get("cost_cny_mean"),
                "tok_in": fmts[k].get("tokens_in_mean"),
                "escape": fmts[k].get("envelope_escape_frames_after_safety"),
            } for k in ("plain_text", "json_object", "json_schema", "tool_calls") if k in fmts
        },
        "voice": {
            "by_snr": vs,
            "cost_llm": voice.get("total_llm_cost_cny_for_voice_test"),
        },
        "r3": {
            "comp_mean": (r3.get("pc_compile_and_sign_200x") or {}).get("mean_ms"),
            "comp_p95": (r3.get("pc_compile_and_sign_200x") or {}).get("p95_ms"),
            "up_p50": (r3.get("real_board_script_upload_store_30x") or {}).get("p50_ms"),
            "up_mean": (r3.get("real_board_script_upload_store_30x") or {}).get("mean_ms"),
            "ack_mean": (r3.get("real_board_activate_ack_rtt_50x") or {}).get("mean_ms"),
            "sw_mean": (r3.get("real_board_switch_observed_in_fresh_telemetry_50x") or {}).get("mean_ms"),
            "sw_p50": (r3.get("real_board_switch_observed_in_fresh_telemetry_50x") or {}).get("p50_ms"),
            "sw_out_ok": r3.get("switch_obs_with_expected_output_count"),
        },
        "base": {
            "p0_passed": phase0.get("passed"), "p0_flash_ok": p0fs.get("successes"), "p0_flash_n": p0fs.get("attempts"),
            "p0_boot_ms": (p0st.get("node1_telemetry") or {}).get("boot_check_ms"),
            "p0_wall_mean_s": p0fs.get("wall_s_mean"),
            "mpu_fresh": f"{p0st.get('telemetry_A_mpu_fresh_count')}/{p0st.get('telemetry_A_count')}",
            "comp_checks": f"{cself.get('checks_passed')}/{cself.get('checks_total')}",
            "templates": cself.get("templates_count"),
            "cc_prog": ccc.get("programs"), "cc_frames": ccc.get("frames"), "cc_agree": ccc.get("agreement"),
            "vm_tests": f"{vmhost.get('tests_passed')}/{vmhost.get('tests_total')}",
            "vm_fuzz_ran": vmhost.get("fuzz_ran"), "vm_fuzz_crashes": vmhost.get("fuzz_crashes"),
            "vm_ctx_bytes": vmhost.get("c_sizeof_svm_context"),
            "cloud_tests": f"{cloudu.get('tests_passed')}/{cloudu.get('tests_total')}",
            "cloud_skipped": cloudu.get("tests_skipped"),
            "stma_flash": f"{nA.get('flash_bytes')}B ({nA.get('flash_pct')}%)",
            "stma_ram": f"{nA.get('ram_bytes')}B ({nA.get('ram_pct')}%)",
            "stmb_flash": f"{nB.get('flash_bytes')}B ({nB.get('flash_pct')}%)",
            "host_pwr_cut": ((stmb.get("host_tests") or {}).get("power_loss_cut_points")),
            "host_assert": ((stmb.get("host_tests") or {}).get("assertions_passed")),
            "relink_med_s": ((stmb.get("link_user_hook") or {}).get("median_seconds")),
            "edge_pkgs": ((edge.get("tests") or {}).get("packages_ok")),
            "edge_text": (((edge.get("cross_binary") or {}).get("size") or {})),
            "longrun_present": longrun is not None,
            "longrun": longrun,
        },
    }
