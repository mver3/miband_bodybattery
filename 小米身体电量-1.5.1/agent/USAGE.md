# 使用说明（小米身体电量 1.5.0）

## 命令行

```bash
python3 run.py --input examples/sample_raw.json --summary   # 中文摘要（适合直接读给用户）
python3 run.py --input examples/sample_raw.json --pretty    # 完整 JSON
cat raw.json | python3 run.py --input -                      # stdin
```

退出码：`0` 成功；`2` 输入不是合法 JSON；`3` 计算失败（stderr 会给出原因，如缺睡眠）。

## Python

```python
import sys; sys.path.insert(0, "src")
import mi_ingest, mi_battery

raw = mi_ingest.build_mi_raw(cloud_data)   # 小米云端 entries → 白名单 raw
r = mi_battery.compute(raw)                # dict

# 或字符串进、字符串出
s = mi_battery.run_json(raw)               # 返回 JSON 字符串
```

`compute(raw, now=None)`：`now` 可选，用来覆盖 raw 里的 `now`（本地 naive ISO 时间，带时区会先归一）。

## 输入要求

- `raw["sleep"]` 不能为空，否则抛 `ValueError("缺少睡眠数据（sleep 为空）…")`。
- 其余字段缺失可运行，但置信度降、警告增多：
  - 无 `hr_series`：心率放电用 `ahr.avg`，运动时段无法识别（`exercise_excluded_min=0`）；
  - 无 `stress_series` 但有 `stress_daily`（≥5 天）：压力基线退回近 14 天日均 p35，压力仍生效；
  - 两样都没有：压力乘子 1.0（中性）；
  - 无 HRV 基线或只有 2–3 晚：`confidence.hrv_baseline.source` 为 `null` 或 `history_short`，`level` 对应降低。
- 输入里的 `sports/load/activity/schedule/recovery/health.steps/steps/profile` 会被直接丢弃（白名单）。
  只给旧格式 raw（含这些字段）同样可跑，输出不受影响。
- 睡眠里整夜「未分期」（只有时长，`state="unknown"`）按**浅睡**计，记 `unknown_stage_min`，
  `stage_source="unknown_as_light"`；不会再被当清醒导致整夜 0 充电。

## 输出要点（完整表见 `docs/小米身体电量v1.5.md`）

| 字段 | 说明 |
|---|---|
| `battery` / `bNow` | 0–100，越高越有电 |
| `summary` | 一行摘要（`--summary` 首行）：电量/今晨/今晚最低/明早 |
| `sleep_analysis` | 睡眠分析：结构占比、个人基线、结构分、睡眠债、规律性、7 晚趋势、中文洞察 |
| `caliber` | 跨设备口径说明（1.5.0）：读数仅在本设备口径内可比；跨设备/双源以一侧为准 |
| `bWakeToday` / `bEndToday` | 今晨锚定后 / 今日末电量 |
| `stress_equiv` | 100 − battery（等价压力分） |
| `level.key` | `full` ≥80 / `good` ≥60 / `low` ≥40 / `depleted` <40 |
| `drain.today_charge` / `today_discharge` | 今日已充 / 已耗点数（到 `now` 为止） |
| `drain.anchor_delta` | 今晨锚定修正（点），上限 ±10.8（增益 0.45 × 夹取 24） |
| `drain.exercise_excluded_min` | 今日被剔除的运动分钟 |
| `forecast.tonight_min` / `tomorrow_wake` / `sleep_gain` | 今晚最低 / 明晨 / 睡一觉回血 |
| `scenarios[]` | plan / more_sleep / late_bed 三个作息情景 |
| `confidence` | level/score、HRV 基线来源与天数、覆盖率、warnings |
| `drivers[]` / `advice[]` | 生活化主因与建议 |

## 工具 schema

`agent/tool_schema.json` 可直接注册为函数工具；参数 `input_path` 与 `raw` 二选一。

## 测试

```bash
python3 -m pytest tests -q       # 80 passed
python3 examples/demo_mi_battery.py --steps-demo   # 步数无关演示
```
