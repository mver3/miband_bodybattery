# PacePulse · 小米身体电量 1.5.0

> 只戴小米手环、不记录训练的生活向「身体电量」算法。0–100，**越高越有电**。
> 独立实现（不依赖 V4.6 内核），纯 Python 标准库，**与步数无关**。

- 算法 `1.5.0`，入口 `mi_ingest.build_mi_raw(data) → mi_battery.compute(raw)`（入参/出参字段与 1.0.0 兼容）
- 包内测试 `python3 -m pytest tests -q` → **80 passed**（19 算法 + 16 旧测试迁移 + 10 适配层 + 9 增量的未分期/锚定/压力兜底/就寝中位数 + 7 项 1.2 性能/稳定性/时区 + 4 项 1.2.1 重构回归/边界 + 8 项 1.3.0 睡眠分析 + 4 项 1.4.0 锚定再校准 + 3 项 1.5.0 口径字段）
- **1.5.0 跨设备口径字段**：顶层 `caliber`——scope / exercise_handling / sleep_charge_scale / anchor / cross_device_hint；明确「不同设备读数不可直接对比，双源以一侧为准」。电量计算与 1.4.0 逐位一致；探索性改动（自适应锚定 φ、外部锚）经回测**否决**，见 [`docs/校准报告-1.4.md`](docs/校准报告-1.4.md) §附B。
- **1.4.0 晨间锚定再校准**（238 晚回测）：增益 0.40→**0.45**、夹取 ±18→**±24**（单日最多 10.8 点）——晨起 |差| 11.57→**9.57**、相关 0.506→**0.624**、削平率 45%→28%；放电基线/充电系数不变，分年度与高低评分夜全部同向。见 [`docs/校准报告-1.4.md`](docs/校准报告-1.4.md)
- 1.1.0 是用真实全量导出回测后做的保守校准：修掉「整夜未分期被当清醒（充电 0 点）」、锚定上限 12→18、增益 0.35→0.40、只有日均压力时补 p35 兜底；详见 [`docs/CHANGELOG.md`](docs/CHANGELOG.md) 与 [`docs/回测报告-小米身体电量1.1.md`](docs/回测报告-小米身体电量1.1.md) · 1.2 性能/稳定性优化见 [`docs/优化报告-1.2.md`](docs/优化报告-1.2.md)
- 1.2.0/1.2.1 性能/稳定性：序列二分插值 + 第二层微优化（compute 54→**8.6 ms**、ingest 166→**64 ms**、真实端到端 220→**73 ms**；28 晚全序列压力工况 72.4→**7.3 ms**）、脏数据自动修复并写 `warnings`、带时区 `now` 正确换算、新增 `summary` 一行摘要与 CLI `--version`/中文报错
- **1.3.0 睡眠分析**：顶层 `sleep_analysis`——结构占比、近 14 晚个人基线、结构分（时长40/深睡20/REM20/连续性10/效率10）、近 7 晚睡眠债、作息规律性、`trend_7d`、中文 `insights`；睡眠债 ≥60 分钟进 `advice[0]`；不改电量数值。见 [`docs/睡眠分析.md`](docs/睡眠分析.md)
- 输入白名单、系数与理由、运动时段剔除、方向一致性阈值：见 [`docs/小米身体电量v1.5.md`](docs/小米身体电量v1.5.md)

## 快速开始

```bash
# 1) 用合成数据跑示例（打印中文摘要）
python3 examples/demo_mi_battery.py --days 14

# 2) 用样例 raw 跑 CLI
python3 run.py --input examples/sample_raw.json --summary

# 3) 验证与步数无关（30000 步 vs 0 步，整棵输出一致）
python3 examples/demo_mi_battery.py --steps-demo

# 4) 基准（合成 28 晚 + 序列，输出中位耗时）
python3 examples/bench.py -n 30
```

Python 调用：

```python
import sys; sys.path.insert(0, "src")
import mi_ingest, mi_battery

raw = mi_ingest.build_mi_raw(cloud_data)   # 小米运动健康 entries → 白名单 raw
r = mi_battery.compute(raw)                # 0–100 电量，越高越有电
print(r["battery"], r["level"]["label"], r["forecast"]["tomorrow_wake"])
```

## 样例输出（合成 28 天，20:00）

| 字段 | 值 |
|---|---|
| `battery` | 44.3（偏低） |
| `bWakeToday` | 88.7 |
| `drain` | 今日充 57.9 / 耗 45.2 / 锚定 −10.5 / 运动剔除 0 分钟 |
| `forecast` | 今晚最低 33.5 · 明晨 99.5 · 睡一觉回 66.0 |
| `stress_equiv` | 55.4（= 100 − 电量，方向一致性 `|B + P − 100| ≤ 1.0`） |
| `confidence` | high 0.98；HRV 基线 `history` 14 晚 ±15% |

## 口径一句话

- 睡眠按分期充电：**深睡 14 点/h > 浅睡 = REM 8 点/h > 清醒 0**；午睡 7 点/h。
- 清醒按心率、压力、HRV 放电：基础 3.6 点/h；压力高于个人 p35 每分 +1%；HRV 高于基线最多减免 12%。
- 运动时段（连续 ≥15 分钟 ≥65% HRR）显式剔除，不计生活放电。
- 每天早上锚定一次（睡眠/HRV/RHR 加权观测，软更新；增益 0.45、夹取 ±24 → 单日最多 ±10.8 点）。
- HRV 冷启动沿用 `history_short` ±25%，`confidence` 标置信度。
- 睡眠里整夜 `unknown`（未分期）按**浅睡**计，`unknown_stage_min` 单独记，不再被当清醒；只有日均压力时基线退回「近 14 天日均 p35」。
- 不读取、也不输出任何步数或训练字段。

## 包结构

```
AGENTS.md              给 Personal Agent 的第一页（适用/流程/硬规则）
agent/                 SYSTEM_PROMPT / USAGE / REPORTING / EXAMPLES / DATA / tool_schema.json
src/mi_battery.py      算法本体（纯标准库，单文件）
src/mi_ingest.py       小米数据适配 v2.2.1（只产出白名单字段；未分期、timezone-aware）
run.py                 CLI（--summary / --pretty）
examples/              合成数据演示 + sample_raw.json
backtest/              真实导出回测脚手架（适配器 + 逐日重放 + 锚定扫描；不含数据）
docs/                  算法说明、CHANGELOG、回测/校准报告、睡眠分析、四算法选型
tests/                 80 项回归（含步数无关、方向一致性、脏数据/并发/时区、睡眠分析、锚定校准、口径字段）
```

## 边界

- 没有设备电量真值；参数是设计 + 标定值，不是拟合结果；不是医疗器械。
- 只服务生活场景，不评价训练/课表。
- 输入缺压力/心率序列时仍可运行，但置信度下降并写入 `confidence.warnings`。
