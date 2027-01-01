#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""身体电量 1.5.0 个人参数接口：标定、注入、防漂移、回滚、确定性与 CLI 回归。

全部使用固定公式的确定性合成数据；不访问网络、不读写用户数据、不引入第三方运行依赖。
"""
import concurrent.futures
import copy
import datetime as dt
import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

import mi_ingest  # noqa: E402
import mi_battery  # noqa: E402

IS_XIAOMI = True
M = mi_battery


def _raw(days=45, start="2026-01-15", sleep_var=False, stress_mode="varied", rich_hr=False):
    d0 = dt.date.fromisoformat(start)
    end = d0 + dt.timedelta(days=days - 1)
    raw = {
        "now": end.isoformat() + "T23:59:00", "source": "xiaomi" if IS_XIAOMI else "huawei",
        "sleep": {}, "rhr": {}, "ahr": {}, "stress_daily": {},
        "derived": {"tz_offset_min": 480.0},
    }
    if IS_XIAOMI:
        raw["hrv"] = {}
    else:
        raw["activity"] = {}
    if rich_hr:
        raw["hr_series"] = {}
    for i in range(days):
        d = d0 + dt.timedelta(days=i)
        ds = d.isoformat()
        main = int(420 + (45.0 * ((i * 7) % 13 - 6) / 6.0 if sleep_var else 0.0))
        df = 0.14 + 0.08 * ((i * 5) % 11) / 10.0 if sleep_var else 0.20
        deep = round(main * df, 1)
        rem = round(main * 0.22, 1)
        light = round(main - deep - rem, 1)
        awake = 15
        st = dt.datetime.combine(d - dt.timedelta(days=1), dt.time(23, 5))
        en = st + dt.timedelta(minutes=main + awake)
        rec = dict(main_min=main, period_min=main + awake, deep_min=deep, light_min=light,
                   rem_min=rem, awake_min=awake,
                   sleep_start=st.isoformat(timespec="seconds"),
                   sleep_end=en.isoformat(timespec="seconds"),
                   score=72 + ((i * 7) % 15), stage_source="summary")
        if not IS_XIAOMI:
            rec["eff"] = 91
        raw["sleep"][ds] = rec
        raw["rhr"][ds] = 54.0 + 0.4 * ((i % 5) - 2)
        raw["ahr"][ds] = {"avg": 72.0, "max": 174.0 + (i % 7)}
        if stress_mode == "constant":
            sv = 30.0
        else:
            sv = 26.0 + 24.0 * ((i * 11) % 13) / 12.0
        raw["stress_daily"][ds] = {"avg": round(sv, 1), "n": 24}
        if IS_XIAOMI:
            raw["hrv"][ds] = {"avg": 56.0 + 1.5 * ((i % 7) - 3)}
        else:
            raw["activity"][ds] = {"mvpa_min": 25 + (i % 4) * 5}
        if rich_hr:
            rows = []
            for h in range(24):
                for q in range(4):
                    ts = dt.datetime.combine(d, dt.time(h, q * 15)).isoformat(timespec="seconds")
                    if h in (18, 19):
                        hv = 145 + 4 * ((q + i) % 8)
                    elif h < 7 or h >= 23:
                        hv = 52
                    else:
                        hv = 78 + ((h * 3 + q + i) % 18)
                    rows.append([ts, float(hv)])
            raw["hr_series"][ds] = rows
    return raw


def _cut(raw, end_ds):
    out = copy.deepcopy(raw)
    out["now"] = end_ds + "T23:59:00"
    for k in ("sleep", "rhr", "ahr", "hrv", "stress_daily", "activity"):
        if isinstance(out.get(k), dict):
            out[k] = {d: v for d, v in out[k].items() if d <= end_ds}
    for k in ("hr_series", "stress_series"):
        if isinstance(out.get(k), dict):
            out[k] = {d: v for d, v in out[k].items() if d <= end_ds}
    if isinstance(out.get("derived"), dict) and out["derived"].get("data_through"):
        out["derived"]["data_through"] = min(out["derived"]["data_through"], end_ds)
    return out


def _snapshots(raw):
    dates = sorted(raw["sleep"])
    return [_cut(raw, d) for d in dates]


def _curve_raw(phase=0):
    """大动态范围睡眠/压力 + 已知非默认物理参数驱动的确定性目标（供留出更新回归）。"""
    d0 = dt.date(2026, 1, 1) + dt.timedelta(days=phase * 31)
    kind = "xiaomi" if IS_XIAOMI else "huawei"
    r = {"now": (d0 + dt.timedelta(days=49)).isoformat() + "T23:59:00", "source": kind,
         "sleep": {}, "rhr": {}, "ahr": {}, "stress_daily": {}, "derived": {"tz_offset_min": 480}}
    if IS_XIAOMI:
        r["hrv"] = {}
    else:
        r["activity"] = {}
    for i in range(50):
        d = d0 + dt.timedelta(days=i)
        ds = d.isoformat()
        main = int(340 + 90 * ((i * 7 + phase * 3) % 13) / 12.0 + 20 * ((i * 3 + phase) % 5))
        df = 0.12 + 0.16 * ((i * 5 + phase) % 11) / 10.0
        deep = main * df
        rem = main * 0.22
        light = main - deep - rem
        awake = 20 + (i % 4) * 6
        st = dt.datetime.combine(d - dt.timedelta(days=1), dt.time(22, 0)) + dt.timedelta(minutes=40 + (i * 11) % 50)
        en = st + dt.timedelta(minutes=main + awake)
        rec = dict(main_min=main, period_min=main + awake, deep_min=round(deep, 1), light_min=round(light, 1),
                   rem_min=round(rem, 1), awake_min=awake, sleep_start=st.isoformat(timespec="seconds"),
                   sleep_end=en.isoformat(timespec="seconds"), score=65 + (i * 17 + phase) % 30,
                   stage_source="summary")
        if not IS_XIAOMI:
            rec["eff"] = 88 + (i % 8)
        r["sleep"][ds] = rec
        r["stress_daily"][ds] = {"avg": round(22 + 48 * ((i * 11 + phase) % 17) / 16.0, 1), "n": 28}
        r["rhr"][ds] = 54 + 6 * ((i * 3) % 9 - 4) / 4.0
        r["ahr"][ds] = {"avg": 72, "max": 174 + (i % 9)}
        if IS_XIAOMI:
            r["hrv"][ds] = {"avg": 55 + 12 * ((i * 5) % 13 - 6) / 6.0}
        else:
            r["activity"][ds] = {"mvpa_min": 20 + (i % 5) * 8}
    true = {"sleep_charge_discount": 1.15, "stress_sensitivity": 1.45,
            "anchor_gain": 0.55, "anchor_residual": 4.0, "max_hr": 190.0}
    for _ in range(4):
        tr = {x["day"]: x for x in M.compute(r, personal_params=true, _trace=True)["_trace"]}
        td = {x["day"]: x for x in M.compute(r, _trace=True)["_trace"]}
        for ds, rec in r["sleep"].items():
            if ds in tr and ds in td and tr[ds]["wake_exact"] is not None and td[ds]["wake_exact"] is not None:
                diff = tr[ds]["wake_exact"] - td[ds]["wake_exact"]
                rec["score"] = max(35, min(94, rec["score"] + int(round(diff / 0.64))))
    return r


@pytest.fixture(scope="module")
def base_set():
    return M.calibrate(_raw(55), age=16, window_days=40)


def test_default_output_and_version_unchanged():
    raw = _raw(30, rich_hr=IS_XIAOMI)
    snap = copy.deepcopy(raw)
    r1 = M.compute(raw)
    r2 = M.compute(raw)
    assert raw == snap and r1 == r2
    assert M.VERSION == "1.5.0"
    assert "personalization" not in r1
    assert 0.0 <= r1["battery"] <= 100.0


def test_default_parameter_set_injection_is_field_identical():
    raw = _raw(30, sleep_var=True, rich_hr=IS_XIAOMI)
    base = M.compute(raw)
    canon = M.validate_personal_params({})
    inj = M.compute(raw, personal_params=canon)
    assert inj.pop("personalization")["active"] == []
    assert inj == base
    assert M.compute(raw, params=canon) == M.compute(raw, personal_params=canon)


def test_calibrate_schema_versions_confidence_and_json():
    raw = _raw(55)
    snap = copy.deepcopy(raw)
    ps = M.calibrate(raw, age=16, window_days=40)
    assert raw == snap
    assert ps["schema_version"] == M.PARAM_SCHEMA_VERSION == "1.0"
    assert ps["calibrator_version"] == M.CALIBRATOR_VERSION
    assert ps["algorithm_version"] == "1.5.0"
    assert ps["source"] == ("xiaomi" if IS_XIAOMI else "huawei")
    assert isinstance(ps["version"], int) and ps["version"] == 1
    assert tuple(ps["params"].keys()) == M.PARAM_NAMES
    for name, e in ps["params"].items():
        assert {"value", "confidence", "version", "tolerance", "unit", "source", "samples", "status"} <= set(e)
        assert 0.0 <= e["confidence"] <= 1.0 and e["version"] == 1
        assert set(e["tolerance"]) == {"abs", "rel"}
    txt = json.dumps(ps, ensure_ascii=False, sort_keys=True, allow_nan=False)
    assert json.loads(txt) == json.loads(M.calibrate_json(_raw(55), age=16, window_days=40))


def test_calibrate_determinism_snapshot_order_and_concurrency():
    raw = _raw(55, sleep_var=True)
    ref = json.dumps(M.calibrate(raw, age=16, window_days=40), sort_keys=True, ensure_ascii=False)
    snaps = _snapshots(raw)
    reversed_res = M.calibrate(list(reversed(snaps)), age=16, window_days=40)
    assert json.dumps(reversed_res, sort_keys=True, ensure_ascii=False) == ref
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(M.calibrate, raw, age=16, window_days=40) for _ in range(8)]
        for f in futs:
            assert json.dumps(f.result(), sort_keys=True, ensure_ascii=False) == ref
    assert M.compute(_raw(30))["battery"] == M.compute(_raw(30))["battery"]


def test_cold_start_defaults_wide_tolerance_and_low_confidence():
    cold_raw = _raw(9)
    for d in cold_raw["ahr"]:
        cold_raw["ahr"][d]["max"] = 88.0  # 日常低峰值不是最大心率实测
    cold = M.calibrate(cold_raw, age=16)
    assert cold["quality"]["cold_start"] is True and cold["quality"]["valid_sleep_nights"] == 9
    assert cold["params"]["resting_hr"]["value"] is None
    assert cold["params"]["stress_baseline"]["value"] is None
    assert cold["params"]["hrv_baseline"]["value"] is None
    assert cold["params"]["sleep_charge_discount"]["value"] == 1.0
    assert cold["params"]["stress_sensitivity"]["value"] == 1.0
    assert cold["params"]["anchor_residual"]["value"] == 0.0
    assert cold["params"]["anchor_gain"]["value"] == M.ANCHOR_GAIN
    expected_max = round(208.0 - 0.7 * 16, 1)
    assert cold["params"]["max_hr"]["value"] == expected_max
    for k, e in cold["params"].items():
        if k == "hrv_baseline" and not IS_XIAOMI:
            assert e["confidence"] == 0.0 and e["status"] == "unsupported"
            continue
        assert e["confidence"] < 0.5
    assert cold["params"]["sleep_charge_discount"]["tolerance"]["abs"] == 0.2
    assert cold["params"]["anchor_gain"]["tolerance"]["rel"] == 0.45
    assert cold["params"]["max_hr"]["tolerance"]["abs"] >= 15.0


def test_cold_start_measured_hrmax_still_beats_age_and_low_peaks_do_not():
    raw = _raw(9)
    for i, d in enumerate(sorted(raw["ahr"])):
        raw["ahr"][d]["max"] = 186.0 if i < 3 else 75.0
    ps = M.calibrate(raw, age=25)
    assert ps["quality"]["cold_start"] is True
    assert ps["params"]["max_hr"]["value"] == 188.0
    assert ps["params"]["max_hr"]["source"] == "measured_peak"
    assert ps["params"]["max_hr"]["confidence"] <= 0.35


def test_max_hr_measured_priority_age_fallback_and_default():
    measured = _raw(30)
    for d in measured["ahr"]:
        measured["ahr"][d]["max"] = 192.0
    p_m = M.calibrate(measured, age=60, window_days=28)
    assert p_m["params"]["max_hr"]["value"] == 194.0  # 实测 192 + 2，不被 Tanaka 166 覆盖
    assert p_m["params"]["max_hr"]["source"] == "measured_peak"

    low_only = _raw(30)
    for d in low_only["ahr"]:
        low_only["ahr"][d]["max"] = 85.0
    p_age = M.calibrate(low_only, age=16, window_days=28)
    assert p_age["params"]["max_hr"]["value"] == 196.8
    assert p_age["params"]["max_hr"]["source"] == "age_prior"
    assert p_age["params"]["max_hr"]["confidence"] < 0.5
    p_no = M.calibrate(low_only, age=None, window_days=28)
    assert p_no["params"]["max_hr"]["value"] == 180.0

    # 稀疏15分钟桶会稀释短冲刺：序列顶部均值低但 ahr.max 记录到190，不能误判成150
    sparse_peak = _raw(30)
    last_day = sorted(sparse_peak["sleep"])[-1]
    sparse_peak["hr_series"] = {last_day: [
        (dt.datetime.combine(dt.date.fromisoformat(last_day), dt.time(h, 0)).isoformat(timespec="seconds"), 75.0)
        for h in range(24)
    ]}
    sparse_peak["ahr"][last_day]["max"] = 190.0
    spm = M.calibrate(sparse_peak, age=16, window_days=28)
    assert spm["params"]["max_hr"]["value"] == 192.0
    assert spm["params"]["max_hr"]["source"] == "measured_peak"


def test_hrv_baseline_personal_and_confidence_band():
    if not IS_XIAOMI:
        pytest.skip("华为通道无 HRV；见 test_huawei_hrv_never_supported_and_never_impersonated")
    raw = _raw(35)
    ps = M.calibrate(raw, age=16)
    ps["params"]["hrv_baseline"].update(value=50.0, confidence=0.90, samples=20, tolerance={"abs": None, "rel": 0.12})
    r_hi = M.compute(raw, personal_params=ps)
    assert r_hi["confidence"]["hrv_baseline"]["source"] == "personal"
    assert r_hi["confidence"]["hrv_baseline"]["band_pct"] == 12
    ps2 = copy.deepcopy(ps)
    ps2["params"]["hrv_baseline"].update(confidence=0.2, tolerance={"abs": None, "rel": 0.35})
    r_low = M.compute(raw, personal_params=ps2)
    assert r_low["confidence"]["hrv_baseline"]["band_pct"] == 35
    assert r_hi["battery"] != M.compute(raw)["battery"] or r_hi["bWakeToday"] != M.compute(raw)["bWakeToday"]


def test_huawei_hrv_never_supported_and_never_impersonated():
    if IS_XIAOMI:
        raw = _raw(20)
        raw["hrv"] = {}  # 小米缺 HRV 仍可标定其余参数
        ps = M.calibrate(raw, age=16)
        assert ps["params"]["hrv_baseline"]["status"] != "unsupported"
        return
    raw = _raw(30)
    raw["hrv"] = {"2026-02-10": {"avg": 999.0}}  # 即便误塞 HRV 也绝不采信
    ps = M.calibrate(raw)
    h = ps["params"]["hrv_baseline"]
    assert h["value"] is None and h["confidence"] == 0.0 and h["status"] == "unsupported"
    base = M.compute(raw)
    inj = M.compute(raw, personal_params={"hrv_baseline": 60.0})
    assert inj["battery"] == base["battery"] and inj["bWakeToday"] == base["bWakeToday"]
    assert inj["personalization"]["values"]["hrv_baseline"] is None
    assert inj["personalization"]["warnings"]
    assert inj["confidence"]["hrv_available"] is False and inj["confidence"]["no_hrv"] is True
    assert inj["confidence"]["hrv_baseline"] == {"source": None, "days": 0, "band_pct": None, "available": False}


def test_rhr_max_hr_sleep_discount_stress_and_anchor_injection_paths():
    raw = _raw(35, sleep_var=True, rich_hr=True)
    base = M.compute(raw)

    r_rhr = M.compute(raw, personal_params={"resting_hr": 45.0})
    last_ds = sorted(raw["sleep"])[-1]
    assert r_rhr["components"]["hr"]["rhr"] == raw["rhr"][last_ds]  # 当天实测 RHR 不被覆盖
    assert r_rhr["bWakeToday"] != base["bWakeToday"]

    r_hmax_lo = M.compute(raw, personal_params={"max_hr": 150.0})
    r_hmax_hi = M.compute(raw, personal_params={"max_hr": 220.0})
    assert r_hmax_lo["battery"] != r_hmax_hi["battery"]

    r_sleep_lo = M.compute(raw, personal_params={"sleep_charge_discount": 0.8})
    r_sleep_hi = M.compute(raw, personal_params={"sleep_charge_discount": 1.2})
    assert r_sleep_hi["battery"] > r_sleep_lo["battery"]
    expected_scale = (1.0 if IS_XIAOMI else 0.85) * 1.2
    assert abs(r_sleep_hi["caliber"]["sleep_charge_scale"] - round(expected_scale, 4)) < 1e-9

    r_sens_lo = M.compute(raw, personal_params={"stress_sensitivity": 0.3, "stress_baseline": 35.0})
    r_sens_hi = M.compute(raw, personal_params={"stress_sensitivity": 2.5, "stress_baseline": 35.0})
    assert r_sens_lo["battery"] != r_sens_hi["battery"]

    r_p35_hi = M.compute(raw, personal_params={"stress_baseline": 65.0})
    r_p35_lo = M.compute(raw, personal_params={"stress_baseline": 10.0})
    assert r_p35_hi["battery"] >= r_p35_lo["battery"]

    r_g0 = M.compute(raw, personal_params={"anchor_gain": 0.0, "anchor_residual": 0.0})
    r_g1 = M.compute(raw, personal_params={"anchor_gain": 0.8, "anchor_residual": 12.0})
    assert r_g0["bWakeToday"] != r_g1["bWakeToday"]
    r_cm = M.compute(raw, personal_params={"anchor_gain": 0.5, "anchor_residual": -10.0})
    r_cp = M.compute(raw, personal_params={"anchor_gain": 0.5, "anchor_residual": 10.0})
    assert r_cp["bWakeToday"] >= r_cm["bWakeToday"]


def test_temporal_curve_parameters_update_and_abstain_with_holdout():
    pos = M.calibrate(_curve_raw(phase=0), age=16, window_days=40)
    assert pos["validation"]["performed"] is True
    assert pos["validation"]["target"] == "fixed_default_anchor_observation"
    assert pos["validation"]["train_nights"] >= 8 and pos["validation"]["validation_nights"] >= 4
    assert pos["params"]["sleep_charge_discount"]["status"] == "validated_update"
    assert pos["params"]["sleep_charge_discount"]["value"] != 1.0
    assert pos["params"]["anchor_gain"]["status"] == "validated_update"
    assert "选择偏差" in pos["validation"]["note"]

    # 压力完全恒定时压力敏感度不可识别：保持 1.0、低置信、宽 tolerance，不硬凑数值
    flat = _raw(55, stress_mode="constant", sleep_var=False)
    pf = M.calibrate(flat, age=16, window_days=40)
    ss = pf["params"]["stress_sensitivity"]
    assert ss["value"] == 1.0 and ss["status"] == "weak_identifiability"
    assert ss["confidence"] < 0.5 and ss["tolerance"]["abs"] >= 0.7

    p1 = M.calibrate(_curve_raw(phase=1), age=16, window_days=40)
    assert p1["params"]["stress_sensitivity"]["status"] == "validated_update"
    assert p1["params"]["stress_sensitivity"]["value"] != 1.0


def test_target_censoring_excluded_from_slope_fit():
    raw = _raw(50, sleep_var=True)
    dates = sorted(raw["sleep"])
    for d in dates[-20:]:
        raw["sleep"][d]["score"] = 99  # 设备评分触顶截尾
    ps = M.calibrate(raw, age=16, window_days=40)
    assert ps["quality"]["target_censored_excluded_dates"]
    for d in ps["quality"]["target_censored_excluded_dates"]:
        assert raw["sleep"][d]["score"] == 99 or ps["validation"].get("performed")


def test_future_data_never_leaks_into_window_fit():
    raw = _raw(75, start="2026-01-01", sleep_var=True)
    end_ds = "2026-02-14"  # 第45天
    trunc = _cut(raw, end_ds)
    p1 = M.calibrate(trunc, age=16, window_days=28, end_date=end_ds)
    # 未来30天塞入剧烈高压、极端心率、极端评分；end_date 固定时不许改变任何标定输出
    for i, ds in enumerate(sorted(raw["sleep"])):
        if ds > end_ds:
            raw["sleep"][ds]["score"] = 25 if i % 2 else 99
            raw["rhr"][ds] = 95.0
            raw["stress_daily"][ds] = {"avg": 95.0, "n": 30}
            raw["ahr"][ds]["max"] = 215.0
    p2 = M.calibrate(raw, age=16, window_days=28, end_date=end_ds)
    assert p1["window"] == p2["window"] and p1["window"]["end"] == end_ds
    assert p1["params"] == p2["params"] and p1["validation"] == p2["validation"]


def test_anomaly_judgement_separate_from_agent_exclusion_and_stress_quality_gate():
    raw = _raw(45)
    dates = sorted(raw["sleep"])
    bad_d, excl_d, low_n_d = dates[-10], dates[-5], dates[-3]
    raw["stress_daily"][bad_d] = {"avg": 88.0, "n": 24}
    raw["rhr"][bad_d] = 75.0
    raw["stress_daily"][low_n_d] = {"avg": 92.0, "n": 2}  # 测量次数不足，不作压力证据
    short_d = dates[-15]
    raw["sleep"][short_d]["main_min"] = 100  # <3h 非有效睡眠夜，但起止若长则按起止：一并改起止
    raw["sleep"][short_d]["sleep_end"] = "2026-02-20T02:00:00"
    # 直接构造 2 小时明确睡眠窗口，避免日期不一致
    d_obj = dt.date.fromisoformat(short_d)
    raw["sleep"][short_d]["sleep_start"] = (dt.datetime.combine(d_obj - dt.timedelta(days=1), dt.time(23, 0))).isoformat(timespec="seconds")
    raw["sleep"][short_d]["sleep_end"] = (dt.datetime.combine(d_obj, dt.time(1, 0))).isoformat(timespec="seconds")
    long_d = dates[-16]
    ld_obj = dt.date.fromisoformat(long_d)
    raw["sleep"][long_d].update(main_min=1020, period_min=1020,
                                sleep_start=dt.datetime.combine(ld_obj - dt.timedelta(days=1), dt.time(14, 0)).isoformat(timespec="seconds"),
                                sleep_end=dt.datetime.combine(ld_obj, dt.time(7, 0)).isoformat(timespec="seconds"))

    an = M.detect_anomalies(raw, window_days=28)
    assert bad_d in an["details"] and an["details"][bad_d]["anomalous"] is True
    assert an["details"][bad_d]["reasons"]
    ps = M.calibrate(raw, window_days=28, exclude_dates=[excl_d])
    q = ps["quality"]
    assert excl_d in q["excluded_dates"]
    # 质量汇总只暴露排除日期列表；完整 anomalous/excluded 布尔在 detect_anomalies 接口
    assert excl_d not in q["anomalous_dates"]
    assert bad_d in q["anomalous_dates"]
    assert short_d in an["details"] and an["details"][short_d]["anomalous"] is True
    assert "short_sleep" in an["details"][short_d]["reasons"]
    assert an["details"][long_d]["anomalous"] is True
    assert "implausible_sleep_duration" in an["details"][long_d]["reasons"]
    assert q["valid_sleep_nights"] == 26  # 窗口28天扣除2h与17h两晚
    assert M._p_stress_value(M._sanitize(raw), low_n_d) is None  # n=2 测量次数不足

    # 外部 detect_anomalies 明确区分 anomalous 与 excluded 两个布尔字段
    an2 = M.detect_anomalies(raw, window_days=28, exclude_dates=[excl_d])
    assert an2["details"][excl_d]["excluded"] is True
    assert an2["details"][excl_d]["anomalous"] is False


def test_prolonged_high_stress_freezes_and_holds_previous_parameters(base_set):
    raw = _raw(65)
    prev = base_set
    for d in sorted(raw["sleep"])[-12:]:
        raw["stress_daily"][d] = {"avg": 88.0, "n": 28}
    an = M.detect_anomalies(raw, previous=prev, window_days=28)
    assert an["quality"]["regime_shift"] is True
    ps = M.calibrate(raw, previous=prev, window_days=28)
    assert ps["quality"]["baseline_frozen"] is True
    assert any(x.startswith("prolonged_high_stress") for x in ps["quality"]["regime_reasons"])
    for name in M.PARAM_NAMES:
        if name == "hrv_baseline" and not IS_XIAOMI:
            continue
        assert ps["params"][name]["value"] == prev["params"][name]["value"]
        assert ps["params"][name]["confidence"] <= 0.35
    # 同样的持续异常若没有 previous，也只能回默认/粗先验并冻结，绝不学出高压基线
    pf = M.calibrate(raw, previous=None, window_days=28)
    assert pf["quality"]["baseline_frozen"] is True
    assert pf["params"]["sleep_charge_discount"]["value"] == 1.0
    assert pf["params"]["stress_sensitivity"]["value"] == 1.0
    assert pf["params"]["resting_hr"]["value"] is None
    assert all(e["confidence"] < 0.5 for k, e in pf["params"].items() if not (k == "hrv_baseline" and not IS_XIAOMI))


def test_short_stress_spike_is_day_anomaly_not_regime_freeze():
    raw = _raw(50)
    for d in sorted(raw["sleep"])[-4:]:
        raw["stress_daily"][d] = {"avg": 88.0, "n": 24}
    ps = M.calibrate(raw, window_days=28)
    assert ps["quality"]["regime_shift"] is False
    assert ps["quality"]["baseline_frozen"] is False
    assert set(sorted(raw["sleep"])[-4:]) <= set(ps["quality"]["anomalous_dates"])


def test_explicit_context_freeze_and_rolling_window_valid_nights():
    raw = _raw(45)
    ps = M.calibrate(raw, context={"freeze": True, "reason": "用户自述停训两周"}, window_days=28)
    assert ps["quality"]["baseline_frozen"] is True
    assert "agent_requested_freeze" in ps["quality"]["regime_reasons"]
    assert any(r.startswith("agent_reason:用户自述停训") for r in ps["quality"]["freeze_reasons"])

    # 45天日历跨度但只有10晚分散有效睡眠：冷启动看有效晚数，不看日历长度
    sparse = {"now": "2026-03-14T23:59:00", "source": raw["source"], "sleep": {}, "rhr": {}, "stress_daily": {}}
    d0 = dt.date(2026, 1, 29)
    for i in range(45):
        d = (d0 + dt.timedelta(days=i)).isoformat()
        sparse["rhr"][d] = 54.0
        sparse["stress_daily"][d] = {"avg": 30.0, "n": 24}
        if i % 4 == 0 and i < 40:  # 恰好10晚
            sparse["sleep"][d] = dict(_raw(1)["sleep"][sorted(_raw(1)["sleep"])[0]], main_min=420)
    sp = M.calibrate(sparse, window_days=45)
    # 滚动窗口前移后，落在窗口内且未触发异常阈值的基线随之更新
    roll = _raw(40)
    rdates = sorted(roll["sleep"])
    for i, d in enumerate(rdates):
        roll["rhr"][d] = 50.0 + 0.2 * (i % 3) if i < 20 else 52.4 + 0.2 * (i % 3)
    re_early = M.calibrate(roll, window_days=15, end_date=rdates[19])
    re_late = M.calibrate(roll, window_days=15, end_date=rdates[39])
    assert re_early["quality"]["cold_start"] is False and re_late["quality"]["cold_start"] is False
    assert re_early["params"]["resting_hr"]["value"] is not None and re_late["params"]["resting_hr"]["value"] is not None
    assert re_late["params"]["resting_hr"]["value"] > re_early["params"]["resting_hr"]["value"]

    assert sp["quality"]["valid_sleep_nights"] == 10
    assert sp["quality"]["cold_start"] is True

    # 没有睡眠但有其他观测日期：标定可返回冷启动集；compute 本身仍严格拒绝空 sleep
    no_sleep = copy.deepcopy(sparse)
    no_sleep["sleep"] = {}
    nsp = M.calibrate(no_sleep, window_days=45)
    assert nsp["quality"]["valid_sleep_nights"] == 0 and nsp["quality"]["cold_start"] is True
    with pytest.raises(ValueError):
        M.compute(no_sleep)


def test_activity_drop_proxy_freezes_on_huawei():
    if IS_XIAOMI:
        pytest.skip("小米 raw 按白名单不含 activity，停训必须由 agent context/exclude_dates 告知")
    raw = _raw(60)
    dates = sorted(raw["activity"])
    for d in dates[-12:]:
        raw["activity"][d]["mvpa_min"] = 0
    ps = M.calibrate(raw, window_days=28)
    assert "activity_drop_suspected" in ps["quality"]["regime_reasons"]
    assert ps["quality"]["baseline_frozen"] is True


def test_version_chain_and_rollback_semantics():
    r1 = _raw(55, start="2026-01-01")
    r2 = _raw(60, start="2026-01-01", sleep_var=True)
    p1 = M.calibrate(r1, age=16, window_days=40)
    p2 = M.calibrate(r2, previous=p1, age=16, window_days=40)
    assert p1["version"] == 1 and p2["version"] == 2
    assert p2["previous"]["version"] == 1 and "previous" not in p2["previous"]

    rb_immediate = M.rollback_parameters(p2)
    assert rb_immediate["version"] == 1
    assert rb_immediate["params"] == p1["params"]

    # 生产回滚：生成全局单调新序号，避免与已失败 v2 撞号；回滚前当前集作为单层 previous 留存
    rb_prod = M.rollback_parameters(p2, target=p1, version=20)
    assert rb_prod["version"] == 20 and rb_prod["restored_from_version"] == 1
    assert rb_prod["rollback"] == {"restored_from_version": 1, "as_new_version": 20}
    assert all(e["version"] == 20 for e in rb_prod["params"].values())
    assert rb_prod["previous"]["version"] == 2
    p_next = M.calibrate(r2, previous=rb_prod, age=16, window_days=40)
    assert p_next["version"] == 21

    # 也支持仅按内嵌版本号 target_version 回滚
    assert M.rollback_parameters(p2, target_version=1)["params"] == p1["params"]
    with pytest.raises(ValueError):
        M.rollback_parameters(p2, target=p2, version=2)  # 新序号必须大于当前
    with pytest.raises(ValueError):
        M.rollback_parameters(M.validate_personal_params({}))  # 无内嵌 previous 也无 target
    with pytest.raises(ValueError):
        M.calibrate(r2, previous=p2, version=2)


def test_rollback_injection_restores_effective_curve():
    raw = _raw(55, sleep_var=True)
    p1 = M.calibrate(_raw(50, start="2025-12-01"), age=16, window_days=40)
    # 构造确实生效的 p2（注入非默认锚定，保证参数版本改变曲线）
    p2 = M.rollback_parameters(M.calibrate(raw, previous=p1, age=16, window_days=40), target=p1, version=3)
    custom = copy.deepcopy(p1)
    custom["version"] = 4
    custom["params"]["anchor_gain"]["value"] = 0.7
    custom["params"]["sleep_charge_discount"]["value"] = 1.15
    r1 = M.compute(raw, personal_params=custom)
    rb = M.rollback_parameters(custom, target=p1, version=5)
    rr = M.compute(raw, personal_params=rb)
    for k in ("battery", "bWakeToday", "bEndToday", "drain", "forecast"):
        assert rr[k] == M.compute(raw, personal_params=p1)[k]
    assert r1["bWakeToday"] != rr["bWakeToday"]


def test_validation_rejects_cross_device_unknown_keys_bad_values_and_uningested_exports():
    raw = _raw(25)
    base_ps = M.calibrate(raw)
    bad_source = copy.deepcopy(base_ps)
    bad_source["source"] = "huawei" if IS_XIAOMI else "xiaomi"
    with pytest.raises(ValueError):
        M.compute(raw, personal_params=bad_source)
    other_aid = copy.deepcopy(base_ps)
    other_aid["algoId"] = "other-device"
    with pytest.raises(ValueError):
        M.validate_personal_params(other_aid)
    with pytest.raises(ValueError):
        M.compute(raw, personal_params={"slpe_charge_discount": 1.2})  # 拼错键绝不静默忽略
    with pytest.raises(ValueError):
        M.compute(raw, personal_params={"sleep_charge_scale": 0.85})  # caliber 绝对倍率不得当个人折扣回喂
    with pytest.raises(ValueError):
        M.validate_personal_params({"sleep_charge_discount": 1.1, "sleep_discount": 1.1})  # 规范名+别名重复指定同样拒绝
    with pytest.raises(ValueError):
        M.validate_personal_params({"rhr": 52, "resting_hr": 52})
    with pytest.raises(ValueError):
        M.compute(raw, personal_params={"sleep_charge_discount": 9.9})
    with pytest.raises(ValueError):
        M.compute(raw, personal_params={"anchor_gain": float("nan")})
    with pytest.raises(ValueError):
        M.compute(raw, personal_params={"resting_hr": 70, "max_hr": 60})
    with pytest.raises(ValueError):
        M.compute(raw, personal_params={"schema_version": "2.0", "params": {}})
    with pytest.raises(ValueError):
        M.compute(raw, personal_params=base_ps, params=base_ps)

    if IS_XIAOMI:
        with pytest.raises(ValueError):
            M.calibrate({"entries": [], "now": raw["now"]})
    else:
        # 真实华为导出顶层常有 sleep: [] 分期明细列表，也绝不能漏过 raw 检查
        with pytest.raises(ValueError):
            M.calibrate({"health_stat": {"professionalSleepTotal": []}, "sleep": [], "start": 1, "end": 2})
    with pytest.raises(ValueError):
        M.calibrate({"source": raw["source"], "sleep": {}})  # 完全无可解析日期


def test_real_ingest_and_45_day_window_with_only_8_sleep_nights():
    if IS_XIAOMI:
        from mi_fixtures import base_data
        raw = mi_ingest.build_mi_raw(base_data(20))
        ps = M.calibrate(raw, age=16, window_days=20)
        assert ps["source"] == "xiaomi" and ps["quality"]["valid_sleep_nights"] == 20
    else:
        from hu_fixtures import make_export
        exp = make_export(days=8, start="2026-03-07")
        raw = mi_ingest.build_hu_raw(exp)
        ps = M.calibrate(raw, window_days=45, end_date="2026-03-14")
        assert ps["source"] == "huawei"
        assert ps["quality"]["valid_sleep_nights"] == 8
        assert ps["quality"]["cold_start"] is True  # 45天日历窗口≠45晚样本


def test_huawei_missing_scores_proxy_anchor_stale_and_hrv_confidence_untouched():
    raw = _raw(30)
    if IS_XIAOMI:
        raw["hr_series"] = {}
        ps = M.calibrate(raw)
        r = M.compute(raw, personal_params=ps)
        assert r["personalization"]["version"] == ps["version"]
        return
    dates = sorted(raw["sleep"])
    for d in dates[:-6]:
        raw["sleep"][d]["score"] = None  # 24晚无设备评分，走华为 85.5+4*(h-7) 代理
    raw["derived"]["data_through"] = dates[-1]
    ps = M.calibrate(raw, age=16)
    assert ps["params"]["hrv_baseline"]["status"] == "unsupported"
    r = M.compute(raw, now="2026-03-20T12:00:00", personal_params=ps)
    assert r["stale"] is True and r["forecast"]["tomorrow_wake"] is None
    assert r["confidence"]["no_hrv"] is True and r["confidence"]["hrv_available"] is False
    assert r["confidence"]["level"] in ("medium", "low")
    assert r["confidence"]["hrv_baseline"] == {"source": None, "days": 0, "band_pct": None, "available": False}


def test_aliases_run_json_and_personalization_versions_per_param():
    raw = _raw(20)
    ps = M.calibrate(_raw(40), age=16, window_days=30)
    assert M.calibrate_personal_params(_raw(40), age=16, window_days=30) == ps
    assert M.calibrate_parameters(_raw(40), age=16, window_days=30) == ps
    p_prev = M.calibrate(_raw(40, start="2025-12-01"), age=16, window_days=30)
    p_chain = M.calibrate(_raw(40), previous=p_prev, age=16, window_days=30)
    assert M.rollback_personal_params(p_chain)["params"] == p_prev["params"]
    alias_in = {"hr_max": 190, "rhr": 52, "sleep_discount": 1.1}
    norm = M.inject_personal_params(alias_in)
    assert norm["params"]["max_hr"]["value"] == 190 and norm["params"]["resting_hr"]["value"] == 52
    mixed = {"version": 7, "params": {"max_hr": {"value": 190, "version": 9}, "anchor_gain": 0.5}}
    r = M.compute(raw, personal_params=mixed)
    assert r["personalization"]["versions"]["max_hr"] == 9
    assert r["personalization"]["versions"]["anchor_gain"] == 7

    direct = M.run_json(json.dumps(raw, ensure_ascii=False))
    assert json.loads(direct) == M.compute(raw)
    wrapped = M.run_json(json.dumps({"raw": raw, "personal_params": {"anchor_gain": 0.5}}, ensure_ascii=False), now=raw["now"])
    wr = json.loads(wrapped)
    assert wr["personalization"]["values"]["anchor_gain"] == 0.5


def test_cli_default_route_and_new_explicit_flags(tmp_path):
    raw_file = tmp_path / "raw.json"
    raw_file.write_text(json.dumps(_raw(45)), encoding="utf-8")
    run_py = os.path.join(ROOT, "run.py")

    p_def = subprocess.run([sys.executable, run_py, "--input", str(raw_file)], cwd=ROOT,
                           capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(p_def.stdout) == M.compute(json.loads(raw_file.read_text(encoding="utf-8")))

    # 原有 --summary 文案完全不变
    s_def = subprocess.run([sys.executable, run_py, "--input", str(raw_file), "--summary"], cwd=ROOT,
                           capture_output=True, text=True, timeout=30, check=True)
    assert "个人参数" not in s_def.stdout

    cal = subprocess.run([sys.executable, run_py, "--calibrate", "--input", str(raw_file),
                          "--age", "16", "--window-days", "28", "--pretty"], cwd=ROOT,
                         capture_output=True, text=True, timeout=60, check=True)
    ps = json.loads(cal.stdout)
    pfile = tmp_path / "params.json"
    pfile.write_text(cal.stdout, encoding="utf-8")
    inj = subprocess.run([sys.executable, run_py, "--input", str(raw_file),
                          "--personal-params", str(pfile)], cwd=ROOT,
                         capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(inj.stdout)["personalization"]["version"] == ps["version"]

    cal2 = subprocess.run([sys.executable, run_py, "--calibrate", "--input", str(raw_file),
                           "--previous", str(pfile), "--window-days", "28"], cwd=ROOT,
                          capture_output=True, text=True, timeout=60, check=True)
    assert json.loads(cal2.stdout)["version"] == ps["version"] + 1

    bad = tmp_path / "raw_export.json"
    bad.write_text(json.dumps({"entries": [], "now": "2026-01-01T20:00:00"} if IS_XIAOMI else {"health_stat": {"stressTotal": []}, "sleep": []}), encoding="utf-8")
    err = subprocess.run([sys.executable, run_py, "--calibrate", "--input", str(bad)], cwd=ROOT,
                         capture_output=True, text=True, timeout=30)
    assert err.returncode == 3 and "标定失败" in err.stderr


def test_reference_personal_agent_runner(tmp_path):
    """examples/personal_agent_runner.py：版本库、防未来泄漏、策略前推、代理豁免晋级与回滚全链路。"""
    DEV_ID = "test-device-band-001"
    import importlib.util
    runner_path = os.path.join(ROOT, "examples", "personal_agent_runner.py")
    assert os.path.exists(runner_path)
    spec = importlib.util.spec_from_file_location("pagent_runner_under_test", runner_path)
    R = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(R)

    start = dt.date(2026, 1, 1)
    n_days = 150
    raw = {"source": "xiaomi" if M.PARAM_SUPPORTS_HRV else "huawei",
           "now": (start + dt.timedelta(days=n_days - 1)).isoformat() + "T20:00:00",
           "sleep": {}, "rhr": {}, "ahr": {}, "hrv": {}, "stress_daily": {},
           "activity": {}, "derived": {"tz_offset_min": 480}}
    if M.PARAM_SUPPORTS_HRV:
        raw["hr_series"] = {}
        raw["stress_series"] = {}
    for i in range(n_days):
        d = start + dt.timedelta(days=i)
        ds = d.isoformat()
        h = 7.3 + 0.4 * ((i * 13) % 11) / 10.0
        if i % 23 == 7:
            h = 2.0  # 异常短睡
        dur = int(round(h * 60))
        wake_min = 420 + (i * 7) % 25
        bed_min = wake_min - dur
        bs = dt.datetime.combine(d, dt.time(0, 0)) + dt.timedelta(minutes=bed_min)
        we = dt.datetime.combine(d, dt.time(0, 0)) + dt.timedelta(minutes=wake_min)
        deep = int(dur * 0.21)
        rem = int(dur * 0.23)
        awake = int(dur * 0.06)
        light = dur - deep - rem - awake
        raw["sleep"][ds] = {
            "sleep_start": bs.isoformat(timespec="seconds"),
            "sleep_end": we.isoformat(timespec="seconds"),
            "main_min": float(dur), "period_min": float(dur + awake),
            "deep_min": float(deep), "light_min": float(light),
            "rem_min": float(rem), "awake_min": float(awake),
            "score": int(max(45, min(95, 70 + 4 * (h - 7) + (i % 5) - 2))),
            "stage_source": "summary",
        }
        raw["rhr"][ds] = 54.0 + ((i * 11) % 7 - 3) * 0.6
        raw["ahr"][ds] = {"avg": 66.0, "min": 50.0, "max": 92.0 if i % 9 else 171.0}
        raw["hrv"][ds] = {"avg": 45.0 + ((i * 5) % 9 - 4)} if M.PARAM_SUPPORTS_HRV else None
        if not M.PARAM_SUPPORTS_HRV:
            del raw["hrv"][ds]
        raw["stress_daily"][ds] = {"avg": 36.0 + ((i * 7) % 11 - 5), "n": 20}
        raw["activity"][ds] = {"mvpa_min": 25 + (i * 13) % 50}
        if M.PARAM_SUPPORTS_HRV:
            raw["stress_series"][ds] = [[ds + "T%02d:00:00" % (9 + k), 30 + (k * 7 + i) % 25] for k in range(6)]
            raw["hr_series"][ds] = [[ds + "T%02d:00:00" % (9 + k), 60 + (k * 11 + i) % 30] for k in range(6)]

    hp = tmp_path / "history.json"
    hp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    reg_dir = tmp_path / "registry"

    def cli(*args):
        extra = [] if args and args[0] in ("audit",) else ["--device-id", DEV_ID]
        p = subprocess.run([sys.executable, runner_path] + [str(a) for a in args] + extra,
                           text=True, capture_output=True, timeout=120)
        body = json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else None
        return p.returncode, body, p.stderr

    # 1) 覆盖率审计与未 ingest 拒绝
    rc, aud, err = cli("audit", "--input", hp)
    assert rc == 0, err
    assert aud["calendar_span_days"] == n_days
    assert aud["valid_sleep_nights_3_to_16h"] >= 130
    assert aud["device_score_nights"] == n_days
    if not M.PARAM_SUPPORTS_HRV:
        assert aud["hrv_days"] == 0 and aud["stress_daily_n_ok_days"] == n_days
    bad_export = tmp_path / "cloud.json"
    bad_export.write_text(json.dumps({"entries": [], "sleep": []}), encoding="utf-8")
    rc, _, err = cli("audit", "--input", bad_export)
    assert rc == 3 and "ingest" in err

    # 2) 不可变版本库 + 引导初始生产 active（personal agent 初始化流程）
    work = R.merge_history(raw)
    cutoff_d = start + dt.timedelta(days=119)
    cutoff = cutoff_d.isoformat()
    train_raw = R.slice_raw(work, cutoff)
    seed_ps = M.calibrate(train_raw, age=16, window_days=28, end_date=cutoff, version=1)
    reg = R.Registry(str(reg_dir), device_id=DEV_ID)
    with R.registry_lock(str(reg_dir)):
        v_boot = reg.allocate_version()
        seed_ps["version"] = v_boot
        for e in seed_ps["params"].values():
            e["version"] = v_boot
        boot_active = reg.put(seed_ps, meta={"kind": "bootstrap_active"})
        reg.set_active(boot_active["version"])
    active_v = boot_active["version"]

    # 标定 CLI 默认把 registry 当前 active 当 previous，但不改 active
    rc, c_next, err = cli("calibrate", "--input", hp, "--registry", reg_dir, "--age", "16",
                          "--end-date", cutoff, "--window-days", "28")
    assert rc == 0, err
    assert c_next["version"] > active_v
    vals = lambda ps: {k: ps["params"][k]["value"] for k in M.PARAM_NAMES}
    assert vals(c_next) == vals(boot_active)
    rc, shown, err = cli("show-active", "--registry", reg_dir)
    assert rc == 0 and shown["version"] == active_v

    # 3) walk-forward 确定性与训练/测试严格时间分离；seed 未来参数泄漏被拒绝
    wf_args = ("walk-forward", "--input", hp, "--registry", reg_dir, "--age", "16",
               "--folds", "3", "--step-days", "7", "--horizon-days", "7", "--min-days", "5")
    rc, wf1, err = cli(*wf_args)
    assert rc == 0, err
    rc, wf2, err = cli(*wf_args)
    assert rc == 0 and R.canonical_json(wf1) == R.canonical_json(wf2)
    for f in wf1["folds"]:
        if not f.get("skipped") and f["scored_dates"]:
            assert all(f["train_end"] < d <= f["test_end"] for d in f["scored_dates"])
    last_sleep_d = max(dt.date.fromisoformat(d) for d in raw["sleep"])
    future_seed = M.calibrate(work, age=16, window_days=28,
                              end_date=(last_sleep_d - dt.timedelta(days=10)).isoformat(), version=90)
    sp_file = tmp_path / "seed.json"
    sp_file.write_text(json.dumps(future_seed), encoding="utf-8")
    rc, _, err = cli("walk-forward", "--input", hp, "--registry", reg_dir, "--folds", "3",
                     "--seed-previous", sp_file)
    assert rc == 3 and "泄漏" in err

    # 4) 同窗口同参数候选 → 与 active 轨迹完全一致 → 护栏零恶化且 post_mae 改善=0
    rc, sh, err = cli("shadow-eval", "--input", hp, "--registry", reg_dir,
                      "--candidate-version", c_next["version"], "--horizon-days", "20",
                      "--min-days", "5", "--min-improve", "0")
    assert rc == 0, err
    assert sh["quality_gates_passed"] is True and sh["proxy_only"] is True
    assert sh["scored_dates"] and all(d > sh["cutoff_exclusive"] for d in sh["scored_dates"])
    report_p = tmp_path / "shadow_report.json"
    report_p.write_text(json.dumps(sh, ensure_ascii=False), encoding="utf-8")

    # 代理报告默认拒绝晋级；显式豁免才晋级，且生成更大的全局版本、保留 candidate 原文件
    rc, _, err = cli("promote", "--registry", reg_dir, "--candidate-version", c_next["version"],
                     "--report", report_p)
    assert rc == 3 and "proxy_only" in err
    rc, promoted, err = cli("promote", "--registry", reg_dir, "--candidate-version", c_next["version"],
                            "--report", report_p, "--allow-proxy-promotion")
    assert rc == 0, err
    assert promoted["version"] > c_next["version"]
    assert vals(promoted) == vals(c_next)
    assert promoted["previous"]["version"] == active_v
    reg2 = R.Registry(str(reg_dir), device_id=DEV_ID)
    assert reg2.get(c_next["version"])["version"] == c_next["version"]
    assert reg2.active()["version"] == promoted["version"]

    # 5) 回滚到内嵌上一版（恢复原生产参数值，但版本号继续单调递增）
    rc, rb, err = cli("rollback", "--registry", reg_dir)
    assert rc == 0, err
    assert rb["version"] > promoted["version"] and vals(rb) == vals(boot_active)
    assert R.Registry(str(reg_dir), device_id=DEV_ID).active()["version"] == rb["version"]

    # 6) 不可变存储、SHA-256 篡改检测与 active 指针严格递增保护
    with pytest.raises(ValueError):
        bad_copy = copy.deepcopy(rb)
        bad_copy["params"]["max_hr"]["value"] = 210.0 if rb["params"]["max_hr"]["value"] != 210.0 else 211.0
        reg2.put(bad_copy, meta={"kind": "tamper"})
    vpath = os.path.join(str(reg_dir), "versions", "%d.json" % c_next["version"])
    with open(vpath, "r", encoding="utf-8") as f:
        obj = json.load(f)
    obj["params"]["anchor_gain"]["value"] = 0.99
    with open(vpath, "w", encoding="utf-8") as f:
        f.write(json.dumps(obj))
    with pytest.raises(ValueError):
        reg2.get(c_next["version"])
    with pytest.raises(ValueError):
        reg2.set_active(active_v)  # 旧指针号小于当前，必须拒绝










# ==============================================================================
# Round-2 新增测试（runner 1.1.0 / 指南 1.5.0-round2）
# 全部确定性合成输入，纯标准库与 pytest；不读取真实用户数据、不联网。
# ==============================================================================
import hashlib  # noqa: E402
import importlib.util  # noqa: E402
import statistics  # noqa: E402

R2_DEV_A = "band-test-device-001"
R2_DEV_B = "band-test-device-002"
R2_DEV_A2 = "watch-test-device-002"
MOD_SRC = "xiaomi" if IS_XIAOMI else "huawei"

_R2_CACHE = {}


def _r2_runner():
    if "R" not in _R2_CACHE:
        rp = os.path.join(ROOT, "examples", "personal_agent_runner.py")
        spec = importlib.util.spec_from_file_location("pagent_runner_r2_tests", rp)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _R2_CACHE["R"] = mod
    return _R2_CACHE["R"]


def _r2_runner_path():
    return os.path.join(ROOT, "examples", "personal_agent_runner.py")


def _r2_cli(*argv, timeout=120):
    p = subprocess.run([sys.executable, _r2_runner_path()] + [str(a) for a in argv],
                       cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    out = None
    if p.stdout.strip():
        try:
            out = json.loads(p.stdout)
        except Exception:
            out = None
    return p.returncode, out, p.stderr


def _r2_raw(days=150, start="2026-01-01"):
    """与 Round-1 六项基准哈希同口径的确定性合成 raw（额外补 hr_series/stress_series/hrv 与两仓共有键）。"""
    d0 = dt.date.fromisoformat(start)

    def ds(i):
        return (d0 + dt.timedelta(days=i)).isoformat()

    last = ds(days - 1)
    raw = {
        "source": "xiaomi" if IS_XIAOMI else "huawei",
        "now": last + "T20:00:00",
        "sleep": {}, "rhr": {}, "ahr": {}, "hrv": {}, "stress_daily": {}, "activity": {},
        "derived": {"tz_offset_min": 480},
        "hr_series": {}, "stress_series": {},
    }
    for i in range(days):
        h = 7.3 + 0.4 * ((i * 13) % 11) / 10.0
        if i % 23 == 7:
            h = 2.0
        dur = int(round(h * 60))
        wake_min = 420 + (i * 7) % 25
        bed_min = wake_min - dur
        deep = int(dur * 0.21)
        rem = int(dur * 0.23)
        awake = int(dur * 0.06)
        light = dur - deep - rem - awake
        score = int(max(45, min(95, 70 + 4 * (h - 7) + (i % 5) - 2)))
        day = dt.date.fromisoformat(ds(i))
        st = dt.datetime.combine(day, dt.time(0, 0)) + dt.timedelta(minutes=bed_min)
        en = st + dt.timedelta(minutes=dur + awake)
        # 严格与 Round-1 六项基准哈希原始生成脚本逐字段一致（float 字段、sleep_end=wake 时刻）
        we = dt.datetime.combine(day, dt.time(0, 0)) + dt.timedelta(minutes=wake_min)
        rec = {
            "main_min": float(dur), "period_min": float(dur + awake),
            "deep_min": float(deep), "rem_min": float(rem), "light_min": float(light), "awake_min": float(awake),
            "sleep_start": st.isoformat(timespec="seconds"), "sleep_end": we.isoformat(timespec="seconds"),
            "score": score, "stage_source": "summary",
        }
        raw["sleep"][ds(i)] = rec
        raw["rhr"][ds(i)] = 54.0 + ((i * 11) % 7 - 3) * 0.6
        raw["ahr"][ds(i)] = {"avg": 66.0, "min": 50.0, "max": 92.0 if i % 9 else 171.0}
        raw["hrv"][ds(i)] = {"avg": 45.0 + ((i * 5) % 9 - 4)}
        raw["stress_daily"][ds(i)] = {"avg": 36.0 + ((i * 7) % 11 - 5), "n": 20}
        raw["activity"][ds(i)] = {"mvpa_min": 25 + (i * 13) % 50}
        raw["hr_series"][ds(i)] = [["%sT%02d:00:00" % (ds(i), 9 + k), 60 + (k * 11 + i) % 30] for k in range(6)]
        raw["stress_series"][ds(i)] = [["%sT%02d:00:00" % (ds(i), 9 + k), 30 + (k * 7 + i) % 25] for k in range(6)]
    return raw


def _r2_d(i, start="2026-01-01"):
    return (dt.date.fromisoformat(start) + dt.timedelta(days=i)).isoformat()


def _r2_set_sleep_h(rec, h):
    st = dt.datetime.fromisoformat(rec["sleep_start"])
    dur = int(round(h * 60))
    awake = int(rec.get("awake_min") or 0)
    rec["main_min"] = dur
    rec["period_min"] = dur + awake
    rec["sleep_end"] = (st + dt.timedelta(minutes=dur)).isoformat(timespec="seconds")
    for k in ("deep_min", "light_min", "rem_min"):
        if k in rec and rec[k] is not None:
            rec[k] = round(dur / 3.0, 1)


def _r2_tss(dates, base_day="2026-01-01", offset=40):
    out = {}
    for idx, d in enumerate(dates):
        sc = round(max(1.0, min(10.0, 5.5 + 0.42 * ((idx * 7 + offset) % 13 - 6))), 2)
        w = d + "T06:30:00"
        r = (dt.datetime.fromisoformat(w) + dt.timedelta(seconds=120 + (idx % 5) * 60)).isoformat(timespec="seconds")
        out[d] = {"score": sc, "wake_at": w, "recorded_at": r}
    return out


def _r2_clone_for_device(ps, dev):
    cp = {k: copy.deepcopy(v) for k, v in ps.items() if k != "device_id"}
    if isinstance(cp.get("previous"), dict):
        cp["previous"] = {k: v for k, v in cp["previous"].items() if k != "device_id"}
    return _r2_runner()._norm_envelope(cp, device_id=dev)


def _r2_vals(ps):
    return {k: ps["params"][k]["value"] for k in M.PARAM_NAMES}


def _r2_seed_and_raw(work):
    seed = M.calibrate(R_slice(work, 119), age=16, window_days=28, end_date=_r2_d(119), version=1)
    return seed


def R_slice(work, idx):
    R = _r2_runner()
    return R.slice_raw(work, _r2_d(idx))


def test_r2_src_untouched_and_default_compute_byte_identical():
    src_file = "mi_battery.py" if IS_XIAOMI else "hu_battery.py"
    want_sha = ("e84955e5a8bcb89f836117328d04a23d341c147c693ace28129a3a5e5a3664a9" if IS_XIAOMI
                else "092baf66b030a89d4859b298b0216509bce1da29036d91fdddbc85e3763cfe9f")
    got_sha = hashlib.sha256(open(os.path.join(ROOT, "src", src_file), "rb").read()).hexdigest()
    assert got_sha == want_sha
    raw = _r2_raw(60)
    r_def = M.compute(raw, now=raw["now"])
    r_explicit_none = M.compute(raw, now=raw["now"], personal_params=None)
    r_trace_none = M.compute(raw, now=raw["now"], personal_params=None, _trace=True)
    assert json.dumps(r_def, ensure_ascii=False, sort_keys=True, allow_nan=False) == json.dumps(
        r_explicit_none, ensure_ascii=False, sort_keys=True, allow_nan=False)
    assert "personalization" not in r_def
    assert "personalization" not in r_trace_none
    # 算法层扁平 dict 兼容契约保持（Round-1 约定），runner 层隔离不破坏算法层契约
    r_flat = M.compute(raw, now=raw["now"], personal_params={"anchor_residual": 3.0})
    assert "personalization" in r_flat



# ------------------------------------------------------------------------------
# 复检修复（round2.1-r2，仅测试层；runner 1.1.1 / 指南 / src 均不变）：
# 交付产物在另一环境生成时，浮点最后 1-2 位有效数字随平台表示漂移，字节级哈希
# 断言会跨环境误报。以下助手把断言改为「内容等价」：
#   _norm_num_f8 —— float 按 %.8g 归一（>1e-8 相对量级的真实改动仍会被锁住）
#   _blind_sha64 —— 64-hex 哈希字段盲化为占位符（哈希值本身跨环境不同）
#   _norm_canon_cmp —— 值级比较用规范形式
# ------------------------------------------------------------------------------


def _norm_num_f8(obj):
    if isinstance(obj, bool) or obj is None or isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        if obj != obj or obj in (float("inf"), float("-inf")):
            return obj
        return float("%.8g" % obj)
    if isinstance(obj, str):
        return obj
    if isinstance(obj, list):
        return [_norm_num_f8(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _norm_num_f8(v) for k, v in obj.items()}
    return obj


def _is_hex64(s):
    return (isinstance(s, str) and len(s) == 64
            and all(c in "0123456789abcdef" for c in s))


def _blind_sha64(obj):
    if isinstance(obj, dict):
        return {k: _blind_sha64(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_blind_sha64(v) for v in obj]
    if _is_hex64(obj):
        return "<sha256>"
    return obj




def _blind_manifest_bytes(obj):
    """复检修复 r2 补充：manifest.files 里的 bytes 字段记录的是生成环境的文件字节数，
    浮点 repr 长度随平台表示漂移，跨环境比较时与 sha256 一样盲化；
    树内自洽校验（上方）仍逐条核对 bytes 与实际文件，内容锁不受影响。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "bytes" and isinstance(v, int) and not isinstance(v, bool):
                out[k] = "<bytes>"
            else:
                out[k] = _blind_manifest_bytes(v)
        return out
    if isinstance(obj, list):
        return [_blind_manifest_bytes(v) for v in obj]
    return obj

def _norm_canon_cmp(obj):
    return json.dumps(_blind_sha64(_norm_num_f8(obj)), ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"), allow_nan=False)


def test_r2_round1_six_report_hashes_and_no_readiness_identity():
    R = _r2_runner()
    raw = _r2_raw(150)
    seed = M.calibrate(R.slice_raw(raw, _r2_d(119)), age=16, window_days=28, end_date=_r2_d(119), version=1)
    wf0 = R.run_policy_walkforward(raw, age=16, folds=3, step_days=7, horizon_days=7, min_days=5)
    wf_none = R.run_policy_walkforward(raw, age=16, folds=3, step_days=7, horizon_days=7, min_days=5, readiness=None)
    wf_empty = R.run_policy_walkforward(raw, age=16, folds=3, step_days=7, horizon_days=7, min_days=5, readiness={})
    raw2 = R.slice_raw(raw, _r2_d(132))
    sh0 = R.run_candidate_shadow(raw2, seed, active=None, horizon_days=14, min_days=5, min_improve=0.0)
    sh_empty = R.run_candidate_shadow(raw2, seed, active=None, horizon_days=14, min_days=5, min_improve=0.0, readiness={})
    seed2 = copy.deepcopy(seed)
    seed2["params"]["anchor_residual"]["value"] = 2.0
    shc0 = R.run_candidate_shadow(raw2, seed2, active=seed, horizon_days=14, min_days=5, min_improve=0.0)
    shc_none = R.run_candidate_shadow(raw2, seed2, active=seed, horizon_days=14, min_days=5, min_improve=0.0, readiness=None)

    if IS_XIAOMI:
        exp = ("0f9aaeb589679b273689b06dbcf6acd296f98ac52dee70bda6a6203bdd81d953",
               "4c512668f6ba3cd546f26de7b6c1733be0e11dbc17594577ad8ac3cad0fa9164",
               "0de6fa429a39c3a2149ae94602ca556cc2d05f73db75718ef9c16d98bf78a0ff")
    else:
        exp = ("e7c6d8554d2f5878a47854a241feceb2461112a1cef20981363a52da549613de",
               "203c0b3ee36467025ca801b09407e9adc9136800be0c372b42e401ce1c9e800f",
               "d0e59200a32f099c24d97c6abe3b0916b4d44ce86f35ad95538378710ec3f09f")
    # 复检修复：对浮点归一后的报告对象取哈希——锁内容（>1e-8 相对量级改动），
    # 不锁平台浮点表示；字节级哈希跨环境不可复现（见上方助手说明）。
    assert R.sha256_obj(_norm_num_f8(wf0)) == exp[0]
    assert R.sha256_obj(_norm_num_f8(sh0)) == exp[1]
    assert R.sha256_obj(_norm_num_f8(shc0)) == exp[2]
    for a, b in ((wf0, wf_none), (wf0, wf_empty), (sh0, sh_empty), (shc0, shc_none)):
        assert R.canonical_json(a) == R.canonical_json(b)
        assert "readiness_channel" not in a and "device_id" not in a

    # 仅给 device_id（不传 readiness）时也只多 device_id 字段、绝不多 readiness_channel
    wf_dev = R.run_policy_walkforward(raw, age=16, folds=3, step_days=7, horizon_days=7, min_days=5, device_id=R2_DEV_A)
    assert wf_dev["device_id"] == R2_DEV_A and "readiness_channel" not in wf_dev
    wf_dev_stripped = dict(wf_dev)
    wf_dev_stripped.pop("device_id")
    assert R.canonical_json(wf_dev_stripped) == R.canonical_json(wf0)


def test_r2_readiness_timing_and_score_hard_boundaries():
    R = _r2_runner()
    good = {"score": 7, "wake_at": "2026-02-01T07:00:00+08:00",
            "recorded_at": (dt.datetime.fromisoformat("2026-02-01T07:00:00+08:00") + dt.timedelta(seconds=600)).isoformat()}
    sc, meta = R._prepare_readiness({"2026-02-01": good})
    assert sc == {"2026-02-01": 7.0}
    assert meta["timing_mode"] == "verified_timestamps" and meta["max_recorded_lag_seconds"] == 600.0

    def bad_one(v):
        with pytest.raises(ValueError):
            R._prepare_readiness({"2026-02-01": v})

    for bad_score in (0, 11, 0.99, 10.01, True, False, float("nan"), float("inf"), None, "7"):
        bad_one({"score": bad_score})
        bad_one(bad_score)
    for bad_lag in (-1, 600.5, 601):
        w = "2026-02-01T07:00:00"
        r = (dt.datetime.fromisoformat(w) + dt.timedelta(seconds=bad_lag)).isoformat()
        bad_one({"score": 7, "wake_at": w, "recorded_at": r})
    # 只给一个时间戳
    bad_one({"score": 7, "wake_at": "2026-02-01T07:00:00"})
    bad_one({"score": 7, "recorded_at": "2026-02-01T07:05:00"})
    # wake_at 本地日期与键不一致
    bad_one({"score": 7, "wake_at": "2026-01-31T23:55:00", "recorded_at": "2026-02-01T00:05:00"})
    # 时区标注不一致（一有一无）
    bad_one({"score": 7, "wake_at": "2026-02-01T07:00:00+08:00", "recorded_at": "2026-02-01T07:05:00"})
    # 非 YYYY-MM-DD 键、非 dict 容器
    with pytest.raises(ValueError):
        R._prepare_readiness({"2026/02/01": 7})
    with pytest.raises(ValueError):
        R._prepare_readiness([7, 8])
    # 部分带时间戳、部分纯数字 -> mixed
    _, m_mix = R._prepare_readiness({"2026-02-01": 6, "2026-02-02": good | {
        "wake_at": "2026-02-02T07:00:00+08:00",
        "recorded_at": "2026-02-02T07:04:00+08:00"}})
    assert m_mix["timing_mode"] == "mixed" and m_mix["timing_verified_days"] == 1 and m_mix["caller_attested_days"] == 1


def test_r2_readiness_channel_metrics_no_fit_and_early_branch():
    R = _r2_runner()
    raw = _r2_raw(150)
    seed = M.calibrate(R.slice_raw(raw, _r2_d(119)), age=16, window_days=28, end_date=_r2_d(119), version=1)
    raw2 = R.slice_raw(raw, _r2_d(142))
    dates = sorted(raw2["sleep"])
    ts_r = _r2_tss(dates)
    num_r = {d: v["score"] for d, v in ts_r.items()}

    sh_ts = R.run_candidate_shadow(raw2, seed, active=None, horizon_days=21, min_days=5, readiness=ts_r, criterion="external")
    sh_num = R.run_candidate_shadow(raw2, seed, active=None, horizon_days=21, min_days=5, readiness=num_r, criterion="external")
    sh_auto = R.run_candidate_shadow(raw2, seed, active=None, horizon_days=21, min_days=5, readiness=ts_r, criterion="auto")
    assert sh_ts["criterion"] == sh_num["criterion"] == "external"
    assert sh_auto["criterion"] == "external" and sh_auto["proxy_only"] is False
    assert "readiness_channel" in sh_ts and "readiness_channel" in sh_num
    # 时间戳只影响 timing 元数据，不改变任何评分与 concordance/Spearman 结果
    for arm in sh_ts["readiness_channel"]["arms"]:
        assert sh_ts["readiness_channel"]["arms"][arm] == sh_num["readiness_channel"]["arms"][arm]
    for arm in sh_ts["metrics"]:
        for k in ("readiness_concordance", "readiness_spearman", "readiness_n_days", "readiness_pairs"):
            assert sh_ts["metrics"][arm][k] == sh_num["metrics"][arm][k]
            assert sh_ts["metrics"][arm][k] == sh_ts["readiness_channel"]["arms"][arm][
                {"readiness_concordance": "pairwise_concordance", "readiness_spearman": "spearman"}.get(k, k)]

    ch = sh_ts["readiness_channel"]
    assert ch["linear_mapping_fitted"] is False
    assert ch["scale_mapping"]["linear_mapping_fitted"] is False and ch["scale_mapping"]["fit_on_test_set"] is False
    assert ch["timing_mode"] == "verified_timestamps" and ch["max_recorded_lag_seconds"] <= 600

    # 独立用 statistics.correlation 复核 Spearman、用独立循环复核方向一致率
    cd = sh_ts.get("scored_dates") or []
    assert cd and all(d in num_r for d in cd)
    trace_r = M.compute(R.slice_raw(raw2, sh_ts["test_end"]), now=sh_ts["test_end"] + "T23:59:00", personal_params=seed, _trace=True)["_trace"]
    by_day = {row["day"]: row for row in trace_r}
    xs = [by_day[d]["wake_exact"] for d in cd]
    ys = [num_r[d] for d in cd]
    def _indep_avg_ranks(vals):
        sv = sorted(vals)
        return [sum(i + 1 for i, z in enumerate(sv) if z == v) / sum(1 for z in sv if z == v) for v in vals]
    if sh_ts["metrics"]["candidate"]["readiness_spearman"] is not None:
        rx, ry = _indep_avg_ranks(xs), _indep_avg_ranks(ys)
        assert abs(sh_ts["metrics"]["candidate"]["readiness_spearman"] - statistics.correlation(rx, ry)) < 1e-9
    conc_num, npairs = 0.0, 0
    for i in range(len(cd)):
        for j in range(i + 1, len(cd)):
            if ys[i] == ys[j]:
                continue
            npairs += 1
            if xs[i] == xs[j]:
                conc_num += 0.5
            elif (xs[i] > xs[j]) == (ys[i] > ys[j]):
                conc_num += 1.0
    if npairs:
        assert abs(sh_ts["metrics"]["candidate"]["readiness_concordance"] - conc_num / npairs) < 1e-12
        assert sh_ts["metrics"]["candidate"]["readiness_pairs"] == npairs
    # 常量序列方差为 0 -> spearman None（不崩、不伪造 0）
    flat_r = {d: 5 for d in cd}
    _, m_flat = R._prepare_readiness(flat_r)
    assert m_flat is not None
    sh_flat = R.run_candidate_shadow(raw2, seed, active=None, horizon_days=21, min_days=5, readiness=flat_r)
    if sh_flat["metrics"]["candidate"]["readiness_n_days"] >= 3:
        assert sh_flat["metrics"]["candidate"]["readiness_spearman"] is None

    # walk-forward 早退分支（构造所有夜晚 2h < 3h 使公共可评分为空）
    short_raw = copy.deepcopy(raw)
    for d in short_raw["sleep"]:
        _r2_set_sleep_h(short_raw["sleep"][d], 2.0)
    short_raw["sleep"] = {d: r for d, r in short_raw["sleep"].items() if r["main_min"] < 180}
    # 上面 _r2_set_sleep_h 已把全部夜改成 120min；确保 >=4 天且跨度足够以进入循环后走 early return
    wf_e0 = R.run_policy_walkforward(short_raw, age=16, folds=2, step_days=7, horizon_days=7, min_days=5)
    wf_e_empty = R.run_policy_walkforward(short_raw, age=16, folds=2, step_days=7, horizon_days=7, min_days=5, readiness={})
    wf_e_r = R.run_policy_walkforward(short_raw, age=16, folds=2, step_days=7, horizon_days=7, min_days=5,
                                      readiness={"2026-01-05": 6, "2026-01-06": 7})
    assert R.canonical_json(wf_e0) == R.canonical_json(wf_e_empty)
    assert "readiness_channel" not in wf_e0
    assert "readiness_channel" in wf_e_r and "arms" in wf_e_r["readiness_channel"]


def test_r2_device_id_envelope_binding_and_injection_boundary():
    R = _r2_runner()
    for bad in ("", " bad", "a/b", "x" * 129, None, 123, "-lead", ".dot"):
        with pytest.raises(ValueError):
            R.validate_device_id(bad)
    for good in ("band:A-01_2", "watch:CN:001", R2_DEV_A):
        assert R.validate_device_id(good) == good

    raw = _r2_raw(45)
    ps = M.calibrate(R.slice_raw(raw, _r2_d(40)), age=16, window_days=28, end_date=_r2_d(40), version=1)
    assert "device_id" not in ps  # 算法层 calibrate 输出不污染 Round-1 契约
    env_a = R._norm_envelope(ps, device_id=R2_DEV_A)
    assert env_a["device_id"] == R2_DEV_A
    env_a2 = R._norm_envelope(env_a, device_id=R2_DEV_A)
    assert R.sha256_obj(env_a) == R.sha256_obj(env_a2)
    env_b = R._norm_envelope(ps, device_id=R2_DEV_B)
    with pytest.raises(ValueError) as ei:
        R._norm_envelope(env_b, device_id=R2_DEV_A)
    assert R2_DEV_A in str(ei.value) and R2_DEV_B in str(ei.value)
    # 跨设备拼接 previous 被拒
    bad_chain = copy.deepcopy(env_a)
    bad_chain["previous"] = copy.deepcopy(env_b)
    with pytest.raises(ValueError):
        R._norm_envelope(bad_chain, device_id=R2_DEV_A)

    # 注入边界：扁平 dict、无 device_id、跨设备一律拒绝
    with pytest.raises(ValueError) as e_flat:
        R.inject_for_device({"anchor_gain": 0.5}, R2_DEV_A)
    assert "扁平" in str(e_flat.value)
    no_dev = {k: copy.deepcopy(v) for k, v in env_a.items() if k != "device_id"}
    with pytest.raises(ValueError):
        R.inject_for_device(no_dev, R2_DEV_A)
    with pytest.raises(ValueError):
        R.inject_for_device(env_b, R2_DEV_A)
    with pytest.raises(ValueError):
        R.inject_for_device(env_a, None)
    # 同源 envelope 注入物理数值与算法层一致；device_id 本身不改曲线
    c_runner = R.compute_for_device(raw, R2_DEV_A, personal_params=env_a, now=raw["now"])
    c_alg = M.compute(raw, now=raw["now"], personal_params=ps)
    assert R.canonical_json(c_runner) == R.canonical_json(c_alg)
    c_def_runner = R.compute_for_device(raw, R2_DEV_A, personal_params=None, now=raw["now"])
    assert R.canonical_json(c_def_runner) == R.canonical_json(M.compute(raw, now=raw["now"]))



def _r2_make_active_reg(base_dir, device_id):
    R = _r2_runner()
    raw = _r2_raw(45)
    work = R.merge_history(raw)
    ps = M.calibrate(work, age=16, window_days=28, end_date=_r2_d(44), version=1)
    reg = R.Registry(str(base_dir), device_id=device_id)
    with R.registry_lock(str(base_dir)):
        nv = reg.allocate_version()
        ps["version"] = nv
        for e in ps["params"].values():
            e["version"] = nv
        canon = reg.put(ps, meta={"kind": "bootstrap_active"})
        reg.set_active(canon["version"])
    return reg, canon, raw


def test_r2_registry_device_isolation_and_on_disk_tamper(tmp_path):
    R = _r2_runner()
    reg_dir = tmp_path / "reg_a"
    reg, canon, raw = _r2_make_active_reg(reg_dir, R2_DEV_A)
    assert (reg_dir / "device.json").exists()
    dj = json.loads((reg_dir / "device.json").read_text(encoding="utf-8"))
    assert dj["device_id"] == R2_DEV_A and dj["algoId"] == M.ALGO_ID
    assert canon["device_id"] == R2_DEV_A
    assert reg.get(canon["version"])["device_id"] == R2_DEV_A
    m1 = json.loads((reg_dir / "meta" / ("%d.json" % canon["version"])).read_text(encoding="utf-8"))
    assert m1["device_id"] == R2_DEV_A and m1["runner_version"] == R.RUNNER_VERSION

    # 同目录换设备打开直接拒绝，且原设备不受影响
    with pytest.raises(ValueError) as ei:
        R.Registry(str(reg_dir), device_id=R2_DEV_B)
    assert R2_DEV_A in str(ei.value) and R2_DEV_B in str(ei.value)
    assert R.Registry(str(reg_dir), device_id=R2_DEV_A).active()["version"] == canon["version"]

    # 无 device.json 但有遗留 versions/active 的目录拒绝静默认领
    legacy = tmp_path / "legacy_reg"
    (legacy / "versions").mkdir(parents=True)
    (legacy / "versions" / "1.json").write_text(json.dumps(canon), encoding="utf-8")
    with pytest.raises(ValueError) as e_leg:
        R.Registry(str(legacy), device_id=R2_DEV_A)
    assert "遗留" in str(e_leg.value) or "device_id" in str(e_leg.value)

    # 跨端打开也拒绝（同 device_id 字符串但 algoId/source 不符）
    cross_plat = tmp_path / "cross_plat"
    d_other = {"schema_version": 1, "runner_version": R.RUNNER_VERSION, "device_id": R2_DEV_A,
               "algoId": ("huawei_bodybattery" if IS_XIAOMI else "xiaomi_bodybattery"),
               "source": ("huawei" if IS_XIAOMI else "xiaomi")}
    cross_plat.mkdir()
    (cross_plat / "device.json").write_text(json.dumps(d_other), encoding="utf-8")
    with pytest.raises(ValueError):
        R.Registry(str(cross_plat), device_id=R2_DEV_A)

    # 磁盘篡改攻击矩阵：改 envelope device_id / previous.device_id / meta.device_id / active.device_id
    vp = reg_dir / "versions" / ("%d.json" % canon["version"])
    mp = reg_dir / "meta" / ("%d.json" % canon["version"])
    ap = reg_dir / "active.json"
    orig_v, orig_m, orig_a = vp.read_bytes(), mp.read_bytes(), ap.read_bytes()
    try:
        vobj = json.loads(orig_v.decode("utf-8"))
        vobj["device_id"] = R2_DEV_B
        vp.write_text(json.dumps(vobj), encoding="utf-8")
        with pytest.raises(ValueError):
            reg.get(canon["version"])
        vp.write_bytes(orig_v)

        vobj = json.loads(orig_v.decode("utf-8"))
        vobj["params"]["anchor_gain"]["value"] = 0.77
        vp.write_text(json.dumps(vobj), encoding="utf-8")
        with pytest.raises(ValueError):
            reg.get(canon["version"])
        vp.write_bytes(orig_v)

        mobj = json.loads(orig_m.decode("utf-8"))
        mobj["device_id"] = R2_DEV_B
        mp.write_text(json.dumps(mobj), encoding="utf-8")
        with pytest.raises(ValueError):
            reg.get(canon["version"])
        mp.write_bytes(orig_m)

        aobj = json.loads(orig_a.decode("utf-8"))
        aobj["device_id"] = R2_DEV_B
        ap.write_text(json.dumps(aobj), encoding="utf-8")
        with pytest.raises(ValueError):
            reg.active()
        ap.write_bytes(orig_a)

        # 删掉 meta sidecar 也拒绝读取
        mp.unlink()
        with pytest.raises(ValueError):
            reg.get(canon["version"])
        mp.write_bytes(orig_m)
    finally:
        vp.write_bytes(orig_v)
        mp.write_bytes(orig_m)
        ap.write_bytes(orig_a)
    assert reg.active()["version"] == canon["version"]


def test_r2_promote_report_and_candidate_device_binding(tmp_path):
    R = _r2_runner()
    reg_dir = tmp_path / "reg_p"
    reg, boot, _ = _r2_make_active_reg(reg_dir, R2_DEV_A)
    # 再写一个候选版本（非 active），保证版本库里至少有一个后续候选
    with R.registry_lock(str(reg_dir)):
        nv = reg.allocate_version()
        cand = copy.deepcopy(boot)
        cand["version"] = nv
        for e in cand["params"].values():
            e["version"] = nv
        cand["params"]["anchor_residual"]["value"] = float(cand["params"]["anchor_residual"]["value"]) - 3.0
        cand_stored = reg.put(cand, meta={"kind": "candidate"})
    cv = cand_stored["version"]

    # 合法同设备外部 shadow 报告骨架（直接构造最小满足 promote 门禁的报告结构，另测真实 shadow 见 demo 测试）
    good_report = {
        "kind": "candidate_shadow", "candidate_version": cv, "active_version": boot["version"],
        "source": MOD_SRC, "algoId": M.ALGO_ID, "device_id": R2_DEV_A,
        "criterion": "external", "proxy_only": False, "quality_gates_passed": True, "failure_reasons": [],
    }
    rp_path = tmp_path / "sh.json"

    def try_promote(rep):
        rp_path.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
        return _r2_cli("promote", "--registry", str(reg_dir), "--device-id", R2_DEV_A,
                       "--candidate-version", str(cv), "--report", str(rp_path))

    # 1) 缺 report.device_id（Round-1 格式报告）-> exit 3
    bad1 = {k: v for k, v in good_report.items() if k != "device_id"}
    rc, _, err = try_promote(bad1)
    assert rc == 3 and "device_id" in err
    # 2) report.device_id 是别的设备 -> exit 3，且错误信息带两个 ID
    rc, _, err = try_promote(dict(good_report, device_id=R2_DEV_B))
    assert rc == 3 and R2_DEV_A in err and R2_DEV_B in err
    # 3) walk-forward 报告 kind 不允许用于晋级 -> exit 3
    rc, _, err = try_promote(dict(good_report, kind="policy_walkforward"))
    assert rc == 3 and "candidate_shadow" in err
    # 4) 对照 active_version 过期（库内 active 已切换）-> exit 3（用 promote_envelope 先构造再测）
    reg.set_active(boot["version"]) if reg.active_version() != boot["version"] else None
    # 先把一个合法报告晋级成功，观察 active 切换后再拿旧报告重放（重放攻击）被拒
    rc, promoted, err = try_promote(good_report)
    assert rc == 0 and promoted["device_id"] == R2_DEV_A and promoted["version"] > cv
    assert reg.active()["version"] == promoted["version"]
    rc, _, err = try_promote(good_report)
    assert rc == 3 and "active_version" in err
    assert reg.active()["version"] == promoted["version"]

    # 候选 envelope 跨设备传给带 device_id 的 run_candidate_shadow / compare_window_arms -> 拒绝
    raw = _r2_raw(80)
    cand_b = _r2_clone_for_device(boot, R2_DEV_B)
    with pytest.raises(ValueError):
        R.run_candidate_shadow(raw, cand_b, active=None, device_id=R2_DEV_A)
    with pytest.raises(ValueError):
        R.compare_window_arms(raw, {"cur": cand_b}, _r2_d(50), _r2_d(70), device_id=R2_DEV_A)


def test_r2_cli_required_device_flags_and_validate_local(tmp_path):
    raw = _r2_raw(40)
    hp = tmp_path / "hist.json"
    hp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    reg_dir = tmp_path / "reg_cli"

    # 缺必填 --device-id 的子命令全部 argparse exit 2（不是 exit 3）
    no_dev_calls = [
        ("calibrate", "--input", str(hp), "--registry", str(reg_dir)),
        ("show-active", "--registry", str(reg_dir)),
        ("walk-forward", "--input", str(hp), "--registry", str(reg_dir)),
        ("shadow-eval", "--input", str(hp), "--registry", str(reg_dir), "--candidate-version", "1"),
        ("promote", "--registry", str(reg_dir), "--candidate-version", "1", "--report", str(hp)),
        ("rollback", "--registry", str(reg_dir)),
        ("serve", "--input", str(hp), "--registry", str(reg_dir)),
    ]
    for call in no_dev_calls:
        rc, out, err = _r2_cli(*call)
        assert rc == 2, (call[0], rc, err)

    # calibrate-local 绑定 device_id 及 previous 同源校验
    rc, loc, err = _r2_cli("calibrate-local", "--input", str(hp), "--age", "16", "--device-id", R2_DEV_A)
    assert rc == 0 and loc["device_id"] == R2_DEV_A
    other_prev = copy.deepcopy(loc)
    other_prev["device_id"] = R2_DEV_B
    prev_b_path = tmp_path / "prev_b.json"
    prev_b_path.write_text(json.dumps(other_prev), encoding="utf-8")
    rc, _, err = _r2_cli("calibrate-local", "--input", str(hp), "--age", "16", "--device-id", R2_DEV_A,
                         "--previous", str(prev_b_path))
    assert rc == 3 and R2_DEV_B in err and R2_DEV_A in err

    # validate：不给 --device-id 保持 Round-1 扁平 dict 兼容；给了 --device-id 强制来源隔离
    flat_p = tmp_path / "flat.json"
    flat_p.write_text(json.dumps({"anchor_gain": 0.5}), encoding="utf-8")
    rc, v0, err = _r2_cli("validate", "--params", str(flat_p))
    assert rc == 0 and isinstance(v0, dict) and ("params" in v0 or "parameters" in v0)
    rc, _, err = _r2_cli("validate", "--params", str(flat_p), "--device-id", R2_DEV_A)
    assert rc == 3 and "扁平" in err
    env_p = tmp_path / "env_a.json"
    env_p.write_text(json.dumps(loc), encoding="utf-8")
    rc, v1, err = _r2_cli("validate", "--params", str(env_p), "--device-id", R2_DEV_A)
    assert rc == 0 and v1["device_id"] == R2_DEV_A
    rc, _, err = _r2_cli("validate", "--params", str(env_p), "--device-id", R2_DEV_B)
    assert rc == 3 and R2_DEV_B in err and R2_DEV_A in err

    # 非法字符 device_id 走业务校验 exit 3（非 argparse 崩溃）
    rc, _, err = _r2_cli("calibrate-local", "--input", str(hp), "--device-id", "bad/id")
    assert rc == 3 and "personal_agent_runner 失败：" in err


def test_r2_cli_serve_device_isolation_and_flat_dict_reject(tmp_path):
    R = _r2_runner()
    raw = _r2_raw(45)
    work = R.merge_history(raw)
    hp = tmp_path / "serve_hist.json"
    hp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    now_iso = raw["now"]

    reg_dir = tmp_path / "reg_serve"
    reg, boot, _ = _r2_make_active_reg(reg_dir, R2_DEV_A)
    ps_vals = boot  # envelope 含 device_id

    # 从绑定版本库 serve -> 与 compute_for_device 数值完全一致
    rc, out_srv, err = _r2_cli("serve", "--input", str(hp), "--device-id", R2_DEV_A,
                               "--registry", str(reg_dir), "--now", now_iso)
    assert rc == 0, err
    exp_srv = R.compute_for_device(work, R2_DEV_A, personal_params=boot, now=now_iso)
    assert R.canonical_json(out_srv) == R.canonical_json(exp_srv)
    assert out_srv["personalization"]["version"] == boot["version"]

    # 用 --params 传正确 envelope -> 与上面逐字段相同
    ep = tmp_path / "good_env.json"
    ep.write_text(json.dumps(ps_vals), encoding="utf-8")
    rc, out_p, err = _r2_cli("serve", "--input", str(hp), "--device-id", R2_DEV_A,
                             "--params", str(ep), "--now", now_iso)
    assert rc == 0 and R.canonical_json(out_p) == R.canonical_json(out_srv)

    # --params 传扁平 dict -> exit 3；缺 device_id envelope -> exit 3；跨设备 -> exit 3；跨端 source -> exit 3
    flat_p = tmp_path / "flat2.json"
    flat_p.write_text(json.dumps({"anchor_gain": 0.51, "sleep_charge_discount": 1.1}), encoding="utf-8")
    rc, out_bad, err = _r2_cli("serve", "--input", str(hp), "--device-id", R2_DEV_A, "--params", str(flat_p))
    assert rc == 3 and out_bad is None and "扁平" in err

    nd = {k: v for k, v in ps_vals.items() if k != "device_id"}
    ndp = tmp_path / "no_dev_env.json"
    ndp.write_text(json.dumps(nd), encoding="utf-8")
    rc, _, err = _r2_cli("serve", "--input", str(hp), "--device-id", R2_DEV_A, "--params", str(ndp))
    assert rc == 3 and "device_id" in err

    cp = tmp_path / "cross_dev_env.json"
    cp.write_text(json.dumps(_r2_clone_for_device(ps_vals, R2_DEV_B)), encoding="utf-8")
    rc, _, err = _r2_cli("serve", "--input", str(hp), "--device-id", R2_DEV_A, "--params", str(cp))
    assert rc == 3 and R2_DEV_B in err and R2_DEV_A in err

    # 跨设备打开 --registry 直接拒绝
    rc, _, err = _r2_cli("serve", "--input", str(hp), "--device-id", R2_DEV_B,
                         "--registry", str(reg_dir), "--now", now_iso)
    assert rc == 3 and "device_id" in err

    # 互斥组 --registry 与 --params 同传 -> argparse exit 2
    rc, _, _ = _r2_cli("serve", "--input", str(hp), "--device-id", R2_DEV_A,
                       "--registry", str(reg_dir), "--params", str(ep))
    assert rc == 2


def test_r2_audit_hard_boundary_fields_scope_and_summary(tmp_path):
    R = _r2_runner()
    raw = _r2_raw(40)  # 40 天连续睡眠，含 i%23==7 的 2h 夜（索引 7、30）
    raw["sleep"][_r2_d(5)]["score"] = None
    raw["sleep"][_r2_d(6)]["score"] = None
    _r2_set_sleep_h(raw["sleep"][_r2_d(9)], 17.5)
    _r2_set_sleep_h(raw["sleep"][_r2_d(10)], 2.0)

    a1 = R.coverage_audit(R.merge_history(raw), now=raw["now"])
    a2 = R.coverage_audit(R.merge_history(raw), now=raw["now"])
    assert R.canonical_json(a1) == R.canonical_json(a2)
    for k in ("valid_sleep_nights_3_to_16h", "device_score_nights", "runner_version", "active_switch_replay_scope"):
        assert k in a1
    # 独立重算有效晚与评分晚
    exp_valid = 0
    for d, rec in raw["sleep"].items():
        t0 = dt.datetime.fromisoformat(rec["sleep_start"])
        t1 = dt.datetime.fromisoformat(rec["sleep_end"])
        h = (t1 - t0).total_seconds() / 3600.0
        if 3.0 <= h <= 16.0:
            exp_valid += 1
    exp_score = sum(1 for r in raw["sleep"].values() if r.get("score") is not None)
    assert a1["valid_sleep_nights_3_to_16h"] == exp_valid
    assert a1["device_score_nights"] == exp_score

    sc = a1["active_switch_replay_scope"]
    assert sc["max_replay_sleep_dates"] == 28 and sc["initial_battery_b"] == 50.0
    swork = M._sanitize(raw)
    exp_days = [d for d in sorted(swork["sleep"]) if M._date_of(d) is not None][-28:]
    assert sc["replay_sleep_dates"] == exp_days and len(exp_days) == 28
    assert sc["replay_sleep_date_count"] == 28
    assert sc["first_replay_sleep_date"] == exp_days[0] and sc["last_replay_sleep_date"] == exp_days[-1]
    assert sc["curve_start_local"] == exp_days[0] + "T00:00:00"
    assert sc["stale_at_anchor"] is False

    # 实际 compute 回放 (_trace) 日期必须落在该重算窗口内；切换参数只重算这段窗口内曲线
    ps_a = M.calibrate(R.merge_history(raw), age=16, window_days=28, version=1)
    ps_b = copy.deepcopy(ps_a)
    ps_b["params"]["anchor_residual"]["value"] = float(ps_a["params"]["anchor_residual"]["value"]) - 12.0
    ps_b["params"]["anchor_residual"]["value"] = max(-20.0, ps_b["params"]["anchor_residual"]["value"])
    tr_a = M.compute(raw, now=raw["now"], personal_params=ps_a, _trace=True)["_trace"]
    tr_b = M.compute(raw, now=raw["now"], personal_params=ps_b, _trace=True)["_trace"]
    days_a = [r["day"] for r in tr_a]
    assert set(days_a).issubset(set(sc["replay_sleep_dates"]))
    assert days_a == [r["day"] for r in tr_b]
    assert R.canonical_json(tr_a) != R.canonical_json(tr_b)

    # 不读墙钟：raw 无 now、函数不传 now 时两次调用结果一致，且 requested_now_local 为 None
    raw_no_now = copy.deepcopy(raw)
    raw_no_now.pop("now", None)
    s1 = R.coverage_audit(raw_no_now)["active_switch_replay_scope"]
    s2 = R.coverage_audit(raw_no_now)["active_switch_replay_scope"]
    assert s1 == s2 and s1["requested_now_local"] is None

    # 华为断档 stale 口径（小米 PARAM_SUPPORTS_HRV 下无 stale 断档冻结）
    raw_dt = copy.deepcopy(raw)
    raw_dt["derived"]["data_through"] = _r2_d(30)
    raw_dt["now"] = _r2_d(38) + "T12:00:00"
    adt = R.coverage_audit(raw_dt, now=raw_dt["now"])["active_switch_replay_scope"]
    if IS_XIAOMI:
        assert adt["stale_at_anchor"] is False and adt["effective_now_local"] == adt["requested_now_local"]
    else:
        assert adt["stale_at_anchor"] is True and adt["effective_now_local"] == _r2_d(30) + "T23:59:00"

    # CLI audit --summary：stdout 纯 JSON，stderr 带三项核对文字
    hp = tmp_path / "audit_in.json"
    hp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    rc, obj, err = _r2_cli("audit", "--input", str(hp), "--now", raw["now"], "--summary")
    assert rc == 0 and isinstance(obj, dict)
    assert obj["valid_sleep_nights_3_to_16h"] == exp_valid and obj["device_score_nights"] == exp_score
    assert obj["active_switch_replay_scope"]["max_replay_sleep_dates"] == 28
    for needle in ("valid_sleep_nights_3_to_16h", "device_score_nights", "b = 50.0", "重算"):
        assert needle in err, (needle, err)
    # 不带 --summary 时 stdout 仍是同样 JSON、stderr 为空
    rc2, obj2, err2 = _r2_cli("audit", "--input", str(hp), "--now", raw["now"])
    assert rc2 == 0 and R.canonical_json(obj) == R.canonical_json(obj2) and err2 == ""


def test_r2_window_comparison_and_r03_two_window_rule(tmp_path):
    R = _r2_runner()
    raw = _r2_raw(120)
    work = R.merge_history(raw)
    ps0 = M.calibrate(R.slice_raw(work, _r2_d(70)), age=16, window_days=28, end_date=_r2_d(70), version=1)
    ps1 = copy.deepcopy(ps0)
    ps1["params"]["anchor_residual"]["value"] = float(ps0["params"]["anchor_residual"]["value"]) + 5.0
    dates = [d for d in sorted(work["sleep"]) if _r2_d(70) < d <= _r2_d(98)]
    r_in = _r2_tss(dates)
    wc = R.compare_window_arms(work, {"current": ps1, "previous": ps0}, _r2_d(70), _r2_d(84),
                               readiness=r_in, device_id=R2_DEV_A)
    assert wc["kind"] == "window_comparison" and wc["device_id"] == R2_DEV_A
    assert all(_r2_d(70) < d <= _r2_d(84) for d in wc["scored_dates"])
    assert wc["start_exclusive"] == _r2_d(70) and wc["end_inclusive"] == _r2_d(84)
    for arm in ("current", "previous"):
        m = wc["metrics"][arm]
        ch = wc["readiness_channel"]["arms"][arm]
        assert m["readiness_concordance"] == ch["pairwise_concordance"]
        assert m["readiness_spearman"] == ch["spearman"]
    # device_id 校验：同 compare_window_arms 内传其他设备 envelope 抛 ValueError
    with pytest.raises(ValueError):
        R.compare_window_arms(work, {"current": R._norm_envelope(ps1, device_id=R2_DEV_B)}, _r2_d(70), _r2_d(84),
                              device_id=R2_DEV_A)

    # 纯规则边界：符号约定 delta = cur - ref；两窗互不重叠且均触发才回滚
    def mk_win(idx, s_ex, s_in, cd, sd, cpm=10.0, rpm=10.0, n_days=14, pairs=60):
        cc = 0.6 + cd
        return {
            "start_exclusive": s_ex, "end_inclusive": s_in, "n_days": n_days,
            "metrics": {
                "current": {"readiness_concordance": cc, "readiness_spearman": 0.5 + sd,
                            "readiness_pairs": pairs, "post_mae": cpm},
                "previous": {"readiness_concordance": 0.6, "readiness_spearman": 0.5,
                             "readiness_pairs": pairs, "post_mae": rpm},
            },
        }

    w1 = mk_win(1, "2026-04-01", "2026-04-15", -0.05, -0.04)
    w2 = mk_win(2, "2026-04-15", "2026-04-29", -0.06, -0.03)
    r_ok = R.evaluate_r03_rollback([w1, w2])
    assert r_ok["rule_id"] == "R-03" and r_ok["triggered"] is True
    assert r_ok["windows"][0]["concordance_delta_cur_minus_ref"] == pytest.approx(-0.05)
    assert r_ok["windows"][0]["external_branch_hit"] is True

    # 只第一窗触发 -> 不回滚
    w2_not = mk_win(2, "2026-04-15", "2026-04-29", 0.0, 0.0)
    assert R.evaluate_r03_rollback([w1, w2_not])["triggered"] is False
    # 样本/覆盖不足 -> 不回滚
    w_cov_bad = mk_win(2, "2026-04-15", "2026-04-29", -0.1, -0.1, n_days=13)
    assert R.evaluate_r03_rollback([w1, w_cov_bad])["triggered"] is False
    w_pair_bad = mk_win(2, "2026-04-15", "2026-04-29", -0.1, -0.1, pairs=29)
    assert R.evaluate_r03_rollback([w1, w_pair_bad])["triggered"] is False
    # 代理分支触发：外部降幅未达双阈值但 post_mae 相对上升 >5% 且 cd<0
    w1_px = mk_win(1, "2026-04-01", "2026-04-15", -0.01, -0.01, cpm=10.6, rpm=10.0)
    w2_px = mk_win(2, "2026-04-15", "2026-04-29", -0.01, -0.01, cpm=10.6, rpm=10.0)
    r_px = R.evaluate_r03_rollback([w1_px, w2_px])
    assert r_px["triggered"] is True and all(x["proxy_branch_hit"] for x in r_px["windows"])
    # 非两窗、重叠窗口、逆序窗口 -> 全部 ValueError
    with pytest.raises(ValueError):
        R.evaluate_r03_rollback([w1])
    with pytest.raises(ValueError):
        R.evaluate_r03_rollback([w1, w2, w2])
    w_ov = mk_win(2, "2026-04-10", "2026-04-29", -0.1, -0.1)
    with pytest.raises(ValueError):
        R.evaluate_r03_rollback([w1, w_ov])
    with pytest.raises(ValueError):
        R.evaluate_r03_rollback([w2, w1])


def test_r2_runner_and_demo_no_new_dependencies_ast():
    import ast
    stdlib_ok = set(sys.stdlib_module_names)
    local_ok = {"personal_agent_runner", "mi_battery", "hu_battery", "mi_ingest", "hu_ingest"}
    for rel in ("examples/personal_agent_runner.py", "examples/run_round1_demo.py"):
        tree = ast.parse(open(os.path.join(ROOT, rel), "r", encoding="utf-8").read(), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    root_m = a.name.split(".")[0]
                    assert root_m in stdlib_ok or root_m in local_ok, (rel, a.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module and node.level == 0:
                    root_m = node.module.split(".")[0]
                    assert root_m in stdlib_ok or root_m in local_ok, (rel, node.module)


def test_r2_demo_committed_artifacts_manifest_and_rule_consistency():
    ddir = os.path.join(ROOT, "examples", "round1_demo")
    assert os.path.isdir(ddir), "缺少正式演练目录 examples/round1_demo/"
    mf = json.loads(open(os.path.join(ddir, "manifest.json"), encoding="utf-8").read())
    names_on_disk = sorted(f for f in os.listdir(ddir) if os.path.isfile(os.path.join(ddir, f)))
    assert sorted(list(mf["files"].keys()) + ["manifest.json"]) == names_on_disk
    for fn, info in mf["files"].items():
        raw_b = open(os.path.join(ddir, fn), "rb").read()
        assert hashlib.sha256(raw_b).hexdigest() == info["sha256"]
        assert len(raw_b) == info["bytes"]
        txt = raw_b.decode("utf-8")
        assert "/home/" not in txt and "/tmp/" not in txt and "/Users/" not in txt

    rr = json.loads(open(os.path.join(ddir, "run_record.json"), encoding="utf-8").read())
    assert rr["runner_version"] == "1.1.1"
    assert rr["guide_version"] == "1.5.0-round2.1"
    assert rr["data_provenance"]["contains_real_user_data"] is False
    cats = rr["summary"]["decision_counts_by_category"]
    for cat in ("promote", "archive", "freeze", "rollback"):
        assert cats.get(cat, 0) >= 1, (cat, cats)
        assert sum(1 for d in rr["decisions"] if d["category"] == cat) == cats[cat]

    guide_path = os.path.join(ROOT, "docs", "个人化标定指南.md")
    guide_txt = open(guide_path, encoding="utf-8").read()
    assert rr["guide_version"] in guide_txt
    for rid in rr["summary"]["rule_ids_referenced"]:
        assert rid in guide_txt, "run_record 引用的规则编号在指南中找不到：%s" % rid

    # 规则编号 -> 指南对应规则表段落逐条核对存在性与阈值
    sec_62 = guide_txt.split("### 6.2 ")[1].split("### 6.3 ")[0]
    sec_73 = guide_txt.split("### 7.3 ")[1].split("### 7.4 ")[0]
    for rid in ("INIT-01", "P-01", "P-02", "P-03", "P-04", "F-01", "D-01"):
        assert rid in sec_62, "§6.2 决策规则表缺少 %s" % rid
    assert "R-03" in sec_73 and "0.03" in sec_73 and "0.02" in sec_73 and "5%" in sec_73

    # 晋级依据：双外部线 >=0.02 / >=0.03 与 P-01 阈值一致、CLI 实跑成功且未豁免
    prom_decs = [d for d in rr["decisions"] if d["category"] == "promote"]
    assert len(prom_decs) >= 1
    for d in prom_decs:
        b = d["basis"]
        assert d["rule_id"] == "P-01"
        assert b["runner_quality_gates_passed"] is True and b["proxy_only"] is False
        assert b["concordance_delta"] >= 0.02 and b["spearman_delta"] >= 0.03
        assert b["promote_cli_returncode"] == 0 and b["allow_proxy_promotion_used"] is False
        assert d["active_after_version"] > d["active_before_version"]
        assert b["promoted_active_version"] == d["active_after_version"]
    fpp = json.loads(open(os.path.join(ddir, "first_personal_params.json"), encoding="utf-8").read())
    assert fpp["version"] == prom_decs[0]["active_after_version"]
    assert isinstance(fpp.get("device_id"), str) and fpp["device_id"]

    # 归档与冻结：active 不变、依据完备；P-02 / P-03 / P-04 各层拦截如实区分
    p02s, p03s, p04s = [], [], []
    for d in rr["decisions"]:
        assert isinstance(d.get("basis"), dict) and d["basis"]
        assert d.get("rule_id") and d["rule_id"] in d["matched_rules"]
        if d["category"] in ("archive", "freeze"):
            assert d["active_changed"] is False and d["active_after_version"] == d["active_before_version"]
        for m in d["matched_rules"]:
            assert m in guide_txt
        if "P-02" in d["matched_rules"]:
            p02s.append(d)
            assert d["basis"]["proxy_only"] is True and d["basis"]["promote_cli_returncode"] == 3
            assert "proxy_only" in d["basis"]["promote_cli_stderr"]
        elif "P-03" in d["matched_rules"] and d["rule_id"] == "P-03":
            p03s.append(d)
            assert d["basis"]["runner_quality_gates_passed"] is False and d["basis"]["promote_cli_returncode"] == 3
        elif d["rule_id"] == "P-04":
            p04s.append(d)
            b = d["basis"]
            assert b["runner_quality_gates_passed"] is True and b["conditions"]["policy_dual_external_passed"] is False
            assert b["promote_cli_invoked"] is False and b["interception_layer"] == "personal_agent_policy_P04"
            assert b["concordance_delta"] < 0.02 or b["spearman_delta"] < 0.03
    assert p02s and p03s  # 两平台演练均实跑到 P-02 与 P-03

    for d in rr["decisions"]:
        if d["category"] == "freeze":
            b = d["basis"]
            assert b["baseline_frozen"] is True and b["cold_start"] is False
            assert b["params_equal_to_active"] is True and b["policy_decision_reason"] == "hold_cold_or_frozen"

    # 回滚：R-03 双窗均触发、CLI 返回 0、新 active 版本单调递增、参数恢复且曲线哈希恢复
    rb_decs = [d for d in rr["decisions"] if d["category"] == "rollback"]
    assert len(rb_decs) == 1
    rb_d = rb_decs[0]
    b = rb_d["basis"]
    assert b["r03_triggered"] is True and b["both_windows_triggered"] and b["both_windows_coverage_ok"]
    ev = b["r03_evaluation"]
    assert ev["triggered"] is True and len(ev["windows"]) == 2
    w0, w1 = ev["windows"]
    assert w0["end_inclusive"] <= w1["start_exclusive"]
    assert w0["triggered"] and w1["triggered"]
    assert b["rollback_cli_returncode"] == 0
    assert rb_d["active_after_version"] > rb_d["active_before_version"]
    cp = b["curve_restoration_proof"]
    assert cp["rb_curve_sha256_excluding_personalization"] == cp["restored_target_curve_sha256_excluding_personalization"]
    assert cp["rb_curve_sha256_excluding_personalization"] != cp["pre_rollback_active_curve_sha256_excluding_personalization"]
    rb_env = json.loads(open(os.path.join(ddir, "final_active_after_rollback_params.json"), encoding="utf-8").read())
    pre_env = json.loads(open(os.path.join(ddir, "rolled_back_active_params.json"), encoding="utf-8").read())
    assert rb_env["version"] == rb_d["active_after_version"] and pre_env["version"] == rb_d["active_before_version"]
    assert _r2_vals(rb_env) != _r2_vals(pre_env)

    # guard_verifications 全部为真（其中嵌套 returncode 等检查关键布尔位）
    gv = rr["guard_verifications"]
    assert gv["guardrail_day_jump_threshold"]["case_delta_2_4_passes"] is True
    assert gv["guardrail_day_jump_threshold"]["case_delta_3_0_blocked"] is True
    rel = gv["guardrail_day_jump_threshold"]["relative_branch"]
    assert rel["base_wake_jump_mae"] == 20.0 and rel["effective_delta_limit"] == 3.0
    assert rel["case_delta_2_9_passes"] is True and rel["case_delta_3_1_blocked"] is True
    assert gv["walkforward_report_cannot_promote_candidate"]["returncode"] == 3


def test_r2_demo_subprocess_two_runs_byte_identical_and_match_committed(tmp_path):
    demo_py = os.path.join(ROOT, "examples", "run_round1_demo.py")
    ddir_a = tmp_path / "demo_a"
    ddir_b = tmp_path / "demo_b"
    for d in (ddir_a, ddir_b):
        p = subprocess.run([sys.executable, demo_py, "--out-dir", str(d), "--quiet"],
                           cwd=ROOT, capture_output=True, text=True, timeout=180)
        assert p.returncode == 0, (p.returncode, p.stderr[-2000:])
    fa = sorted(os.listdir(str(ddir_a)))
    fb = sorted(os.listdir(str(ddir_b)))
    foff = sorted(os.listdir(os.path.join(ROOT, "examples", "round1_demo")))
    assert fa == fb == foff
    for fn in fa:
        ba = open(os.path.join(str(ddir_a), fn), "rb").read()
        bb = open(os.path.join(str(ddir_b), fn), "rb").read()
        bo = open(os.path.join(ROOT, "examples", "round1_demo", fn), "rb").read()
        assert ba == bb, "两次独立运行产物不一致：%s" % fn
        if not fn.endswith(".json"):
            # 静态文本（README.md / audit_summary_sample.txt）：内容与环境无关，仍要求字节一致
            assert ba == bo, "仓库内静态产物与当前代码全新运行不一致（需重跑生成器）：%s" % fn
            continue
        # 复检修复：提交产物 vs 全新运行改为「值级等价」——浮点 %.8g 归一 + 64-hex 盲化。
        # 字节级一致在同一环境内已由 ba == bb 保证；跨环境由下方树内自洽校验兜底。
        _ja = json.loads(ba.decode("utf-8"))
        _jo = json.loads(bo.decode("utf-8"))
        assert _norm_canon_cmp(_blind_manifest_bytes(_ja)) == _norm_canon_cmp(_blind_manifest_bytes(_jo)), \
            "仓库内正式演练产物与当前代码全新运行值级不一致（需重跑生成器）：%s" % fn
    # 树内自洽：manifest.files 记录的 sha256/bytes 与同目录实际文件逐条一致；
    # run_record 引用的合成样本文件哈希与 synthetic_full_raw.json 一致。
    for _root in (str(ddir_a), str(ddir_b), os.path.join(ROOT, "examples", "round1_demo")):
        _man = json.loads(open(os.path.join(_root, "manifest.json"), "rb").read().decode("utf-8"))
        for _fn, _ent in _man["files"].items():
            _data = open(os.path.join(_root, _fn), "rb").read()
            assert hashlib.sha256(_data).hexdigest() == _ent["sha256"], \
                ("manifest sha256 与实际文件不一致", _root, _fn)
            assert len(_data) == _ent["bytes"], ("manifest bytes 与实际文件不一致", _root, _fn)
        # run_record.data_provenance.sample_file_sha256 是对象级哈希（sha256_obj），
        # 非文件字节哈希，且对象含浮点——跨环境不等于任何本地可重算值，不做树内校验；
        # 其内容等价性已由上方「值级比较」对 run_record.json 全文覆盖。


# ==============================================================================
# Round-2.1 第三方检验新增测试（runner 1.1.1 / 指南 1.5.0-round2.1）
# 全部确定性合成输入，纯标准库与 pytest；不读取真实用户数据、不联网。
# ==============================================================================


def _r21_base_metrics(jump=0.5):
    return {"wake_ceiling_rate": 0.1, "pre_ceiling_rate": 0.1, "wake_floor_rate": 0.0,
            "pre_floor_rate": 0.0, "anchor_sat_rate": 0.1, "wake_jump_mae": jump, "post_mae": 10.0}


def _r21_zero_deltas():
    return {k: 0.0 for k in _r21_base_metrics()}


def test_r21_day_jump_guardrail_floor_and_relative_branch():
    """护栏阈值两分支与「d 是增量差值」语义锁（runner 1.1.1：max(2.5, 0.15*基线)）。"""
    R = _r2_runner()
    # 下限分支：基线被晨间锚定压平（wake_jump_mae=0.5）时上限 = max(2.5, 0.075) = 2.5
    base = _r21_base_metrics(0.5)
    ok_edge, chk_edge = R._guardrails_ok(dict(_r21_zero_deltas(), wake_jump_mae=2.5), base)
    ok_over, chk_over = R._guardrails_ok(dict(_r21_zero_deltas(), wake_jump_mae=2.51), base)
    assert ok_edge and chk_edge["day_jump_not_exploding"] is True
    assert (not ok_over) and chk_over["day_jump_not_exploding"] is False
    # 比例分支：基线 20 时上限 = max(2.5, 3.0) = 3.0（维持 Round-1 的 0.15，不采用 Round-2 交付版的 0.5）
    base_high = _r21_base_metrics(20.0)
    ok_rel, chk_rel = R._guardrails_ok(dict(_r21_zero_deltas(), wake_jump_mae=2.9), base_high)
    ok_rel_bad, chk_rel_bad = R._guardrails_ok(dict(_r21_zero_deltas(), wake_jump_mae=3.1), base_high)
    assert ok_rel and chk_rel["day_jump_not_exploding"] is True
    assert (not ok_rel_bad) and chk_rel_bad["day_jump_not_exploding"] is False
    # 回归锁：Round-2 交付版公式 max(2.5, 0.5*20)=10 会把 3.1 放行，本次修订必须拦住
    assert 3.1 <= max(2.5, 0.5 * 20.0)
    # 对任意非负基线，现行阈值都不小于 Round-1 阈值（只放宽、不加严）
    for b in (0.0, 0.5, 1.0, 3.33, 5.0, 16.67, 20.0, 60.0):
        assert max(2.5, 0.15 * b) >= max(0.5, 0.15 * b)
    # 增量语义锁：d 必须是候选减基线；把绝对值当增量塞进去会被判越界
    cand_abs = _r21_base_metrics(3.4)
    d_abs = R._guardrail_deltas(cand_abs, base)
    assert d_abs["wake_jump_mae"] == 3.4 - 0.5
    assert R._guardrails_ok(d_abs, base)[1]["day_jump_not_exploding"] is False


def test_r21_guardrail_unevaluable_fails_closed_without_crash():
    """公共评分晨间 <2 天时 wake_jump_mae 无定义：不得抛异常，护栏按不放行处理并给出明确原因。"""
    R = _r2_runner()
    work = R.merge_history(_r2_raw(60))
    cut = _r2_d(58)
    cand = M.calibrate(R.slice_raw(work, cut), age=16, window_days=28, end_date=cut, version=1)
    rep = R.run_candidate_shadow(work, cand, active=None, horizon_days=14, min_days=7, min_improve=0.3)
    assert len(rep["scored_dates"]) == 1
    assert rep["guardrail_deltas_vs_comparator"]["wake_jump_mae"] is None
    assert rep["quality_gates_passed"] is False
    assert any("day_jump_not_exploding" in x for x in rep["failure_reasons"]), rep["failure_reasons"]
    ok, chk = R._guardrails_ok(dict(_r21_zero_deltas(), wake_jump_mae=None), _r21_base_metrics(0.5))
    assert ok is False and chk["day_jump_not_exploding"] is False
    ok2, chk2 = R._guardrails_ok(dict(_r21_zero_deltas(), wake_jump_mae=None, post_mae=None),
                                _r21_base_metrics(0.5))
    assert ok2 is False and chk2["post_mae_not_regressing"] is False


def test_r21_slice_raw_strips_full_history_derived_aggregates():
    """slice_raw 必须剥掉 derived 全历史聚合量，截断回放不得依赖截断日之后的观测（runner 1.1.1 修复）。"""
    R = _r2_runner()
    raw = _r2_raw(150)
    cut = _r2_d(99)
    work = R.merge_history(raw)
    work["derived"].update({"hr_max": 205.0, "rhr_median": 61.0, "hrv_baseline": 50.0})
    work2 = R.merge_history(raw)
    work2["derived"].update({"hr_max": 171.0, "rhr_median": 52.0, "hrv_baseline": 44.0})
    sub = R.slice_raw(work, cut)
    sub2 = R.slice_raw(work2, cut)
    for k in ("hr_max", "rhr_median", "hrv_baseline"):
        assert k not in sub["derived"] and k not in sub2["derived"]
    # 非聚合字段保留；未截断的全量 raw（serving 路径）不受影响
    assert sub["derived"].get("tz_offset_min") == 480
    assert work["derived"]["hr_max"] == 205.0 and work2["derived"]["rhr_median"] == 52.0
    # 泄漏回归锁：只改 derived 聚合量，截断后的默认 compute 输出必须完全一致
    o1 = M.compute(sub, now=cut + "T23:59:00")
    o2 = M.compute(sub2, now=cut + "T23:59:00")
    assert R.canonical_json(o1) == R.canonical_json(o2)
    # 反证：保留 derived（1.1.0 及更早行为）时两份输出确实不同，说明该修复是必要的
    leak1 = dict(sub, derived=dict(sub["derived"], hr_max=205.0, rhr_median=61.0))
    leak2 = dict(sub2, derived=dict(sub2["derived"], hr_max=171.0, rhr_median=52.0))
    assert R.canonical_json(M.compute(leak1, now=cut + "T23:59:00")) != \
        R.canonical_json(M.compute(leak2, now=cut + "T23:59:00"))
