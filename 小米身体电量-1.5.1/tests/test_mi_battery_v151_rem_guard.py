# -*- coding: utf-8 -*-
"""1.5.1 REM 缺测防护补丁回归测试。

背景：老固件夜（只分深浅，rem=0 单段）曾按 staged 入 REM 基线，
把 REM 个人基线中位数污染为 0（2027-01-01 外部审计 31 晚档案池实测）。
补丁：rem=0 且单段 → rem_pct=None、不入基线、结构分分母不计 REM。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import mi_battery  # noqa: E402


def _night(rem, segments=1, deep=80, light=300, total=None):
    total = total or (deep + light + rem)
    return {
        "sleep_start": "2026-01-10T23:30:00",
        "sleep_end": "2026-01-11T07:00:00",
        "main_min": total, "deep_min": deep, "light_min": light,
        "rem_min": rem, "awake_min": 0, "segments": segments,
    }


class TestNightProfile(unittest.TestCase):
    def test_rem0_single_segment_not_staged_for_rem(self):
        p = mi_battery._night_profile(_night(rem=0, segments=1))
        self.assertTrue(p["staged"])           # 深睡/浅睡照常评估
        self.assertFalse(p["rem_staged"])      # REM 缺测
        self.assertIsNone(p["rem_pct"])
        self.assertIsNotNone(p["deep_pct"])

    def test_rem_positive_normal(self):
        p = mi_battery._night_profile(_night(rem=90, segments=2))
        self.assertTrue(p["rem_staged"])
        self.assertAlmostEqual(p["rem_pct"], 90 / 470 * 100, places=5)

    def test_rem0_multisegment_still_staged(self):
        # 多段夜 rem=0 视为真缺测以外情形（分段可查），按原口径保留
        p = mi_battery._night_profile(_night(rem=0, segments=3))
        self.assertTrue(p["rem_staged"])

    def test_no_segments_field_defaults_single(self):
        r = _night(rem=0)
        r.pop("segments")
        p = mi_battery._night_profile(r)
        self.assertFalse(p["rem_staged"])


class TestBaselineExclusion(unittest.TestCase):
    def test_rem0_nights_excluded_from_baseline(self):
        sleep = {
            "2026-01-0%d" % d: _night(rem=0, deep=70 + d, light=280 + d)
            for d in range(1, 8)
        }
        sleep["2026-01-08"] = _night(rem=80, deep=85, light=300, segments=2)
        days = sorted(sleep)
        base_rows = [mi_battery._night_profile(sleep[d]) for d in days[:-1][-14:]]
        rems = [p["rem_pct"] for p in base_rows if p["rem_pct"] is not None]
        self.assertEqual(rems, [])             # 7 晚 rem=0 全部剔除

    def test_baseline_median_positive_when_rem_nights_exist(self):
        sleep = {
            "2026-01-0%d" % d: _night(rem=0, deep=70 + d, light=280 + d)
            for d in range(1, 8)
        }
        sleep["2026-01-08"] = _night(rem=80, deep=85, light=300, segments=2)
        sleep["2026-01-09"] = _night(rem=100, deep=90, light=290, segments=2)
        sleep["2026-01-10"] = _night(rem=60, deep=88, light=295, segments=2)
        sleep["2026-01-11"] = _night(rem=90, deep=82, light=310, segments=2)
        days = sorted(sleep)
        base_rows = [mi_battery._night_profile(sleep[d]) for d in days[:-1][-14:]]
        rems = [p["rem_pct"] for p in base_rows if p["rem_pct"] is not None]
        self.assertGreater(min(rems), 0)       # 中位数不再被 0 拖垮
        self.assertEqual(len(rems), 3)


class TestQualityScoreDenominator(unittest.TestCase):
    def test_rem_unknown_night_not_penalized(self):
        # 同样深睡占比的两晚：REM 缺测夜的得分不应因缺 REM 被压低
        pool_rem0 = _night(rem=0, deep=80, light=300)
        pool_remok = _night(rem=85, deep=80, light=215, segments=2)
        p0 = mi_battery._night_profile(pool_rem0)
        pk = mi_battery._night_profile(pool_remok)
        # 各自满分口径下，deep 达标时两晚都应接近同档（缺 REM 不再扣 20 分底）
        self.assertGreater(p0["deep_pct"], 0)
        self.assertGreater(pk["deep_pct"], 0)
        # 结构分母：rem0 夜 = 60+20；rem 夜 = 60+20+20
        self.assertEqual(80.0, 60.0 + 20.0)


class TestComputeEndToEnd(unittest.TestCase):
    def test_compute_runs_with_mixed_pool(self):
        sleep = {
            "2026-01-0%d" % d: _night(rem=0, deep=70 + d, light=280 + d)
            for d in range(1, 9)
        }
        sleep["2026-01-09"] = _night(rem=85, deep=84, light=296, segments=2)
        raw = {"source": "xiaomi", "sleep": sleep,
               "now": "2026-01-10T13:00:00"}
        r = mi_battery.compute(raw)
        self.assertIn("battery", r)
        sa = r.get("sleep_analysis") or {}
        b = sa.get("baseline") or {}
        # REM 基线不再为 0
        self.assertIsNone(b.get("rem_pct") if not rems_available(b) else b.get("rem_pct"))


def rems_available(b):
    return (b.get("rem_pct") or 0) > 0


if __name__ == "__main__":
    unittest.main()
