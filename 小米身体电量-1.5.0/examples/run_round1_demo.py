#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端演示 personal agent 学习闭环（Round-2，纯标准库、确定性、零网络、零墙钟、零真实用户数据）。

数据口径（诚实声明）：
- 底稿：本仓库 examples/sample_raw.json（14 晚样例），从中只取原始序列结构与 derived 常量；
- 扩展：在 sample_last 之后按固定随机种子（seed=42）与显式分段物理制度（schedule）合成睡眠、RHR、HRV、
  压力、心率序列（小米）/活动摘要（华为），以及模拟的“人”的晨起主观精力分 readiness（1-10 分）。
- readiness 是合成公式生成的模拟分，不是真人打分，仅用于演示与核对闭环逻辑，不构成生理有效性证据。

流程（与 docs/个人化标定指南.md §6.2、§6.4–6.6、§7.3 决策表编号逐条对应）：
  INIT-01 引导标定上线（off=26） -> C1 代理-only 晋级被 promote 拒绝并归档（off=40，P-02）
  -> 周候选外部盲测 shadow：未过 runner 门禁归档（P-03）/ 擦边过 runner 但未过 agent 双外部线归档（P-04）
  -> 首个过 runner + 双外部门的候选无豁免晋级（P-01） -> 14 天高压基线冻结保持（F-01 / D-01）
  -> 冻结后连续 2 个 14 天窗口触发 R-03 -> CLI 正式回滚生成新单调版本并恢复原参数值、验证曲线恢复。
  同时实跑跨设备/扁平 dict 拒绝注入、audit 硬边界输出与重算范围验证。

运行：
  python3 examples/run_round1_demo.py                     # 写入本仓库 examples/round1_demo/
  python3 examples/run_round1_demo.py --out-dir /tmp/demo # 写入指定目录
"""
import argparse
import contextlib
import copy
import datetime
import hashlib
import io
import json
import math
import random
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import personal_agent_runner as R  # noqa: E402

MOD = R.MOD
IS_MI = bool(MOD.PARAM_SUPPORTS_HRV)
KIND = "xiaomi" if IS_MI else "huawei"

DEMO_SCHEMA_VERSION = "1.0.0"
GUIDE_VERSION = "1.5.0-round2.1"
SEED = 42
AGE = 16
WINDOW_DAYS = 28
BOOT_OFF = 26
C1_OFF = 40
WEEKLY_OFFS = [62, 69, 76, 83, 90, 97, 104, 111]
HORIZON_DAYS = 21
MIN_DAYS = 14
MIN_IMPROVE = 0.3
# Agent 预注册的双外部指标晋级线（严于 runner 默认的“二选一”外部线）：concordance 与 Spearman 同时达标
POLICY_CD_MIN = 0.02
POLICY_SD_MIN = 0.03

# 固定物理制度偏移：o_f 为冻结段首个偏移日（共 14 天 o_f..o_f+13），o_post = o_f+14 为冻结后新制度起点
EXPECTED_O_F = {"xiaomi": 119, "huawei": 91}
FREEZE_OV = {"stress_mu0": 84.0, "stress_score_slope": 0.0, "score_mu0": 74.0}
# 冻结后物理制度常量（仅改变合成生理输入参数 h_base/score_mu0/score_h_slope/rhr_mean 等，不改 readiness 公式，也不改模型代码）：
# 小米段：h_base 6.2（偏短睡眠基线）、score_mu0 64、score_h_slope 12.0、rhr_mean 54.0；
# 华为段：h_base 8.2、score_mu0 76、score_h_slope 4.5、rhr_mean 60.0（静息心率中枢抬升）。
POST_OV = {
    "xiaomi": {"h_base": 6.2, "score_mu0": 64, "score_h_slope": 12.0, "rhr_mean": 54.0,
               "stress_mu0": 33.0, "stress_score_slope": -0.25},
    "huawei": {"h_base": 8.2, "score_mu0": 76, "score_h_slope": 4.5, "rhr_mean": 60.0,
               "stress_mu0": 33.0, "stress_score_slope": -0.25},
}


def build_world(sample, total_days, seed, schedule):
    """从 sample 的结构出发做确定性合成扩展。

    i 为从 sample_last 起算的 0 基天数：i=0 对应日期偏移 off=1（sample_last+1 天）；
    schedule 为 [(i_start, overrides), ...]，i>=i_start 时应用 overrides（写入 cur）。
    所有随机数均来自同一个 random.Random(seed) 实例、严格固定调用顺序。
    """
    default_p = dict(
        h_base=7.15, h_amp=0.72, score_mu0=75.0, score_h_slope=4.5, score_z_slope=4.0, score_noise=1.5,
        rhr_mean=54.0, rhr_z_slope=-1.5, hrv_mean=48.0, hrv_z_slope=4.0,
        stress_mu0=33.0, stress_score_slope=-0.25, read_noise=0.7, r_w_z=1.35, r_w_sc=0.12,
    )
    sched = sorted(schedule, key=lambda x: x[0])
    cur = dict(default_p)
    rng = random.Random(seed)
    s_dt = datetime.date.fromisoformat(max(sample["sleep"]))
    sleep, rhr, ahr, hrv, stress_daily = {}, {}, {}, {}, {}
    stress_series, hr_series, activity = {}, {}, {}
    readiness = {}
    for i in range(total_days):
        for st, ov in sched:
            if i >= st:
                cur.update(ov)
        d = s_dt + datetime.timedelta(days=i + 1)
        ds = d.isoformat()
        h = cur["h_base"] + cur["h_amp"] * math.sin(i * 0.73) + rng.uniform(-0.35, 0.35)
        h = max(5.8, min(8.7, h))
        dur = int(round(h * 60))
        wake_min = 420 + (i % 9)
        bed_min = wake_min - dur
        bs = datetime.datetime.combine(d, datetime.time(0, 0)) + datetime.timedelta(minutes=bed_min)
        we = datetime.datetime.combine(d, datetime.time(0, 0)) + datetime.timedelta(minutes=wake_min)
        deep = int(dur * 0.20)
        rem = int(dur * 0.23)
        awake = int(dur * 0.05)
        light = dur - deep - rem - awake
        z = rng.gauss(0, 1.0)
        score_mu = cur["score_mu0"] + cur["score_h_slope"] * (h - 7.15) + cur["score_z_slope"] * z + rng.gauss(0, cur["score_noise"])
        score = int(max(48, min(95, round(score_mu))))
        rec = {
            "main_min": float(dur), "period_min": float(dur + awake),
            "deep_min": float(deep), "light_min": float(light), "rem_min": float(rem), "awake_min": float(awake),
            "eff": round(100 * dur / (dur + awake), 1),
            "sleep_start": bs.isoformat(timespec="seconds"), "sleep_end": we.isoformat(timespec="seconds"),
            "finish_iso": we.isoformat(timespec="seconds"), "score": score, "stage_source": "summary",
        }
        if IS_MI:
            rec["real_stages"] = [
                [0.0, round(deep * 0.4, 1), "light"],
                [round(deep * 0.4, 1), round(deep * 0.4 + deep, 1), "deep"],
                [round(deep * 0.4 + deep, 1), round(dur - awake, 1), "light"],
                [round(dur - awake, 1), float(dur), "rem"],
            ]
        sleep[ds] = rec
        rhr_d = cur["rhr_mean"] + cur["rhr_z_slope"] * z + rng.uniform(-0.8, 0.8)
        rhr[ds] = round(rhr_d, 1)
        if IS_MI:
            hrv[ds] = {"avg": round(cur["hrv_mean"] + cur["hrv_z_slope"] * z + rng.gauss(0, 1.4), 1)}
        ahr[ds] = {"min": int(round(rhr_d - 5)), "max": int(112 + (i % 4) * 3), "avg": None}
        sv = cur["stress_mu0"] + cur["stress_score_slope"] * (score - 75) + rng.uniform(-4.5, 4.5)
        stress_daily[ds] = {"avg": round(sv, 1)} if IS_MI else {"avg": round(sv, 1), "n": 26}
        if IS_MI:
            stress_series[ds] = [
                [(datetime.datetime.combine(d, datetime.time(8, 0)) + datetime.timedelta(minutes=120 * k)).isoformat(timespec="seconds"),
                 round(sv + 5 * math.sin(k * 1.3 + i), 1)]
                for k in range(8)
            ]
            pts = []
            for k in range(64):
                base_hr = rhr_d + 6 if k < 12 or k > 54 else (rhr_d + 16 if not (24 <= k < 32 and i % 4 == 0) else 108)
                pts.append([(datetime.datetime.combine(d, datetime.time(0, 0)) + datetime.timedelta(minutes=15 * k)).isoformat(timespec="seconds"),
                            round(base_hr + rng.uniform(-2, 2), 1)])
            hr_series[ds] = pts
        else:
            activity[ds] = {"mvpa_min": float(25 + (i * 7) % 30), "walk_min": float(20 + (i * 5) % 20),
                            "run_min": 0.0, "cycle_min": 0.0, "fitness_min": 0.0, "hr_zone_min": 0.0}
        rv = round(5.4 + 1.8 * (h - 7.15) + cur["r_w_z"] * z + cur["r_w_sc"] * (score_mu - 75.0) + rng.gauss(0, cur["read_noise"]))
        rv = int(max(1, min(10, rv)))
        readiness[ds] = {
            "score": rv,
            "wake_at": we.isoformat(timespec="seconds"),
            "recorded_at": (we + datetime.timedelta(seconds=120 + (i % 5) * 60)).isoformat(timespec="seconds"),
        }

    end_ds = (s_dt + datetime.timedelta(days=total_days)).isoformat()
    derived = dict(sample.get("derived") or {})
    derived["data_through"] = end_ds
    for k in ("rhr_median", "hrv_baseline", "hr_max"):
        derived.pop(k, None)
    full = copy.deepcopy(sample)
    for k, dct in [("sleep", sleep), ("rhr", rhr), ("ahr", ahr), ("hrv", hrv), ("stress_daily", stress_daily),
                   ("stress_series", stress_series), ("hr_series", hr_series)]:
        m = dict(sample.get(k) or {})
        m.update(dct)
        full[k] = m
    if IS_MI:
        full.pop("activity", None)
    else:
        m = dict(sample.get("activity") or {})
        m.update(activity)
        full["activity"] = m
        full["hrv"] = {}
    full["derived"] = derived
    full["now"] = end_ds + "T23:59:00"
    return full, readiness


def param_values(ps):
    return {k: ps["params"][k]["value"] for k in sorted(ps["params"])}


def param_diffs(ps_old, ps_new):
    a, b = param_values(ps_old), param_values(ps_new)
    out = []
    for k in sorted(set(a) | set(b)):
        if a.get(k) != b.get(k):
            d = None
            if isinstance(a.get(k), (int, float)) and isinstance(b.get(k), (int, float)):
                d = round(b[k] - a[k], 6)
            out.append({"param": k, "old_value": a.get(k), "new_value": b.get(k), "delta": d,
                        "old_status": (ps_old.get("params", {}).get(k) or {}).get("status"),
                        "new_status": (ps_new.get("params", {}).get(k) or {}).get("status")})
    return out


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_demo(out_dir=None, verbose=True):
    out_dir = Path(out_dir) if out_dir is not None else (HERE / "round1_demo")
    # 清理旧演示产物，保证重跑不留孤儿文件（仅限本演示目录或已含本演示 manifest 的目录）
    marker = out_dir / ".round1_demo_workdir"
    if out_dir.exists():
        safe_clear = out_dir.name == "round1_demo" or (out_dir / "manifest.json").exists() or marker.exists() or not any(out_dir.iterdir())
        if not safe_clear:
            raise ValueError("--out-dir 非空且不是本演示产物目录，拒绝清空以免误删用户文件：%s" % out_dir)
        for child in out_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)
    marker.write_text("round1_demo workdir\n", encoding="utf-8")
    reg_dir = out_dir / "_work_registry"  # 临时工作版本库；流程结束后删除，只保留可核查的导出 envelope 与 run_record
    tmp_dir = out_dir / "_work_files"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    other_reg_dir = out_dir / "_work_registry_device_b"

    sample_path = HERE / "sample_raw.json"
    sample_raw = R.load_json(sample_path)
    sample_last = max(sample_raw["sleep"])
    s_dt = datetime.date.fromisoformat(sample_last)

    def D(off):
        return (s_dt + datetime.timedelta(days=off)).isoformat()

    DEVICE_A = "demo-%s-watch-001" % KIND
    DEVICE_B = "demo-%s-watch-002" % KIND
    o_f_expected = EXPECTED_O_F[KIND]
    o_post_expected = o_f_expected + 14
    schedule = [(o_f_expected - 1, FREEZE_OV), (o_post_expected - 1, POST_OV[KIND])]
    total_days = o_post_expected + 32
    full_raw, readiness_full = build_world(sample_raw, total_days, SEED, schedule)
    work_full = R.merge_history(full_raw)

    # 供 CLI 命令复用的固定输入文件（JSON 内绝不出现临时目录绝对路径）
    full_raw_path = out_dir / "synthetic_full_raw.json"
    R.atomic_write_json(full_raw_path, full_raw, exclusive=False)
    readiness_path = out_dir / "blind_readiness.json"
    R.atomic_write_json(readiness_path, readiness_full, exclusive=False)

    steps = []
    decisions = []
    reports_index = {}
    cli_log = []

    def clean_text(txt):
        if not txt:
            return ""
        s = str(txt)
        for p in (str(out_dir.resolve()), str(out_dir), str(reg_dir.resolve()), str(reg_dir),
                  str(tmp_dir.resolve()), str(tmp_dir), str(ROOT.resolve())):
            s = s.replace(p, "<DEMO_DIR>")
        return s.strip()

    def run_cli(label, argv):
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = R.main(argv)
        so, se = out_buf.getvalue(), err_buf.getvalue()
        body = json.loads(so) if so.strip() and rc == 0 else None
        entry = {"label": label, "returncode": rc}
        if rc != 0:
            entry["stderr_summary"] = clean_text(se)[:600]
        steps.append({"type": "cli_call", "label": label, "returncode": rc})
        cli_log.append({"label": label, "returncode": rc,
                        "command_display": _display_cmd(argv, reg_dir, tmp_dir, out_dir)})
        return rc, body, clean_text(se)

    def _display_cmd(argv, _reg_dir, _tmp_dir, _out_dir):
        disp = ["python3", "examples/personal_agent_runner.py", str(argv[0])]
        i = 1
        while i < len(argv):
            a = str(argv[i])
            if a in ("--registry", "--report", "--out", "--readiness", "--input", "--params", "--previous", "--context-json") and i + 1 < len(argv):
                val = str(argv[i + 1])
                pval = Path(val)
                if pval == _reg_dir or str(pval).startswith(str(_reg_dir) + "/"):
                    shown = "<registry>"
                elif pval.parent == _out_dir:
                    shown = pval.name
                elif pval.parent == _tmp_dir:
                    shown = "<work>/" + pval.name
                elif pval.resolve() == sample_path.resolve():
                    shown = "examples/sample_raw.json"
                else:
                    shown = pval.name
                disp.extend([a, shown])
                i += 2
                continue
            disp.append(a)
            i += 1
        return " ".join(disp)

    def save_report(fname, obj):
        p = out_dir / fname
        R.atomic_write_json(p, obj, exclusive=False)
        reports_index[fname] = sha256_file(p)
        return "examples/round1_demo/" + fname

    def rel_logical_file_key(p):
        return str(Path(p).name)

    # ---- 阶段 0：审计样例原始 14 晚 + 全流程硬边界检查 ----
    rc, aud_sample, err = run_cli("audit_sample_only", [
        "audit", "--input", str(sample_path), "--now", sample_last + "T23:59:00", "--summary", "--pretty",
    ])
    assert rc == 0, err
    # run_cli 捕获了 stderr 文本；单独再抓一次 --summary 文本用于落盘核对
    err_summary_buf = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_summary_buf):
        rc_sum = R.main(["audit", "--input", str(sample_path), "--now", sample_last + "T23:59:00", "--summary"])
    assert rc_sum == 0
    sample_summary_text = err_summary_buf.getvalue()
    assert "valid_sleep_nights_3_to_16h" in sample_summary_text and "device_score_nights" in sample_summary_text
    assert "b = 50.0" in sample_summary_text
    (out_dir / "audit_summary_sample.txt").write_text(sample_summary_text, encoding="utf-8")
    save_report("audit_sample_only.json", aud_sample)
    sc_s = aud_sample["active_switch_replay_scope"]
    assert sc_s["replay_sleep_date_count"] == len(sample_raw["sleep"])
    assert sc_s["max_replay_sleep_dates"] == 28 and sc_s["initial_battery_b"] == 50.0

    # ---- 阶段 1：INIT-01 引导标定成为首个 active（off=26） ----
    cut_boot = D(BOOT_OFF)
    rc, boot_env, err = run_cli("calibrate_boot_off26", [
        "calibrate", "--input", str(full_raw_path), "--registry", str(reg_dir), "--device-id", DEVICE_A,
        "--age", str(AGE), "--window-days", str(WINDOW_DAYS), "--end-date", cut_boot, "--note", "bootstrap_off26",
    ])
    assert rc == 0, err
    assert boot_env["device_id"] == DEVICE_A
    assert not boot_env["quality"]["cold_start"] and not boot_env["quality"]["baseline_frozen"]
    policy_boot, policy_boot_reason = R._policy_decide(boot_env, None)
    with R.registry_lock(str(reg_dir)):
        reg = R.Registry(str(reg_dir), device_id=DEVICE_A)
        boot_active = reg.get(int(boot_env["version"]))
        reg.set_active(int(boot_active["version"]))
    active_v_boot = int(boot_active["version"])
    R.atomic_write_json(out_dir / "initial_active_params.json", boot_active, exclusive=False)
    assert policy_boot_reason.startswith("adopt_") and policy_boot is not None
    decisions.append({
        "step": 1, "phase": "bootstrap", "category": "init", "rule_id": "INIT-01",
        "matched_rules": ["INIT-01"], "guide_ref": "§6.2 初始无 active 分支；§6.4 _policy_decide 初始分支",
        "decision_time": cut_boot + "T21:00:00", "decision_info_cutoff": cut_boot, "calibrated_cutoff": cut_boot,
        "action": "set_initial_active", "subject": {"registry_version": active_v_boot, "candidate_version": int(boot_env["version"])},
        "active_before_version": None, "active_after_version": active_v_boot, "active_changed": True,
        "basis": {
            "cold_start": boot_env["quality"]["cold_start"], "baseline_frozen": boot_env["quality"]["baseline_frozen"],
            "clean_sleep_nights": boot_env["quality"]["clean_sleep_nights"],
            "window_valid_sleep_nights": boot_env["quality"]["valid_sleep_nights"],
            "policy_decision_reason": policy_boot_reason,
            "thresholds": {"non_cold_non_frozen": True, "init_policy_adopt_prefix": "adopt_"},
            "conditions": {"non_cold": not boot_env["quality"]["cold_start"],
                           "non_frozen": not boot_env["quality"]["baseline_frozen"],
                           "policy_adopts": policy_boot_reason.startswith("adopt_")},
        },
    })

    # ---- 阶段 2：C1（off=40）无盲测 proxy-only shadow -> promote 拒绝 -> 归档 ----
    cut_c1 = D(C1_OFF)
    rc, c1_env, err = run_cli("calibrate_c1_off40", [
        "calibrate", "--input", str(full_raw_path), "--registry", str(reg_dir), "--device-id", DEVICE_A,
        "--age", str(AGE), "--window-days", str(WINDOW_DAYS), "--end-date", cut_c1, "--note", "C1_no_readiness",
    ])
    assert rc == 0, err
    c1_v = int(c1_env["version"])
    c1_report_name = "shadow_c1_off40_proxy.json"
    rc, c1_sh, err = run_cli("shadow_eval_c1_no_readiness", [
        "shadow-eval", "--input", str(full_raw_path), "--registry", str(reg_dir), "--device-id", DEVICE_A,
        "--candidate-version", str(c1_v), "--horizon-days", str(HORIZON_DAYS), "--min-days", str(MIN_DAYS),
        "--min-improve", str(MIN_IMPROVE), "--criterion", "auto", "--out", str(out_dir / c1_report_name),
    ])
    assert rc == 0, err
    save_report(c1_report_name, c1_sh)
    assert c1_sh["proxy_only"] is True and c1_sh["criterion"] == "proxy"
    assert "readiness_channel" not in c1_sh
    c1_cut_actual = c1_sh["cutoff_exclusive"]
    assert max(c1_env["window"]["end"], boot_active["window"]["end"]) == c1_cut_actual
    c1_rc_prom, c1_prom_body, c1_prom_err = run_cli("promote_c1_no_waiver_expected_reject", [
        "promote", "--registry", str(reg_dir), "--device-id", DEVICE_A,
        "--candidate-version", str(c1_v), "--report", str(out_dir / c1_report_name),
    ])
    assert c1_rc_prom == 3 and "proxy_only" in c1_prom_err
    assert R.Registry(str(reg_dir), device_id=DEVICE_A).active()["version"] == active_v_boot
    # 额外记录：即使试图用 --allow-proxy-promotion 豁免，C1 是否过门禁（两平台真实结果不同，仅作客观信息记录，不执行豁免晋级）
    matched_c1 = ["P-02"] + (["P-03"] if not c1_sh["quality_gates_passed"] else [])
    decisions.append({
        "step": 2, "phase": "shadow_without_blind_readiness", "category": "archive", "rule_id": "P-02",
        "matched_rules": matched_c1, "guide_ref": "§6.5 proxy_only 晋级豁免规则；§6.2 候选未过验证保持旧 active",
        "decision_time": D(C1_OFF + 21) + "T21:00:00", "decision_info_cutoff": c1_sh["test_end"], "calibrated_cutoff": cut_c1,
        "action": "archive_candidate_keep_active", "subject": {"candidate_version": c1_v, "report_file": c1_report_name, "report_sha256": reports_index[c1_report_name]},
        "active_before_version": active_v_boot, "active_after_version": active_v_boot, "active_changed": False,
        "basis": {
            "proxy_only": c1_sh["proxy_only"], "quality_gates_passed": c1_sh["quality_gates_passed"],
            "criterion": c1_sh["criterion"], "allow_proxy_promotion_used": False,
            "promote_cli_returncode": c1_rc_prom, "promote_cli_stderr": c1_prom_err,
            "thresholds": {"promote_requires_quality_gates_passed": True, "promote_without_waiver_requires_proxy_only_false": True},
            "conditions": {"proxy_only_blocked_without_waiver": c1_sh["proxy_only"] and c1_rc_prom == 3,
                           "active_kept_unchanged": True},
            "post_mae_vs_active_note": "C1 代理 post_mae 接近 active 不代表接近人的真实精力（obs_default 非生理真值）；未收集盲测分时一律不因代理擦边而晋级。",
            "param_diffs_vs_active": param_diffs(boot_active, c1_env),
        },
    })

    # ---- 阶段 3：L1 策略 walk-forward 验证（在 C1 决策信息截止点，输入严格截断） ----
    wf_cut = c1_sh["test_end"]
    wf_hist_path = tmp_dir / ("history_to_%s.json" % wf_cut)
    R.atomic_write_json(wf_hist_path, R.slice_raw(work_full, wf_cut), exclusive=False)
    wf_name = "walkforward_to_%s.json" % wf_cut
    rc, wf_rep, err = run_cli("walk_forward_policy_validation", [
        "walk-forward", "--input", str(wf_hist_path), "--registry", str(reg_dir), "--device-id", DEVICE_A,
        "--age", str(AGE), "--folds", "4", "--step-days", "7", "--horizon-days", "7", "--min-days", "10",
        "--min-improve", "0.3", "--require-external-readiness", "--readiness", str(readiness_path),
        "--out", str(out_dir / wf_name),
    ])
    assert rc == 0, err
    save_report(wf_name, wf_rep)
    for f in wf_rep["folds"]:
        if not f.get("skipped") and f.get("scored_dates"):
            assert all(f["train_end"] < d <= f["test_end"] for d in f["scored_dates"])

    # ---- 阶段 4：每周外部盲测 shadow 评估 -> P-03/P-04 归档或 P-01 无豁免晋级 ----
    weekly_summaries = []
    prom_info = None
    for step_idx, off in enumerate(WEEKLY_OFFS, start=3):
        cut = D(off)
        assert cut <= D(o_f_expected - 1), "周候选截止不得进入冻结制度段"
        rc, cand, err = run_cli("calibrate_weekly_off%d" % off, [
            "calibrate", "--input", str(full_raw_path), "--registry", str(reg_dir), "--device-id", DEVICE_A,
            "--age", str(AGE), "--window-days", str(WINDOW_DAYS), "--end-date", cut, "--note", "weekly_candidate_off%d" % off,
        ])
        assert rc == 0, err
        cv = int(cand["version"])
        act_before_env = R.Registry(str(reg_dir), device_id=DEVICE_A).active()
        sh_name = "shadow_off%d_v%d.json" % (off, cv)
        rc, sh, err = run_cli("shadow_eval_weekly_off%d" % off, [
            "shadow-eval", "--input", str(full_raw_path), "--registry", str(reg_dir), "--device-id", DEVICE_A,
            "--candidate-version", str(cv), "--horizon-days", str(HORIZON_DAYS), "--min-days", str(MIN_DAYS),
            "--min-improve", str(MIN_IMPROVE), "--criterion", "auto", "--readiness", str(readiness_path),
            "--out", str(out_dir / sh_name),
        ])
        assert rc == 0, err
        save_report(sh_name, sh)
        assert sh["test_end"] == D(off + HORIZON_DAYS), (sh["test_end"], D(off + HORIZON_DAYS))
        assert sh["test_end"] < D(o_f_expected), "shadow 测试段不得触碰冻结制度输入"
        ext = sh["external_vs_comparator"]
        cd = ext["concordance_delta"]
        sd = ext["spearman_delta"]
        cd_v = cd if cd is not None else -1.0
        sd_v = sd if sd is not None else -1.0
        ch = sh.get("readiness_channel") or {}
        assert sh["proxy_only"] is False and ch.get("timing_mode") == "verified_timestamps"

        runner_pass = bool(sh["quality_gates_passed"])
        dual_ok = bool(cd is not None and sd is not None and cd >= POLICY_CD_MIN and sd >= POLICY_SD_MIN)
        weekly_summaries.append({
            "cutoff_offset": off, "cutoff_date": cut, "candidate_version": cv, "report_file": sh_name,
            "criterion": sh["criterion"], "proxy_only": sh["proxy_only"], "quality_gates_passed": runner_pass,
            "concordance_delta": cd, "spearman_delta": sd, "policy_dual_external_ok": dual_ok,
        })

        common_basis = {
            "criterion": sh["criterion"], "proxy_only": sh["proxy_only"],
            "runner_quality_gates_passed": runner_pass, "runner_failure_reasons": sh["failure_reasons"],
            "concordance_delta": cd, "spearman_delta": sd,
            "thresholds": {"runner_gate": "quality_gates_passed=True 且 proxy_only=False",
                           "agent_dual_external_floor": {"concordance_delta_min": POLICY_CD_MIN, "spearman_delta_min": POLICY_SD_MIN}},
            "conditions": {"runner_gate_passed": runner_pass, "policy_dual_external_passed": dual_ok},
            "readiness_timing_mode": ch.get("timing_mode"), "readiness_input_days": ch.get("input_days"),
            "max_recorded_lag_seconds": ch.get("max_recorded_lag_seconds"),
            "guardrail_checks_summary": sh.get("guardrail_deltas_vs_comparator"),
            "param_diffs_vs_active": param_diffs(act_before_env, cand),
        }

        if not runner_pass:
            # 实跑 promote 证明 runner 真实拒绝（exit 3）且 active 不变
            rc_p, _, err_p = run_cli("promote_off%d_expected_gate_reject" % off, [
                "promote", "--registry", str(reg_dir), "--device-id", DEVICE_A,
                "--candidate-version", str(cv), "--report", str(out_dir / sh_name),
            ])
            act_now_v = R.Registry(str(reg_dir), device_id=DEVICE_A).active()["version"]
            assert rc_p == 3 and act_now_v == act_before_env["version"]
            common_basis.update({"promote_cli_invoked": True, "promote_cli_returncode": rc_p,
                                 "promote_cli_stderr": err_p, "active_kept_unchanged": True})
            decisions.append({
                "step": step_idx, "phase": "weekly_external_shadow", "category": "archive", "rule_id": "P-03",
                "matched_rules": ["P-03"], "guide_ref": "§6.5 外部盲测/护栏门槛未过拒绝晋级；§6.2 保持旧 active",
                "decision_time": sh["test_end"] + "T21:00:00", "decision_info_cutoff": sh["test_end"], "calibrated_cutoff": cut,
                "action": "archive_candidate_keep_active",
                "subject": {"candidate_version": cv, "report_file": sh_name, "report_sha256": reports_index[sh_name]},
                "active_before_version": int(act_before_env["version"]), "active_after_version": act_now_v, "active_changed": False,
                "basis": common_basis,
            })
            continue

        if not dual_ok:
            # runner 默认门禁已过，但 agent 预注册双外部指标策略层拦截（promote 不调用）
            common_basis.update({"promote_cli_invoked": False, "interception_layer": "personal_agent_policy_P04",
                                 "active_kept_unchanged": True})
            decisions.append({
                "step": step_idx, "phase": "weekly_external_shadow", "category": "archive", "rule_id": "P-04",
                "matched_rules": ["P-04"], "guide_ref": "§6.5 / §6.2 策略预注册双外部指标晋级线（agent 策略层严于 runner 下限）",
                "decision_time": sh["test_end"] + "T21:00:00", "decision_info_cutoff": sh["test_end"], "calibrated_cutoff": cut,
                "action": "archive_candidate_keep_active_by_policy",
                "subject": {"candidate_version": cv, "report_file": sh_name, "report_sha256": reports_index[sh_name]},
                "active_before_version": int(act_before_env["version"]), "active_after_version": int(act_before_env["version"]),
                "active_changed": False, "basis": common_basis,
            })
            continue

        # runner 门禁 + agent 双外部线均通过 -> 实跑 CLI promote（不加 --allow-proxy-promotion）
        rc_p, promoted, err_p = run_cli("promote_off%d_accepted" % off, [
            "promote", "--registry", str(reg_dir), "--device-id", DEVICE_A,
            "--candidate-version", str(cv), "--report", str(out_dir / sh_name),
        ])
        assert rc_p == 0, err_p
        act_after_env = R.Registry(str(reg_dir), device_id=DEVICE_A).active()
        assert act_after_env["version"] == promoted["version"] and promoted["version"] > act_before_env["version"]
        assert promoted["previous"]["version"] == act_before_env["version"]
        assert promoted["device_id"] == DEVICE_A and promoted["previous"]["device_id"] == DEVICE_A
        meta_p = R.Registry(str(reg_dir), device_id=DEVICE_A).meta(promoted["version"])
        assert meta_p["report_sha256"] == R.sha256_obj(sh) and meta_p["allow_proxy_promotion"] is False
        assert vals_eq(promoted, cand)

        # 切换 active 后历史曲线重算范围实证：固定 raw 切片与 now 比较新旧 active 的 _trace
        curve_now_ds = sh["test_end"]
        cslice = R.slice_raw(work_full, curve_now_ds)
        tr_old = R.compute_for_device(cslice, DEVICE_A, personal_params=act_before_env, now=curve_now_ds + "T23:59:00", _trace=True)
        tr_new = R.compute_for_device(cslice, DEVICE_A, personal_params=promoted, now=curve_now_ds + "T23:59:00", _trace=True)
        changed_days, max_delta = _trace_diff_stats(tr_old, tr_new)
        scope_new = R.coverage_audit(cslice, now=curve_now_ds + "T23:59:00")["active_switch_replay_scope"]
        assert all(scope_new["first_replay_sleep_date"] <= d <= curve_now_ds for d in changed_days), (changed_days[:3], scope_new)

        common_basis.update({
            "promote_cli_invoked": True, "promote_cli_returncode": rc_p, "allow_proxy_promotion_used": False,
            "active_before_version": int(act_before_env["version"]), "promoted_active_version": int(promoted["version"]),
            "source_candidate_version": cv, "embedded_previous_version": int(promoted["previous"]["version"]),
            "registry_meta_report_sha256_matches": True, "active_changed": True,
            "curve_replay_verification": {
                "first_replay_sleep_date": scope_new["first_replay_sleep_date"],
                "last_replay_sleep_date": scope_new["last_replay_sleep_date"],
                "replay_sleep_date_count": scope_new["replay_sleep_date_count"],
                "initial_battery_b": scope_new["initial_battery_b"],
                "changed_trace_day_count": len(changed_days),
                "max_abs_curve_delta_points": max_delta,
                "all_changed_days_inside_audit_replay_scope": True,
            },
        })
        decisions.append({
            "step": step_idx, "phase": "weekly_external_shadow", "category": "promote", "rule_id": "P-01",
            "matched_rules": ["P-01"], "guide_ref": "§6.5 外部盲测通过 + 护栏通过无豁免晋级；§7.3 单调版本切换",
            "decision_time": sh["test_end"] + "T21:00:00", "decision_info_cutoff": sh["test_end"], "calibrated_cutoff": cut,
            "action": "promote_candidate_to_active",
            "subject": {"candidate_version": cv, "promoted_version": int(promoted["version"]),
                        "report_file": sh_name, "report_sha256": reports_index[sh_name]},
            "active_before_version": int(act_before_env["version"]), "active_after_version": int(promoted["version"]),
            "active_changed": True, "basis": common_basis,
        })
        prom_info = {
            "prom_off": off, "candidate_version": cv, "active_version": int(promoted["version"]),
            "active_envelope": promoted, "source_candidate_envelope": cand,
        }
        break

    assert prom_info is not None, "固定策略在周候选序列内未完成晋级"
    assert prom_info["prom_off"] + 22 == o_f_expected, (prom_info["prom_off"], o_f_expected)
    # 导出第一代正式晋级参数集与回滚监控基准
    active_p = prom_info["active_envelope"]
    R.atomic_write_json(out_dir / "first_personal_params.json", active_p, exclusive=False)
    target_prev = active_p["previous"]

    # ---- 阶段 5：14 天高压基线冻结 F-01 ----
    o_f = prom_info["prom_off"] + 22
    freeze_end_off = o_f + 13
    f_end = D(freeze_end_off)
    rc, fr_cand, err = run_cli("calibrate_freeze_end", [
        "calibrate", "--input", str(full_raw_path), "--registry", str(reg_dir), "--device-id", DEVICE_A,
        "--age", str(AGE), "--window-days", str(WINDOW_DAYS), "--end-date", f_end, "--note", "freeze_probe_14d_high_stress",
    ])
    assert rc == 0, err
    fv = int(fr_cand["version"])
    chosen_fr, reason_fr = R._policy_decide(fr_cand, active_p)
    assert fr_cand["quality"]["baseline_frozen"] is True and fr_cand["quality"]["cold_start"] is False
    assert reason_fr == "hold_cold_or_frozen" and chosen_fr is active_p
    assert param_values(fr_cand) == param_values(active_p)

    fr_sh_name = "shadow_freeze_probe_v%d.json" % fv
    rc, fr_sh, err = run_cli("shadow_eval_freeze_probe", [
        "shadow-eval", "--input", str(full_raw_path), "--registry", str(reg_dir), "--device-id", DEVICE_A,
        "--candidate-version", str(fv), "--horizon-days", "21", "--min-days", str(MIN_DAYS),
        "--min-improve", "0.3", "--criterion", "auto", "--readiness", str(readiness_path), "--out", str(out_dir / fr_sh_name),
    ])
    assert rc == 0, err
    save_report(fr_sh_name, fr_sh)
    # 模型层 hold 与策略层 F-01 已明确保持 active；shadow 报告亦记录其真实门禁结果（不调用 promote 换参）。
    act_after_fr_v = R.Registry(str(reg_dir), device_id=DEVICE_A).active()["version"]
    assert act_after_fr_v == prom_info["active_version"]
    decisions.append({
        "step": 10, "phase": "prolonged_high_stress_freeze", "category": "freeze", "rule_id": "F-01",
        "matched_rules": ["F-01"], "guide_ref": "§6.2 非冷启动 baseline_frozen 分支；§6.4 cold/frozen hold 规则；§7.3 冻结期不替换 active",
        "decision_time": f_end + "T21:00:00", "decision_info_cutoff": f_end, "calibrated_cutoff": f_end,
        "action": "hold_current_active_freeze_baselines_keep_previous",
        "subject": {"frozen_candidate_version": fv, "held_active_version": prom_info["active_version"],
                    "freeze_shadow_report_file": fr_sh_name, "freeze_shadow_quality_gates_passed": fr_sh["quality_gates_passed"]},
        "active_before_version": prom_info["active_version"], "active_after_version": act_after_fr_v, "active_changed": False,
        "basis": {
            "cold_start": fr_cand["quality"]["cold_start"], "baseline_frozen": fr_cand["quality"]["baseline_frozen"],
            "regime_reasons": fr_cand["quality"].get("regime_reasons") or fr_cand["quality"].get("freeze_reasons"),
            "quality_fields_snapshot": {k: fr_cand["quality"][k] for k in sorted(fr_cand["quality"])
                                        if isinstance(fr_cand["quality"][k], (int, float, bool, str)) or fr_cand["quality"][k] is None},
            "clean_sleep_nights": fr_cand["quality"]["clean_sleep_nights"],
            "policy_decision_reason": reason_fr, "params_equal_to_active": param_values(fr_cand) == param_values(active_p),
            "freeze_shadow_criterion": fr_sh["criterion"], "freeze_shadow_quality_gates_passed": fr_sh["quality_gates_passed"],
            "thresholds": {"baseline_frozen_required": True, "cold_start_must_be_false": True, "policy_action_expected": "hold_cold_or_frozen"},
            "conditions": {"baseline_frozen": fr_cand["quality"]["baseline_frozen"], "non_cold": not fr_cand["quality"]["cold_start"],
                           "policy_holds_chain_prev": reason_fr == "hold_cold_or_frozen", "active_unchanged": act_after_fr_v == prom_info["active_version"]},
        },
    })

    # ---- 阶段 6：冻结后连续 2 个 14 天窗口监控 -> R-03 回滚 ----
    o_post = o_f + 14
    w1_s, w1_e = D(o_post), D(o_post + 14)
    w2_s, w2_e = D(o_post + 14), D(o_post + 28)
    arms = {"current": active_p, "previous": target_prev}
    wr1 = R.compare_window_arms(work_full, arms, w1_s, w1_e, readiness=readiness_full, device_id=DEVICE_A)
    wr2 = R.compare_window_arms(work_full, arms, w2_s, w2_e, readiness=readiness_full, device_id=DEVICE_A)
    wr1_name, wr2_name = "window_1_pre_rollback.json", "window_2_pre_rollback.json"
    save_report(wr1_name, wr1)
    save_report(wr2_name, wr2)
    r03 = R.evaluate_r03_rollback([wr1, wr2], current_key="current", reference_key="previous")
    save_report("r03_rollback_evaluation.json", r03)
    assert r03["triggered"] is True, json.dumps(r03, ensure_ascii=False)

    active_before_rb = R.Registry(str(reg_dir), device_id=DEVICE_A).active()
    assert active_before_rb["version"] == active_p["version"]
    rc, rb_env, rb_err = run_cli("rollback_r03_cli", [
        "rollback", "--registry", str(reg_dir), "--device-id", DEVICE_A,
        "--note", "R-03 two consecutive 14d windows external degradation", "--pretty",
    ])
    assert rc == 0, rb_err
    rb_act = R.Registry(str(reg_dir), device_id=DEVICE_A).active()
    assert rb_act["version"] == rb_env["version"] and rb_env["version"] > active_before_rb["version"]
    assert param_values(rb_env) == param_values(target_prev)
    assert param_values(rb_env) != param_values(active_before_rb)
    assert rb_env["device_id"] == DEVICE_A

    # 曲线恢复断言：同一 raw 切片 + 固定 now，rb 与被恢复目标除 personalization 元数据外逐字节一致
    anchor_now_ds = w2_e
    cslice_rb = R.slice_raw(work_full, anchor_now_ds)
    out_rb = R.compute_for_device(cslice_rb, DEVICE_A, personal_params=rb_env, now=anchor_now_ds + "T23:59:00", _trace=True)
    out_tgt = R.compute_for_device(cslice_rb, DEVICE_A, personal_params=target_prev, now=anchor_now_ds + "T23:59:00", _trace=True)
    out_pre = R.compute_for_device(cslice_rb, DEVICE_A, personal_params=active_before_rb, now=anchor_now_ds + "T23:59:00", _trace=True)
    strip_p = lambda o: {k: v for k, v in o.items() if k != "personalization"}
    curve_rb_sha = hashlib.sha256(R.canonical_json(strip_p(out_rb)).encode("utf-8")).hexdigest()
    curve_tgt_sha = hashlib.sha256(R.canonical_json(strip_p(out_tgt)).encode("utf-8")).hexdigest()
    curve_pre_sha = hashlib.sha256(R.canonical_json(strip_p(out_pre)).encode("utf-8")).hexdigest()
    assert curve_rb_sha == curve_tgt_sha and curve_rb_sha != curve_pre_sha

    # 回滚后在同一 W1/W2 窗口复核指标（证明曲线一致 -> readiness/post_mae 同步恢复）
    wr1_post = R.compare_window_arms(work_full, {"rolled_back": rb_env, "pre_rollback_active": active_before_rb}, w1_s, w1_e,
                                     readiness=readiness_full, device_id=DEVICE_A)
    wr2_post = R.compare_window_arms(work_full, {"rolled_back": rb_env, "pre_rollback_active": active_before_rb}, w2_s, w2_e,
                                     readiness=readiness_full, device_id=DEVICE_A)
    save_report("window_1_after_rollback.json", wr1_post)
    save_report("window_2_after_rollback.json", wr2_post)
    for wr_post, r_ref in ((wr1_post, r03["windows"][0]), (wr2_post, r03["windows"][1])):
        m_rb = wr_post["metrics"]["rolled_back"]
        assert abs(m_rb["readiness_concordance"] - r_ref["reference_concordance"]) < 1e-12
        assert abs(m_rb["readiness_spearman"] - r_ref["reference_spearman"]) < 1e-12

    R.atomic_write_json(out_dir / "final_active_after_rollback_params.json", rb_env, exclusive=False)
    R.atomic_write_json(out_dir / "rolled_back_active_params.json", active_before_rb, exclusive=False)

    # 将回滚后的个人参数集直接注入 compute 验证可用性（inject_for_device 通过）
    default_direct = MOD.compute(cslice_rb, now=anchor_now_ds + "T23:59:00")
    default_via_runner = R.compute_for_device(cslice_rb, DEVICE_A, personal_params=None, now=anchor_now_ds + "T23:59:00")
    default_identical = (R.canonical_json(default_direct) == R.canonical_json(default_via_runner))
    assert default_identical

    decisions.append({
        "step": 11, "phase": "two_window_monitoring_and_rollback", "category": "rollback", "rule_id": "R-03",
        "matched_rules": ["R-03"], "guide_ref": "§7.3 回滚触发条件 R-03（连续 2 个 14 天窗口持续精度恶化）与单调版本回滚",
        "decision_time": w2_e + "T22:00:00", "decision_info_cutoff": w2_e, "calibrated_cutoff": None,
        "action": "rollback_active_to_embedded_previous_with_new_monotonic_version",
        "subject": {"rolled_back_from_version": int(active_before_rb["version"]), "new_active_version": int(rb_env["version"]),
                    "restored_reference_values_from_version": int(target_prev["version"]),
                    "monitoring_windows": [[w1_s, w1_e], [w2_s, w2_e]],
                    "window_reports": [wr1_name, wr2_name], "evaluation_file": "r03_rollback_evaluation.json"},
        "active_before_version": int(active_before_rb["version"]), "active_after_version": int(rb_env["version"]), "active_changed": True,
        "basis": {
            "r03_evaluation": r03, "r03_triggered": r03["triggered"],
            "both_windows_coverage_ok": all(w["coverage_ok"] for w in r03["windows"]),
            "both_windows_triggered": all(w["triggered"] for w in r03["windows"]),
            "thresholds": r03["thresholds"],
            "conditions": {"two_windows_consecutive_non_overlapping": True,
                           "every_window_triggered": all(w["triggered"] for w in r03["windows"])},
            "rollback_cli_returncode": rc,
            "restored_param_diffs_vs_pre_rollback": param_diffs(active_before_rb, rb_env),
            "curve_restoration_proof": {
                "fixed_now": anchor_now_ds + "T23:59:00",
                "rb_curve_sha256_excluding_personalization": curve_rb_sha,
                "restored_target_curve_sha256_excluding_personalization": curve_tgt_sha,
                "pre_rollback_active_curve_sha256_excluding_personalization": curve_pre_sha,
                "rb_equals_restored_target_curve": curve_rb_sha == curve_tgt_sha,
                "rb_differs_from_pre_rollback_curve": curve_rb_sha != curve_pre_sha,
            },
            "post_rollback_window_metrics": [
                {"window": [w["start_exclusive"], w["end_inclusive"]],
                 "rolled_back_concordance": wr["metrics"]["rolled_back"]["readiness_concordance"],
                 "pre_rollback_concordance": wr["metrics"]["pre_rollback_active"]["readiness_concordance"],
                 "rolled_back_spearman": wr["metrics"]["rolled_back"]["readiness_spearman"],
                 "pre_rollback_spearman": wr["metrics"]["pre_rollback_active"]["readiness_spearman"]}
                for wr in (wr1_post, wr2_post)
                for w in [wr]
            ],
        },
    })

    # ---- 阶段 7：硬边界 / 跨设备 / 扁平 dict / 防泄漏 / 护栏阈值实证 ----
    guard = {}

    # G-1 扁平 dict 拒绝
    flat_ps = param_values(rb_env)
    try:
        R.inject_for_device(flat_ps, DEVICE_A)
        guard["flat_dict_injection_rejected"] = False
    except ValueError as e:
        guard["flat_dict_injection_rejected"] = True
        guard["flat_dict_error"] = clean_text(e)
    assert guard["flat_dict_injection_rejected"]

    # G-2 设备 B 的 envelope 注入设备 A 拒绝（直接注入 / compute_for_device / serve CLI）
    env_b = copy.deepcopy(active_p)
    env_b["device_id"] = DEVICE_B
    env_b["previous"] = None
    cross_err = {}
    for label, fn in [
        ("inject_for_device", lambda: R.inject_for_device(env_b, DEVICE_A)),
        ("compute_for_device", lambda: R.compute_for_device(cslice_rb, DEVICE_A, personal_params=env_b, now=anchor_now_ds + "T23:59:00")),
    ]:
        try:
            fn()
            cross_err[label] = False
        except ValueError as e:
            cross_err[label] = True and (DEVICE_B in str(e) and DEVICE_A in str(e))
    assert all(cross_err.values())
    b_env_path = tmp_dir / "device_b_envelope.json"
    R.atomic_write_json(b_env_path, env_b, exclusive=False)
    rc_serve, _, err_serve = run_cli("serve_cross_device_envelope_expected_reject", [
        "serve", "--input", str(full_raw_path), "--device-id", DEVICE_A, "--params", str(b_env_path), "--now", anchor_now_ds + "T23:59:00",
    ])
    assert rc_serve == 3 and DEVICE_B in err_serve
    rc_serve_flat_path = tmp_dir / "flat_params.json"
    R.atomic_write_json(rc_serve_flat_path, flat_ps, exclusive=False)
    rc_sf, _, err_sf = run_cli("serve_flat_dict_expected_reject", [
        "serve", "--input", str(full_raw_path), "--device-id", DEVICE_A, "--params", str(rc_serve_flat_path), "--now", anchor_now_ds + "T23:59:00",
    ])
    assert rc_sf == 3
    guard.update({
        "cross_device_envelope_rejected_by_api": cross_err,
        "serve_cross_device_cli_returncode": rc_serve, "serve_cross_device_stderr": err_serve,
        "serve_flat_dict_cli_returncode": rc_sf, "serve_flat_dict_stderr": err_sf,
    })

    # G-3 跨设备 Registry 打开 / 外来版本文件混入本设备版本库 / 跨设备 shadow 报告 promote
    reg_b = R.Registry(str(other_reg_dir), device_id=DEVICE_B)
    with R.registry_lock(str(other_reg_dir)):
        ps_b_store = R.Registry(str(other_reg_dir), device_id=DEVICE_B).put(env_b, meta={"kind": "foreign_device_seed"})
        reg_b.set_active(ps_b_store["version"])
    try:
        R.Registry(str(reg_dir), device_id=DEVICE_B)
        open_wrong_dev = False
    except ValueError:
        open_wrong_dev = True
    assert open_wrong_dev

    # 手工把设备 B 版本文件（改号到本库未占用新序号）塞入设备 A versions/ 目录，get 与 active 均拒绝
    reg_a = R.Registry(str(reg_dir), device_id=DEVICE_A)
    foreign_v = reg_a.peek_next_version() + 50
    forged = copy.deepcopy(ps_b_store)
    forged["version"] = foreign_v
    for e in forged["params"].values():
        e["version"] = foreign_v
    forged_path = Path(reg_a.root) / "versions" / ("%d.json" % foreign_v)
    R.atomic_write_json(forged_path, forged, exclusive=False)
    try:
        reg_a.get(foreign_v)
        foreign_file_rejected = False
    except ValueError as e:
        foreign_file_rejected = True
        foreign_file_msg = clean_text(e)
    forged_path.unlink()  # 清理探针，保证库内只留真实流程版本
    assert foreign_file_rejected

    # 用设备 B 的 device_id 生成同名 candidate_version 的 shadow 报告尝试晋级设备 A 同名候选 -> device_id 不符拒绝
    any_cand_v = c1_v
    rep_wrong_dev = dict(c1_sh)
    rep_wrong_dev["device_id"] = DEVICE_B
    rep_wrong_dev["candidate_version"] = any_cand_v
    rep_wrong_dev["quality_gates_passed"] = True
    rep_wrong_dev["proxy_only"] = False
    rep_wrong_path = tmp_dir / "cross_device_shadow_report.json"
    R.atomic_write_json(rep_wrong_path, rep_wrong_dev, exclusive=False)
    act_v_pre_cross_prom = reg_a.active()["version"]
    rc_cp, _, err_cp = run_cli("promote_cross_device_report_expected_reject", [
        "promote", "--registry", str(reg_dir), "--device-id", DEVICE_A,
        "--candidate-version", str(any_cand_v), "--report", str(rep_wrong_path),
    ])
    assert rc_cp == 3 and R.Registry(str(reg_dir), device_id=DEVICE_A).active()["version"] == act_v_pre_cross_prom
    guard.update({
        "registry_opened_with_other_device_id_rejected": open_wrong_dev,
        "foreign_device_version_file_injected_into_versions_dir_rejected": foreign_file_rejected,
        "foreign_device_version_file_error": foreign_file_msg,
        "cross_device_shadow_report_promote_returncode": rc_cp,
        "cross_device_shadow_report_promote_stderr": err_cp,
        "active_unchanged_after_cross_device_attacks": True,
    })

    # G-4 未来数据不影响冻结候选 shadow（样本外截断不变性）与 readiness 1-10 / 10 分钟硬边界
    cand_c1_check = R.Registry(str(reg_dir), device_id=DEVICE_A).get(c1_v)
    sh_full = R.run_candidate_shadow(work_full, cand_c1_check, active=boot_active, horizon_days=21, min_days=14, min_improve=0.3,
                                     readiness=readiness_full, device_id=DEVICE_A)
    w_cut = sh_full["test_end"]
    sh_trunc = R.run_candidate_shadow(R.slice_raw(work_full, w_cut), cand_c1_check, active=boot_active, horizon_days=21, min_days=14,
                                      min_improve=0.3, readiness=readiness_full, device_id=DEVICE_A)
    slice_invariant = (R.sha256_obj(sh_full) == R.sha256_obj(sh_trunc))
    assert slice_invariant
    rb_hard_bounds = {}
    good_ts = {"score": 8, "wake_at": w_cut + "T06:50:00", "recorded_at": w_cut + "T07:00:00"}
    try:
        rs_ok, meta_ok = R._prepare_readiness({w_cut: good_ts})
        rb_hard_bounds["boundary_600s_accepted"] = (rs_ok[w_cut] == 8.0 and meta_ok["max_recorded_lag_seconds"] == 600.0)
    except ValueError:
        rb_hard_bounds["boundary_600s_accepted"] = False
    bad_cases = {
        "lag_601s_rejected": {w_cut: dict(good_ts, recorded_at=w_cut + "T07:00:01")},
        "negative_lag_rejected": {w_cut: dict(good_ts, recorded_at=w_cut + "T06:49:59")},
        "score_0_rejected": {w_cut: 0}, "score_11_rejected": {w_cut: 11}, "score_bool_rejected": {w_cut: True},
        "half_timestamp_rejected": {w_cut: {"score": 7, "wake_at": w_cut + "T06:50:00"}},
        "wake_date_mismatch_rejected": {w_cut: {"score": 7, "wake_at": (datetime.date.fromisoformat(w_cut) - datetime.timedelta(days=1)).isoformat() + "T23:55:00", "recorded_at": w_cut + "T00:04:00"}},
    }
    for name, bad_in in bad_cases.items():
        try:
            R._prepare_readiness(bad_in)
            rb_hard_bounds[name] = False
        except ValueError:
            rb_hard_bounds[name] = True
    assert all(rb_hard_bounds.values()), rb_hard_bounds
    guard["shadow_future_slice_invariance"] = slice_invariant
    guard["readiness_hard_boundaries"] = rb_hard_bounds

    # G-5 新护栏 day_jump_not_exploding 阈值纯函数单测（基线压平不误杀去饱和、极端跳变仍拦截）
    base_metrics = {"wake_ceiling_rate": 0.1, "pre_ceiling_rate": 0.1, "wake_floor_rate": 0.0, "pre_floor_rate": 0.0,
                    "anchor_sat_rate": 0.1, "wake_jump_mae": 0.5, "post_mae": 10.0}
    zero_deltas = {k: 0.0 for k in base_metrics}
    # 注意 _guardrails_ok(d, base) 的 d 为增量差值（候选减基线）：base_wake_jump_mae=0.5 时阈值为 max(2.5, 0.075)=2.5
    d_ok = dict(zero_deltas, wake_jump_mae=2.4)
    d_bad = dict(zero_deltas, wake_jump_mae=3.0)
    ok_mid, chk_ok = R._guardrails_ok(d_ok, base_metrics)
    ok_high, chk_high = R._guardrails_ok(d_bad, base_metrics)
    # 高波动基线走比例项：base=20 时阈值为 max(2.5, 0.15*20)=3.0（runner 1.1.1 维持 Round-1 的 0.15 比例）
    base_high = dict(base_metrics, wake_jump_mae=20.0)
    d_rel_ok = dict(zero_deltas, wake_jump_mae=2.9)
    d_rel_bad = dict(zero_deltas, wake_jump_mae=3.1)
    ok_rel, chk_rel_ok = R._guardrails_ok(d_rel_ok, base_high)
    ok_rel_bad, chk_rel_bad = R._guardrails_ok(d_rel_bad, base_high)
    guard["guardrail_day_jump_threshold"] = {
        "rule": "wake_jump_mae_delta <= max(2.5, 0.15 * base_wake_jump_mae)（d 为候选减基线的增量）",
        "base_wake_jump_mae": 0.5, "effective_delta_limit": 2.5,
        "case_delta_2_4_passes": bool(ok_mid and chk_ok["day_jump_not_exploding"]),
        "case_delta_3_0_blocked": (not ok_high and not chk_high["day_jump_not_exploding"]),
        "relative_branch": {
            "base_wake_jump_mae": 20.0, "effective_delta_limit": 3.0,
            "case_delta_2_9_passes": bool(ok_rel and chk_rel_ok["day_jump_not_exploding"]),
            "case_delta_3_1_blocked": (not ok_rel_bad and not chk_rel_bad["day_jump_not_exploding"]),
        },
    }
    assert guard["guardrail_day_jump_threshold"]["case_delta_2_4_passes"]
    assert guard["guardrail_day_jump_threshold"]["case_delta_3_0_blocked"]
    assert guard["guardrail_day_jump_threshold"]["relative_branch"]["case_delta_2_9_passes"]
    assert guard["guardrail_day_jump_threshold"]["relative_branch"]["case_delta_3_1_blocked"]

    # G-6 完整历史上 audit 重算范围确实封顶在最后 28 个睡眠日期，且与 compute 回放一致
    slice_for_audit = R.slice_raw(work_full, anchor_now_ds)
    audit_slice_path = tmp_dir / "history_for_full_audit.json"
    R.atomic_write_json(audit_slice_path, slice_for_audit, exclusive=False)
    aud_full_name = "audit_full_history.json"
    rc, aud_full, err = run_cli("audit_full_history", [
        "audit", "--input", str(audit_slice_path), "--now", anchor_now_ds + "T23:59:00", "--summary",
    ])
    assert rc == 0, err
    save_report(aud_full_name, aud_full)
    sc_f = aud_full["active_switch_replay_scope"]
    assert sc_f["replay_sleep_date_count"] == 28 and sc_f["max_replay_sleep_dates"] == 28
    expected_days = [d for d in sorted(MOD._sanitize(slice_for_audit)["sleep"]) if MOD._date_of(d) is not None][-28:]
    assert sc_f["replay_sleep_dates"] == expected_days
    # 用同一截断历史直接调 coverage_audit 复核，与 compute 的切片回放日期完全一致：
    aud_slice_scope = R.coverage_audit(slice_for_audit, now=anchor_now_ds + "T23:59:00")["active_switch_replay_scope"]
    assert aud_slice_scope["replay_sleep_dates"] == expected_days and aud_slice_scope["replay_sleep_date_count"] == 28
    guard["audit_replay_scope_matches_compute_days"] = True
    guard["audit_sample_and_full_highlights"] = {
        "sample_only": {"valid_sleep_nights_3_to_16h": aud_sample["valid_sleep_nights_3_to_16h"],
                        "device_score_nights": aud_sample["device_score_nights"],
                        "replay_sleep_date_count": sc_s["replay_sleep_date_count"],
                        "initial_battery_b": sc_s["initial_battery_b"]},
        "full_history": {"valid_sleep_nights_3_to_16h": aud_full["valid_sleep_nights_3_to_16h"],
                         "device_score_nights": aud_full["device_score_nights"],
                         "replay_sleep_date_count": sc_f["replay_sleep_date_count"],
                         "initial_battery_b": sc_f["initial_battery_b"]},
    }

    # G-7 策略级 walk-forward 报告即使 passed=True 也绝不用于直接晋级单个参数版本
    rc_wfp, _, err_wfp = run_cli("promote_with_walkforward_report_expected_reject", [
        "promote", "--registry", str(reg_dir), "--device-id", DEVICE_A,
        "--candidate-version", str(prom_info["candidate_version"]), "--report", str(out_dir / wf_name),
    ])
    assert rc_wfp == 3 and R.Registry(str(reg_dir), device_id=DEVICE_A).active()["version"] == int(rb_env["version"])
    guard["walkforward_report_cannot_promote_candidate"] = {
        "returncode": rc_wfp, "stderr": err_wfp, "active_unchanged": True,
    }

    # 归档候选索引（不改不可变 meta，单独落盘 ledger）
    archive_ledger = [{
        "candidate_version": d["subject"].get("candidate_version", d["subject"].get("frozen_candidate_version")),
        "category": d["category"], "rule_id": d["rule_id"],
        "matched_rules": d["matched_rules"], "action": d["action"], "report_file": d["subject"].get("report_file"),
        "decision_info_cutoff": d["decision_info_cutoff"], "kept_active_version": d["active_after_version"],
    } for d in decisions if d["category"] in ("archive", "freeze")]
    R.atomic_write_json(out_dir / "archived_and_frozen_ledger.json", archive_ledger, exclusive=False)

    # 决策点完整性核对
    cats = {}
    for d in decisions:
        cats[d["category"]] = cats.get(d["category"], 0) + 1
        for req_k in ("rule_id", "matched_rules", "guide_ref", "basis", "action", "active_before_version", "active_after_version"):
            assert req_k in d, (d.get("rule_id"), req_k)
        assert isinstance(d["basis"], dict) and "conditions" in d["basis"]
    for req_cat in ("archive", "promote", "freeze", "rollback"):
        assert cats.get(req_cat, 0) >= 1, (req_cat, cats)

    # 清理临时工作版本库与临时分片文件（导出 envelope 与正式报告已独立落盘），并给出版本库可复现重建说明
    shutil.rmtree(reg_dir)
    shutil.rmtree(other_reg_dir)
    shutil.rmtree(tmp_dir)

    # 汇总 run_record.json（纯逻辑相对路径、无墙钟、无绝对路径）
    guide_rule_ids = sorted({rid for d in decisions for rid in d["matched_rules"]})
    run_record = {
        "demo_schema_version": DEMO_SCHEMA_VERSION,
        "runner_version": R.RUNNER_VERSION,
        "guide_version": GUIDE_VERSION,
        "kind": "round2_personal_agent_closed_loop_demo",
        "platform": KIND, "algoId": MOD.ALGO_ID, "source": MOD._p_source(), "algorithm_version": MOD.VERSION,
        "target_device_id": DEVICE_A,
        "data_provenance": {
            "sample_file": "examples/sample_raw.json",
            "sample_file_sha256": sha256_file(sample_path),
            "sample_last_sleep_date": sample_last,
            "synthetic_extension_first_sleep_date": D(1), "synthetic_extension_last_sleep_date": D(total_days),
            "synthetic_extension_days": total_days, "rng": "python random.Random(%d) 固定调用顺序" % SEED,
            "contains_real_user_data": False,
            "readiness_is_simulated_not_human": True,
            "schedule": [{"i_start": st, "first_offset_day_off": st + 1, "overrides": ov} for st, ov in schedule],
            "policy_thresholds": {"weekly_cutoff_offsets": WEEKLY_OFFS, "horizon_days": HORIZON_DAYS, "min_days": MIN_DAYS,
                                  "min_improve": MIN_IMPROVE, "policy_dual_external_cd_min": POLICY_CD_MIN, "policy_dual_external_sp_min": POLICY_SD_MIN},
        },
        "summary": {
            "decision_counts_by_category": cats,
            "total_decisions": len(decisions),
            "required_categories_present": ["archive", "promote", "freeze", "rollback"],
            "rule_ids_referenced": guide_rule_ids,
            "initial_active_version": active_v_boot,
            "first_promoted_active_version": prom_info["active_version"],
            "final_active_version_after_rollback": int(rb_env["version"]),
            "first_personal_params_file": "first_personal_params.json",
            "initial_active_params_file": "initial_active_params.json",
            "final_active_after_rollback_params_file": "final_active_after_rollback_params.json",
        },
        "phase_timeline": [
            {"phase": "0_audit_sample", "sample_last_sleep_date": sample_last, "output": "audit_sample_only.json"},
            {"phase": "1_bootstrap_init", "cutoff": cut_boot, "active_version": active_v_boot, "rule_id": "INIT-01"},
            {"phase": "2_c1_proxy_shadow_rejected_archived", "cutoff": cut_c1, "shadow_test_end": c1_sh["test_end"], "rule_id": "P-02"},
            {"phase": "3_policy_walkforward_validation", "info_cutoff": wf_cut, "report_file": wf_name},
            {"phase": "4_weekly_external_shadow_scan_and_first_promotion",
             "candidates_evaluated_offsets": [w["cutoff_offset"] for w in weekly_summaries],
             "promoted_cutoff": D(prom_info["prom_off"]), "promoted_active_version": prom_info["active_version"]},
            {"phase": "5_prolonged_high_stress_freeze", "freeze_days_offsets": [o_f, o_f + 13], "freeze_end": f_end, "rule_id": "F-01"},
            {"phase": "6_two_window_monitoring_and_r03_rollback", "windows": [[w1_s, w1_e], [w2_s, w2_e]],
             "new_active_version_after_rollback": int(rb_env["version"]), "rule_id": "R-03"},
            {"phase": "7_guard_and_hard_boundary_verifications", "all_passed": True},
        ],
        "weekly_candidate_scan": weekly_summaries,
        "walkforward_validation_summary": {
            "file": wf_name, "info_cutoff": wf_cut, "passed": wf_rep["passed"], "proxy_only": wf_rep["proxy_only"],
            "criterion_note": "策略 walk-forward 验证的是 guarded 学习策略，不直接晋级单个冻结候选；具体参数晋级以冻结候选的前瞻 shadow 为准（指南 §6.4/§6.5）。",
            "failure_reasons_if_any": wf_rep["failure_reasons"],
            "require_external_readiness": True,
            "external_passed_vs_default": (wf_rep.get("comparison_vs_default") or {}).get("external", {}).get("passed"),
        },
        "steps": steps,
        "cli_invocations": cli_log,
        "decisions": decisions,
        "guard_verifications": guard,
        "default_model_compute_unaffected_by_runner_wrapper": default_identical,
        "saved_reports_and_envelopes": reports_index,
    }
    run_record_path = out_dir / "run_record.json"
    R.atomic_write_json(run_record_path, run_record, exclusive=False)

    # README（本演示目录自说明）
    (out_dir / "README.md").write_text(_render_demo_readme(run_record, active_p, boot_active, rb_env, active_before_rb), encoding="utf-8")

    # manifest.json：除自身与 _work* 外所有受管文件 SHA-256
    if marker.exists():
        marker.unlink()
    files_map = {}
    for p in sorted(out_dir.iterdir(), key=lambda x: x.name):
        if p.is_file() and p.name != "manifest.json" and not p.name.startswith(".round1_demo"):
            files_map[p.name] = {"sha256": sha256_file(p), "bytes": p.stat().st_size}
    manifest = {
        "manifest_schema_version": 1, "runner_version": R.RUNNER_VERSION, "demo_schema_version": DEMO_SCHEMA_VERSION,
        "platform": KIND, "device_id": DEVICE_A, "file_count": len(files_map), "files": files_map,
    }
    R.atomic_write_json(out_dir / "manifest.json", manifest, exclusive=False)
    if verbose:
        sys.stdout.write("round1_demo 生成完成（%s）：%d 个决策，分类计数 %s\n" % (KIND, len(decisions), cats))
    return run_record, manifest


def vals_eq(a, b):
    return param_values(a) == param_values(b)


def _trace_diff_stats(tr_old, tr_new):
    mo = {r["day"]: r for r in (tr_old.get("_trace") or [])}
    mn = {r["day"]: r for r in (tr_new.get("_trace") or [])}
    common = sorted(set(mo) & set(mn))
    changed, maxd = [], 0.0
    for d in common:
        # 比较非 personalization 的曲线输出字段（pre_anchor / wake_exact 等）
        vo = mo[d].get("wake_exact")
        vn = mn[d].get("wake_exact")
        po = mo[d].get("pre_anchor")
        pn = mn[d].get("pre_anchor")
        dmax = max(abs((vo or 0) - (vn or 0)), abs((po or 0) - (pn or 0))) if (vo is not None and vn is not None) else 0.0
        if dmax > 1e-9:
            changed.append(d)
            maxd = max(maxd, dmax)
    return changed, round(maxd, 6)


def _render_demo_readme(rr, first_p, boot_p, rb_p, pre_rb_p):
    pv = lambda ps: {k: ps["params"][k]["value"] for k in ("sleep_charge_discount", "stress_sensitivity", "anchor_residual", "anchor_gain")}
    rb_before_v = int(pre_rb_p["version"])

    lines = [
        "# Round-2 personal agent 学习闭环端到端演练产物（%s）" % rr["platform"],
        "",
        "> **数据诚实声明**：本目录不含任何真实用户数据。底稿为本仓 `examples/sample_raw.json`（14 晚样例），",
        "> 其后数据由 `examples/run_round1_demo.py` 按固定 `seed=%d` 与写死的分段物理制度合成；`blind_readiness.json`" % SEED,
        "> 是按模拟公式生成的**模拟主观精力分**（1–10 分，起床 120–360 秒记录），不是真人盲测。",
        "> 演练目的是把指南的学习闭环、门禁拦截、冻结保持、设备隔离与回滚触发做成**可重复执行、可逐条对表**的事实，",
        "> 不作为个人生理参数在真实世界已校准的证据。",
        "",
        "## 复现命令（零网络、零新依赖、确定性）",
        "",
        "```bash",
        "python3 examples/run_round1_demo.py",
        "# 或写到指定目录核对逐字节一致：",
        "python3 examples/run_round1_demo.py --out-dir ./round1_demo_check",
        "```",
        "",
        "连续两次运行生成的所有文件（含 `run_record.json` 与 `manifest.json`）**逐字节一致**：逻辑时间不取墙钟，",
        "记录内只用相对路径/文件名与 SHA-256。设备版本库目录 `_work_registry` 在演练末尾清理，",
        "若要单独检查版本库文件布局，可调用 `R.Registry(root, device_id=...)` 自行复建（导出 envelope 均已落盘）。",
        "",
        "## 三个核心参数集文件的口径（避免“第一代”歧义）",
        "",
        "- `initial_active_params.json`：**初始引导 active（INIT-01）**，版本 v%d，截止 %s。" % (boot_p["version"], rr["data_provenance"]["sample_last_sleep_date"]),
        "  四个时序参数为：",
        "  `%s`" % json.dumps(pv(boot_p), ensure_ascii=False),
        "- `first_personal_params.json`：**第一代经完整闭环正式晋级的个人参数集（P-01 无豁免晋级）**，",
        "  active 版本 v%d（来源候选版本 v%d，内嵌 previous 为 v%d）。" % (first_p["version"], rr["decisions"][[i for i, d in enumerate(rr["decisions"]) if d["category"] == "promote"][0]]["subject"]["candidate_version"], first_p["previous"]["version"]),
        "  四个时序参数为：",
        "  `%s`" % json.dumps(pv(first_p), ensure_ascii=False),
        "- `final_active_after_rollback_params.json`：**R-03 回滚后的当前新 active**，",
        "  版本 v%d（生成更大单调版本号，参数值恢复至被内嵌 previous 保存的良好版本，曲线经 SHA-256 断言完全恢复）。" % rb_p["version"],
        "  四个时序参数为：",
        "  `%s`" % json.dumps(pv(rb_p), ensure_ascii=False),
        "- `rolled_back_active_params.json`：**R-03 回滚执行前被替换的线上旧 active**，",
        "  版本 v%d（本次回滚的触发对象，参数值保留作前后对照）。" % rb_before_v,
        "  四个时序参数为：",
        "  `%s`" % json.dumps(pv(pre_rb_p), ensure_ascii=False),
        "",
        "## 决策点与指南规则核对索引（run_record.json `decisions`）",
        "",
        "| step | category | rule_id | 动作 | active 前 -> 后 | 核心依据 |",
        "|---|---|---|---|---|---|",
    ]
    for d in rr["decisions"]:
        b = d["basis"]
        if d["rule_id"] in ("P-02", "P-03", "P-04", "P-01"):
            key = "cd=%s sd=%s gates=%s proxy_only=%s" % (b.get("concordance_delta"), b.get("spearman_delta"), b.get("runner_quality_gates_passed"), b.get("proxy_only"))
        elif d["rule_id"] == "F-01":
            key = "baseline_frozen=%s cold=%s policy=%s" % (b["baseline_frozen"], b["cold_start"], b["policy_decision_reason"])
        elif d["rule_id"] == "R-03":
            w0, w1 = b["r03_evaluation"]["windows"][0], b["r03_evaluation"]["windows"][1]
            key = "W1 cd=%.3f sd=%.3f trig=%s; W2 cd=%.3f sd=%.3f trig=%s" % (
                w0["concordance_delta_cur_minus_ref"], w0["spearman_delta_cur_minus_ref"], w0["triggered"],
                w1["concordance_delta_cur_minus_ref"], w1["spearman_delta_cur_minus_ref"], w1["triggered"])
        else:
            key = b.get("policy_decision_reason", "")
        lines.append("| %d | %s | %s | %s | %s -> %s | %s |" % (
            d["step"], d["category"], d["rule_id"], d["action"], d["active_before_version"], d["active_after_version"], key))
    lines += [
        "",
        "## 其他文件说明",
        "",
        "- `run_record.json`：全程步骤、CLI 调用退出码、所有决策点（含 `basis` 实测值/阈值/布尔条件/参数 diff）、护栏与攻击负例验证、最终状态摘要。",
        "- `blind_readiness.json`：带 `score` / `wake_at` / `recorded_at` 的模拟盲测分（`timing_mode=verified_timestamps`，runner 逐日核验 0–600 秒硬边界）。",
        "- `synthetic_full_raw.json`：合成扩展全量输入，可直接手动跑 `personal_agent_runner.py` 各子命令复核。",
        "- `walkforward_*.json`：策略级 walk-forward 报告（只验证策略、不直接晋级单版）。",
        "- `shadow_*.json`：C1 无盲测代理 shadow、各周候选外部盲测 shadow、冻结候选 shadow 原始报告。",
        "- `window_*_pre_rollback.json` / `window_*_after_rollback.json`：连续 2 个互不重叠 14 天监控窗（%s）的回滚前后对照。" % (
            rr["decisions"][-1]["subject"]["monitoring_windows"][0][1] + " 等"),
        "- `r03_rollback_evaluation.json`：R-03 规则纯函数评估输出（符号约定 delta = current - reference）。",
        "- `audit_sample_only.json` / `audit_summary_sample.txt`：对原始 `sample_raw.json` 跑 `audit --summary` 的结果（含 3–16h 有效晚数、设备评分晚数与最后 ≤28 晚 `b=50.0` 重算范围）。",
        "- `audit_full_history.json`：完整历史上 `audit` 输出（`replay_sleep_date_count=28` 封顶实证）。",
        "- `archived_and_frozen_ledger.json`：被归档/冻结候选的非破坏性台账（原候选 envelope 仍保留在版本库中不被覆盖）。",
        "- `manifest.json`：除自身外全部文件的 SHA-256 与字节数，供完整性核对。",
        "",
    ]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Round-2 personal agent 闭环确定性端到端演练生成器")
    ap.add_argument("--out-dir", default=None, help="默认写入本仓 examples/round1_demo/")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    run_demo(out_dir=args.out_dir, verbose=not args.quiet)
    return 0


if __name__ == "__main__":
    sys.exit(main())
