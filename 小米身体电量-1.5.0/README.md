# PacePulse · 小米身体电量 1.5.0

> 只戴小米手环、不记录训练的生活向「身体电量」算法。0–100，**越高越有电**。
> 独立实现（不依赖 V4.6 内核），纯 Python 标准库，**与步数无关**。

- 算法 `1.5.0`，入口 `mi_ingest.build_mi_raw(data) → mi_battery.compute(raw)`（入参/出参字段与 1.0.0 兼容）
- 包内测试 `python3 -m pytest tests -q` → **119 passed, 1 skipped**（收集 120 项：原有 80 项全部通过 + 个人化 40 项，其中 1 项平台专属用例跳过；Round-2 新增 14 项全过 0 跳过）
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

## 个人参数（可选，默认关闭）

> **默认不变**：`compute(raw)` 不读全局配置、不自动学习、不改写模块常量；只有显式传 `personal_params`（或别名 `params`）时才在本次调用注入。算法版本仍为 `1.5.0`，参数集独立使用 `schema_version="1.0"` 与递增整数 `version`。

```python
# 数据必须先过接入层；age 传给 calibrate，不要塞进 raw["profile"]（profile 不在白名单）
raw = mi_ingest.build_mi_raw(cloud_data)  # 已在前文得到时复用即可
ps = mi_battery.calibrate(raw, age=16, previous=None, window_days=28)
if not ps["quality"]["cold_start"] and not ps["quality"]["baseline_frozen"]:
    r = mi_battery.compute(raw, personal_params=ps)
else:
    r = mi_battery.compute(raw)  # 没有已验证的 active 参数集时先用默认；已有稳定 active 时应继续用 active
```

- 标定输出 8 个参数，每项均带 `value / confidence / version / tolerance / source / samples / status`；华为 `hrv_baseline` 恒为 `None / 0.0 / unsupported`。
- 冷启动（窗口内有效睡眠 `<14` 晚）与持续异常冻结（如连续 ≥7 天高压）不会硬学：返回默认/先前保持值、低置信和宽 `tolerance`。
- **标定结果只是候选，不是自动上线许可**：personal agent 必须做外层滚动前推（walk-forward）验证、shadow 并行、版本化保存和回滚。内嵌 `previous` 支持 `rollback_parameters(cur)`；生产推荐传 `version=全局单调新序号`。
- CLI 显式路径：`python3 run.py --calibrate --input history.json --age 16 --pretty` 和 `python3 run.py --input raw.json --personal-params params.json`；不加这些 flag 时走原路径。
- 完整可运行的 personal agent 侧状态与流程示例（不可变版本库、哈希校验、外层滚动前推、前瞻 shadow、单调回滚）：`examples/personal_agent_runner.py`。
- **Round-2 更新（runner 1.1.1 / 指南 1.5.0-round2.1，含第三方检验修订）**：
  - `examples/personal_agent_runner.py` 版本库与注入按 `device_id` 强制隔离（`Registry(root, device_id)` 绑定 `device.json`；CLI `serve` 与 `compute_for_device` 拒绝扁平 dict、缺 `device_id` 与跨设备参数集；7 个子命令 `--device-id` 必填）。
  - 盲测主观精力分 `readiness`（1–10 分、起床 10 分钟内）作为可选输入接入验证报告：输出配对方向一致率与 Spearman 相关，禁止拟合线性映射；不传时整条通道静默跳过、报告与 Round-1 一致。
  - `audit` 直接输出 `valid_sleep_nights_3_to_16h`、`device_score_nights` 与 `active_switch_replay_scope`（最后 ≤28 个睡眠记录日期、`b=50.0` 回放重算范围），支持 `--summary`（打印到 stderr）。
  - 第三方检验修订（runner 1.1.1）：`slice_raw` 截断时剥掉 `derived.hr_max / rhr_median / hrv_baseline` 全历史聚合量（修回测未来信息泄漏）；`day_jump_not_exploding` 护栏改为 `max(2.5, 0.15*基线)`（收回无证据支撑的比例项放宽）；护栏指标缺失（公共评分日 <2 天）时不再崩溃、改为按不放行处理。详见指南 §12.4。
  - 一键端到端演练：`python3 examples/run_round1_demo.py`（预生成产物在 `examples/round1_demo/`）：用包内 `sample_raw.json` 加固定种子合成数据完整跑通「标定→验证→shadow→晋级/归档→冻结→回滚」，产出第一代正式晋级参数集 `first_personal_params.json` 与逐条带依据的 `run_record.json`；不含任何真实用户数据。

- 完整参数表、防漂移规则、外层验证指标、华为 45 天/无 HRV 限制与回滚 SOP：见 **[《个人化标定指南》](docs/个人化标定指南.md)**。

## 包结构

```
AGENTS.md              给 Personal Agent 的第一页（适用/流程/硬规则）
agent/                 SYSTEM_PROMPT / USAGE / REPORTING / EXAMPLES / DATA / tool_schema.json
src/mi_battery.py      算法本体（纯标准库，单文件）
src/mi_ingest.py       小米数据适配 v2.2.1（只产出白名单字段；未分期、timezone-aware）
run.py                 CLI（--summary / --pretty）
examples/              合成数据演示 + sample_raw.json
backtest/              真实导出回测脚手架（适配器 + 逐日重放 + 锚定扫描；不含数据）
docs/                  算法说明、CHANGELOG、回测/校准报告、睡眠分析、个人化标定指南
tests/                 120 项收集（119 通过 + 1 平台专属跳过）回归（含方向一致性、脏数据/并发/时区、睡眠分析、锚定校准、口径字段、个人化层、设备隔离与参考 runner）
```

## 边界

- 没有设备电量真值；参数是设计 + 标定值，不是拟合结果；不是医疗器械。
- 只服务生活场景，不评价训练/课表。
- 输入缺压力/心率序列时仍可运行，但置信度下降并写入 `confidence.warnings`。
