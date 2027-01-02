# 数据从哪来（小米身体电量 1.1 · 白名单）

```
小米运动健康云端 entries
        │  mi_ingest.build_mi_raw(data)
        ▼
     raw（只含白名单字段）
        │  mi_battery.compute(raw)
        ▼
     电量结果（0–100，越高越有电）
```

## 1. 标准路径

```python
import sys; sys.path.insert(0, "src")
import mi_ingest, mi_battery
raw = mi_ingest.build_mi_raw(cloud_data)
r = mi_battery.compute(raw)
```

`cloud_data` 结构：

```json
{
  "now": "2026-12-20T20:00:00",
  "tzOffsetMinutes": 480,
  "entries": {
    "sleep": [{"key": "sleep", "time": 1797695400, "sid": "watch_1", "value": "{...}"}],
    "heart_rate": [{"key": "heart_rate", "time": 1797695400, "value": "{\"bpm\":66,\"time\":1797695400}"}],
    "resting_heart_rate": [{"key": "resting_heart_rate", "time": 1797695400, "value": "{\"bpm\":52,\"time\":1797695400}"}],
    "stress": [{"key": "stress", "time": 1797696000, "value": "{\"stress\":34,\"time\":1797696000}"}],
    "single_stress": []
  }
}
```

- `value` 是 JSON 字符串；时间戳可秒/毫秒/微秒（会归一）。
- `sleep.value`：`bedtime / wake_up_time / duration(分) / sleep_deep_duration / sleep_light_duration / sleep_rem_duration / sleep_awake_duration / avg_hrv / items[{start_time,end_time,state}]`；`state` 2 浅睡 / 3 深睡 / 4 REM / 5 清醒，也接受字符串 `light/deep/rem/awake`；`unknown`（整夜未分期）按浅睡计。
- `entries.steps` / `sports` 可以存在，但 `build_mi_raw` **不读取**；输出的 raw 里也没有。

### `build_mi_raw` 产出字段（白名单）

| 字段 | 内容 |
|---|---|
| `now` / `source` | 本地时间、固定 `xiaomi` |
| `sleep{day}` | 主睡起止、分期分钟、`real_stages[[起分,止分,stage]]`、`naps_min`、可选 `score`、`sleep_hr_min`；`stage_source`（`real` / `unknown_as_light`）、`unknown_stage_min` |
| `hrv{day}` | `avg` + `baseline / lo / hi / baseline_source / baseline_days` |
| `rhr{day}` | 静息心率 |
| `ahr{day}` | 全天心率 `avg/min/max` |
| `hr_series{day}` | `[[iso_ts, bpm], ...]`（15 分钟桶中位数；心率采样更稀时只有有值的桶） |
| `stress_series{day}` | `[[iso_ts, stress, ...], ...]` |
| `stress_daily{day}` | `{avg}` |
| `sleep_analysis` | 睡眠分析（结构/基线/结构分/睡眠债/规律性/trend_7d/insights）；纯分析层，不改电量 |
| `derived` | `hrv_baseline / rhr_median / hr_max / tz_offset_min / mi_ingest_version=2.2.1` |

### `build_mi_raw` 会自动做

时间戳归一（timezone-aware，无 DeprecationWarning）；睡眠起止/时长互推；重复睡眠按「设备 > 手机、更长、分期更全」合并；午睡 10–240 分钟计入 `naps_min`；`unknown` 分期按浅睡并记 `unknown_stage_min`；`tz_offset_min` 写入本地时区偏移（分钟）；HRV 基线（≥4 晚 ±15%，2–3 晚 ±25% 标 `history_short`）；`hr_max = 全天峰值 + 2`（夹 150–220）；压力两路合并去重。

## 2. 最小 raw（手工/降级）

算法只要求 `sleep` 非空，其余可缺：

```json
{
  "now": "2026-12-20T20:00:00",
  "sleep": {
    "2026-12-20": {"sleep_start": "2026-12-19T23:10:00", "sleep_end": "2026-12-20T06:50:00",
                   "main_min": 450, "deep_min": 60, "light_min": 270, "rem_min": 120, "awake_min": 10}
  }
}
```

缺项影响：无 `hrv` → 无恢复加成/锚定只剩睡眠与 RHR；无 `rhr` → HR 强度退回 60 基准；
无 `ahr`/`hr_series` → 心率放电中性、运动无法识别；无压力序列但有 `stress_daily`（≥5 天）→ 用日均 p35 作基线；两样都没有 → 压力乘子中性。缺失都会在 `confidence` 与 `drivers` 里体现。

## 3. 不要传的东西

`sports / load / activity / schedule / recovery / health.steps / steps / profile` ——
算法 `_sanitize` 直接丢弃；即使传了，输出也与不传完全一致（有测试保证）。
