# miband_bodybattery

小米手环生活向「身体电量」算法：输入睡眠分期、心率、压力、HRV 等白名单数据，输出 0–100 的身体电量（**越高越有电**）。纯 Python 标准库，无第三方依赖，**与步数无关**。

> 仅供个人学习研究，不构成医疗建议。

> **1.5.1（2027-01-02）**：标定池补丁。① **REM 缺测防护**：某晚 `rem=0` 且为单段（或未提供 segments）时改判「设备未测 REM」——`rem_pct=None` 不入 REM 个人基线、结构分分母不计 REM 20 分；修复前 27 晚 rem=0 被当真实值，REM 基线中位数被拉成 0%，结构分随池构成漂移 20 分；深睡/浅睡评估与电量计算不变，**算法系数零改动**。② 标定池数据侧：2026-12-28、12-31 两晚按 session 拆开（夜眠/午睡分列，共 33 条），`seg_avg_hrv` 全池剔除（4 晚设备崩坏期读数）。③ **88 项测试全绿**（新增 8 项 REM 分期守护；1.5.0 包内为 80 项），2027-01-02 凌晨由外部复跑判定转 GO。④ 个人化为 compute 内**滚动 28 晚窗口自动学习**（无「一次性标定 API」入口，旧说法作废）；参数骨架目前基于 4 晚崩坏期数据，约 4 周攒厚后基线才结实，**期间读数只看趋势、不看绝对值**；遗留：12-26 晚疑似跨日合并待核验。【改：新增 1.5.1 条目——补 1.5.1 改动清单与遗留事项】

> **1.5.0-personal-r2.1（2027-01-01）**：个人化标定版第三方检验修订。`src` 逐字节未改（`VERSION="1.5.0"`），不传 `personal_params` 输出与 1.5.0 基线逐字段一致；修 3 项：回测未来信息泄漏（`slice_raw` 剥离 derived 全历史聚合量）、护栏比例项收回为 `max(2.5, 0.15*基线)`、护栏不可评估 None 安全不崩溃；runner 升至 1.1.1，指南修订至 `1.5.0-round2.1`。经独立第三方复核（含跨环境复现修复，见 `复检修复记录-round2.1-r2.md`），全新空目录解压复跑 **122 passed / 1 skipped**。个人化标定流程见 `个人化标定指南.md` 与 `examples/personal_agent_runner.py`。

> **1.5.0（2027-01-01）**：新增顶层 `caliber` 跨设备口径字段（scope / exercise_handling / sleep_charge_scale / anchor / cross_device_hint）——不同设备的电量口径不同，**跨设备直接对比没有意义，双源场景建议以一侧为准、另一侧仅作参考**。电量计算与 1.4.0 逐位一致；探索性改动（自适应锚定 φ、外部锚、BASE_RATE 复核）经 238 晚回测全部否决并留档。1.4.0 的锚定再校准（增益 0.45、夹取 ±24）与 1.3.0 睡眠分析保留；包内 80 项测试全过。详见 `小米身体电量-1.5.1/docs/校准报告-1.4.md` §附B 与 `docs/CHANGELOG.md`。【改：文档内路径 1.5.0 → 1.5.1，跟进包目录名】

## 快速开始

```bash
# 1) 用合成数据跑示例（打印中文摘要）
python3 小米身体电量-1.5.1/examples/demo_mi_battery.py --days 14

# 2) 用样例 raw 跑 CLI
python3 小米身体电量-1.5.1/run.py --input 小米身体电量-1.5.1/examples/sample_raw.json --summary

# 3) 跑测试
cd 小米身体电量-1.5.1 && python3 -m pytest tests -q
```

【改：三处命令路径 1.5.0 → 1.5.1】

Python 调用：

```python
import sys; sys.path.insert(0, "小米身体电量-1.5.1/src")
import mi_ingest, mi_battery

raw = mi_ingest.build_mi_raw(cloud_data)   # 小米运动健康 entries → 白名单 raw
r = mi_battery.compute(raw)                # 0–100 电量
print(r["battery"], r["level"]["label"], r["forecast"]["tomorrow_wake"])
```

【改：sys.path 示例路径 1.5.0 → 1.5.1】

## 目录

```
小米身体电量-1.5.1/        算法本体（src/、tests/、docs/、backtest/、examples/、agent/）
小米身体电量算法包-1.5.1.zip  算法分发包（与目录内容一致）
小米版用法.md               使用方法（数据来源、调用入口、输出解读、注意事项）
index.html                 展示页（自包含单文件，内嵌合成演示数据，可直接用浏览器打开）
小米身体电量实况.html        实况仪表盘（自包含单文件，内嵌合成演示数据，可直接用浏览器打开）
```

【改：目录/包名 1.5.0 → 1.5.1】

仓库地址：`github.com/mver3/miband_bodybattery`（华为：`github.com/mver3/huaweiwatch_bodybattery`；高驰：`github.com/mver3/coros_bodybattery`）。【改：原文缺失仓库地址；华为侧《使用说明.md》仓址曾错指小米仓，请在该文档中改为华为仓】

给 AI Agent 的入口是 `小米身体电量-1.5.1/AGENTS.md`（含 5 步工作流、硬规则与常见坑）；`agent/` 目录提供可直接注册的系统提示词、汇报模板与工具 schema。【改：路径 1.5.0 → 1.5.1】

## 隐私说明

本仓库不含任何真实用户数据：账号、设备标识等标识符不存在；文档中的回测/验证内容只保留方法与模型评估指标，原始生理数值已脱敏；示例与测试全部使用合成数据。请勿向本仓库提交任何真实个人健康数据。
