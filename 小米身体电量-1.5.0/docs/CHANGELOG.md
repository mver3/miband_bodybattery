# 变更记录 · 小米身体电量

## [1.5.0-personal-r2.1] 第三方检验修订（runner 1.1.1 / 指南 1.5.0-round2.1）— 2027-01-01

- **不变保证（硬约束）**：`src/*_battery.py` 与 `src/*_ingest.py` 逐字节未改（SHA-256 与 Round-1 相同，`VERSION="1.5.0"`）；不传 `personal_params` 输出逐字段不变；零新增依赖（纯标准库）；充放电曲线形状、输出路由、默认输出一律未动。
- **修 1 · 回测未来信息泄漏**：`slice_raw` 截断时剥掉 `derived.hr_max / rhr_median / hrv_baseline`（ingest 按整份导出预先汇总的全历史统计量）。此前 `compute` 的默认回退 `_hr_max` / `_rhr_median` 优先读 `derived`，会把截断日之后的观测带进回放曲线与 `obs_default` 参考目标，违反指南 §4.7 步骤 A 与 §6.4 自己写明的口径（`src` 内部 `_p_subraw` 一直是剥掉的，只有 runner 参考实现漏了）。
- **修 2 · 护栏比例项收回**：`day_jump_not_exploding` 由 Round-2 交付版的 `max(2.5, 0.5*基线)` 收回为 `max(2.5, 0.15*基线)`。下限 2.5 保留（修“基线被晨间锚定压平后误杀去饱和恢复”）；比例项 0.5 只在基线跳变 > 5 时生效，交付产物里所有基线都在 1.1–4.8，无证据覆盖，等于无依据地把高波动基线容忍度放大 3.3 倍。对任意非负基线仍不小于 Round-1 的 `max(0.5, 0.15*基线)`。
- **修 3 · 护栏不可评估不再崩溃**：`_guardrail_deltas` / `_guardrails_ok` 对缺失指标 None 安全并按不放行处理；`shadow-eval` / `walk-forward` 追加明确失败原因。此前样本外只有 1 个公共评分晨间日时会抛 `TypeError: unsupported operand type(s) for -: 'NoneType' and 'NoneType'`（CLI exit 3），而不是给出覆盖不足的正常报告。
- **测试与产物**：`tests/test_personalization.py` 由 40 项扩至 43 个测试函数（新增 `test_r21_*` 3 项）；全套小米 `122 passed, 1 skipped`（收集 123 项）、华为 `110 passed, 1 skipped`（收集 111 项）。两仓 `examples/round1_demo/` 已用现行代码重新生成：所有数值结论逐字段不变，仅各报告 `runner_version`、连带更新的 `report_sha256` / `manifest.json` 哈希、以及 `run_record.json` 新增的护栏比例分支核对项与公式文本不同。指南修订至 `1.5.0-round2.1`（三份字节一致），同步 `algorithm.json` / `README.md` / `AGENTS.md` / `agent/USAGE.md`。

## [1.5.0-personal-r2] 个人化标定 Round-2（runner 1.1.0 / 指南 1.5.0-round2）— 2027-01-01

- **不变保证（硬约束）**：`src/mi_battery.py` 逐字节未改（`VERSION="1.5.0"`）；不传 `personal_params` 输出逐字段不变；零新增第三方依赖（纯 Python 标准库，AST 测试锁定）；确定性输出。
- **学习闭环可演示**：新增 `examples/run_round1_demo.py` 与已生成产物 `examples/round1_demo/`（小米 27 个文件、华为 23 个文件）。以包内 `examples/sample_raw.json` 做阶段 0 审计后，接固定种子合成生理序列与合成盲测精力分（明确标注 `contains_real_user_data=False`、`readiness_is_simulated_not_human=True`，零真实用户数据）完整走「标定 → 验证 → shadow → 晋级/归档 → 冻结 → 回滚」。产出 `first_personal_params.json`（首个 `P-01` 正式晋级参数集）与 `run_record.json`，每个决策带 `rule_id`、`matched_rules` 和 `basis` 依据（`INIT-01 / D-01 / P-01 / P-02 / P-03 / P-04 / F-01 / R-03`）。两次独立子进程运行与提交副本逐字节一致（有测试锁定）。
- **盲测主观精力通道（可选）**：`walk-forward` / `shadow-eval` / `compare_window_arms` 支持 `readiness`（1–10 分，起床 10 分钟内、看电量前记录；支持纯分数简表或带 `wake_at/recorded_at` 时间戳字典）。验证报告输出配对方向一致率（`pairwise_concordance` / `readiness_concordance`）与平均秩 Spearman 相关，**禁止拟合线性映射**（报告标 `linear_mapping_fitted=False`）。无数据或传空 `{}` / `None` 时整条通道静默跳过，报告与 Round-1 逐字节一致。
- **版本库按设备强制隔离**：`Registry(root, device_id)` 绑定不可变 `device.json`；`_norm_envelope` 把 `device_id` 写入 envelope 顶层及整条 `previous` 链；`inject_for_device` / `compute_for_device` / CLI `serve` 拒绝扁平 dict、缺 `device_id` 与跨设备 envelope；`promote` 强制核对报告与候选 `device_id` 及报告 `active_version == 当前 active`。CLI 7 个子命令（`calibrate/show-active/walk-forward/shadow-eval/promote/rollback/serve`）的 `--device-id` 改为必填。
- **audit 硬边界输出**：`coverage_audit` / CLI `audit` 直接输出 `valid_sleep_nights_3_to_16h`、`device_score_nights` 与 `active_switch_replay_scope`（最后 ≤28 个有睡眠记录日期、`initial_battery_b=50.0`、曲线起点与有效 `now` 锚点、受影响重算说明）；新增 `--now` 与 `--summary`（中文摘要写 stderr，stdout 保持纯 JSON）。新增 `compare_window_arms` 与 `evaluate_r03_rollback` 支撑预注册双窗回滚规则 `R-03`。
- **runner 判据调整与兼容性说明**：`_guardrails_ok` 的 `day_jump_not_exploding` 阈值由 `max(0.5, 0.15*基线)` 改为 `max(2.5, 0.5*基线)`（`d` 为增量差值，防止基线被晨间锚定压平后误杀去饱和恢复；新阈值对非负基线不小于旧阈值）。算法层 `MOD.compute` / `MOD.validate_personal_params` 为兼容 Round-1 **仍接受扁平 dict**（设备强制隔离在 runner/版本库层）；`calibrate-local` 传 `--device-id` 且给 `--previous` 时校验 `previous` 同设备来源。
- **测试与文档**：`tests/test_personalization.py` 由 26 项扩至 40 个测试函数；全套小米 `119 passed, 1 skipped`（收集 120 项）、华为 `107 passed, 1 skipped`（收集 108 项）。指南修订至 `1.5.0-round2`（三份字节一致），同步 `algorithm.json` / `README.md` / `AGENTS.md` / `agent/USAGE.md`。

语义：0–100，**越高越有电**；入口始终是 `mi_ingest.build_mi_raw(data) → mi_battery.compute(raw)`。

## 1.5.0 扩展 — 2027-01-01（个人参数层：参数注入 / 无状态标定接口）

- 扁平参数 dict 严格去重：同一规范参数名被规范名与别名（或多个别名）重复指定时抛 `ValueError`，杜绝按字典遍历顺序静默覆盖。
- 补全 `docs/个人化标定指南.md` 与 `examples/personal_agent_runner.py`（不可变版本库 / SHA-256 / 策略滚动前推 / 候选影子 / 单调晋级与回滚）。

> 算法版本 `VERSION` 保持 **`1.5.0`** 不变，避免破坏既有工具路由与版本契约；核心物理骨架、充放电比例、默认常量与默认输出路径不动。

- 新增 `personal_params`（或别名 `params`）可选注入与 `personalization` 元数据；不传时与 1.5.0 原输出逐字段一致（有测试整棵比较）。
- 新增纯函数接口：`calibrate`（别名 `calibrate_personal_params` / `calibrate_parameters`、`calibrate_json`）、`validate_personal_params` / `inject_personal_params`、`detect_anomalies`、`rollback_parameters`（别名 `rollback_personal_params`）；`run_json` 支持参数注入与包装对象。
- 覆盖 8 项参数：`resting_hr`、`max_hr`、`hrv_baseline`（华为恒 `unsupported`）、`sleep_charge_discount`、`stress_sensitivity`、`stress_baseline`、`anchor_residual`、`anchor_gain`。
- 防护：`有效睡眠 <14 晚` 冷启动（默认/粗先验 + 宽 tolerance + 低置信）；实测最大心率优先于 Tanaka 年龄兜底；异常日与 agent 排除日分离；连续 ≥7 天高压/制度性偏移或 `context.freeze` 触发基线冻结；目标触顶截尾剔除；固定 `obs_default` 标签回放 + 时间顺序选择留出；支持上一版本回滚与全局单调新序号回滚。
- CLI：`run.py` 非破坏增加 `--personal-params`（别名 `--params`）、`--calibrate`、`--age`、`--previous`、`--window-days`、`--reference-days`、`--exclude-dates`、`--end-date`；补齐既有 schema 已声明的 `--now`。默认调用输出与退出码不变。
- 测试：新增 `tests/test_personalization.py` 26 项收集用例；全套 `105 passed, 1 skipped`（收集 106 项，原有 80 项全部通过）。
- 参考实现：新增 `examples/personal_agent_runner.py`（纯标准库）：不可变版本库、SHA-256 校验、全局单调版本晋级与原子指针切换、无未来泄漏的策略级滚动前推、候选前瞻影子评估与带防呆的回滚 CLI。
- 文档与元数据：新增《个人化标定指南》（`docs/个人化标定指南.md`）并同步 README / AGENTS / agent 文档；修复两份 `agent/tool_schema.json` 原有的 JSON 语法错误并补 `personal_params` 字段。

## 1.5.0 — 2027-01-01（跨设备口径字段；电量数值不变）

| # | 改了什么 | 为什么 | 证据 |
|---|---|---|---|
| 1 | 新增顶层 `caliber`（scope / exercise_handling / sleep_charge_scale / anchor / cross_device_hint） | 跨设备可比性是结构性缺口：同一天戴两个手环，运动时段处理、充电标尺、评分标尺都不同，用户会看到两个数对不上 | 输出里一句明话：「跨设备直接对比没有意义；双源场景建议以一侧为准、另一侧仅作参考」 |
| 2 | 探索性改动全部**否决**（自适应锚定 φ、外部锚、BASE_RATE 复核） | 见 [`校准报告-1.4.md`](校准报告-1.4.md) §附B：φ 不降残差自相关反增钳制；次日 RHR 可用夜仅 4 个；BASE_RATE 3.45–3.55 降偏差但伤相关与标差 | 238 晚回测 |

- 电量与 1.4.0 **逐位一致**（样例 44.3）；测试 77 → **80 passed**（+3 `test_mi_battery_v150.py`）。
- 华为侧 1.5.0 同步加 `caliber`，并首次在华为自己的 45 晚数据上标定（见华为包 `docs/验证报告-华为45晚-1.5.md`）。

## 1.4.0 — 2027-01-01（晨间锚定再校准；238 晚真实回测）

| # | 改了什么 | 为什么 | 证据 |
|---|---|---|---|
| 1 | `ANCHOR_GAIN` 0.40 → **0.45** | 1.1.0 之后复核：45% 的早晨残差被夹平、lag-1 自相关 0.60，锚定吃不下可解释的偏离 | 238 晚逐日重放：晨起 vs 观测相关 0.506 → **0.624**；\|差\| 11.57 → **9.57**；>20 占比 20.5% → **9.8%** |
| 2 | `ANCHOR_MAX_POINTS` ±18 → **±24**（单日最多 7.2 → **10.8** 点） | 同上；扫 0.44~0.46 × 22~28，改善在 0.45/24 后明显递减；再大就变成紧跟设备评分（评分不是真值） | 削平率 45.3% → **27.8%**；残差标差 17.74 → **17.29**；晨起抖动 13.27 仍低于观测 14.45；**分年度（2025/2026）、低/高评分夜全部同向** |
| 3 | `BASE_RATE` 3.6 **维持**（扫 3.40–3.65） | 降到 3.40 可把稳态偏差 +8.6 降到 +4.6，但残差标差 17.74→18.8、相关 0.506→0.490，且破坏 1.1.0 已论证的物理口径 | 见 [`校准报告-1.4.md`](校准报告-1.4.md) §2.2 |
| 4 | 睡眠充电（14/8/8）、锚定权重（0.45/0.30/0.25）、HRV/压力系数全部不动 | 1.1.0 已逐项检核 | 同上 |

- 华为 1.4.0 骨架同步采用 0.45/±24（先验跟随，不在 8 晚上重拟合）。
- 测试 72 → **77 passed**（+4 `test_mi_battery_v140.py`，+1 迁移测试拆分：低 HRV 单测 + 高 RHR 锚定目标单测）。
- 样例（28 天 20:00）：电量 44.6、今晨 87.8、今晚最低 34.1、明晨 100.0（1.3.0 为 47.6 / 91.9 / 36.8 / 100.0）。

## 1.3.0 — 2026-12-31（增强睡眠分析能力；电量数值不变）

新增顶层 `sleep_analysis`（详见 [`睡眠分析.md`](睡眠分析.md)）：

| 能力 | 内容 |
|---|---|
| 睡眠结构 | 深/浅/REM/清醒分钟与占比（占睡眠时长）；`staged=false` 时不给结构分（整夜未分期不误判深睡 0） |
| 个人基线 | 不含当晚的近 14 晚中位（时长 / 深睡% / REM% / 评分），<4 晚自动降级为 null |
| 结构分 `quality` | 0–100：时长 40 · 深睡 20 · REM 20 · 连续性 10 · 效率 10；深睡/REM 以个人基线为中心（≥center−5 满分，睡得比平时沉不扣分）；等级 优秀/良好/一般/偏低 |
| 睡眠债 `debt` | 近 7 晚相对个人需求（基线时长夹 6.5–9h）的累计缺口；≥60 分钟时把补觉建议插到 `advice[0]` |
| 作息规律性 | 近 14 晚就寝/醒来时刻标准差（距正午连续小时，跨零点不错位） |
| 近 7 晚趋势 | `trend_7d`：时长/深睡%/REM%/清醒/效率/评分 |
| 中文洞察 | `insights` 最多 6 条：时长对比、结构偏离、夜间清醒、睡眠债、作息波动 |

- **不改电量**：同一输入 `battery` 与 1.2.1 逐位一致（测试锁定 47.1 / 样例 47.6）。
- `_sanitize` 睡眠白名单兼容 `wakeup_cnt` / `latency_min`（小米 raw 无此字段，留着无害）。
- 测试 64 → **72 passed**（新增 `tests/test_mi_sleep_analysis.py` 8 项）。

## 1.2.1 — 2026-12-31（第二层性能微优化，输出逐位不变）

依据：[`优化报告-1.2.md`](优化报告-1.2.md) §1.2.1。纯等价变换，同一输入下输出与 1.2.0 逐字段相同（仅 version 与新增基准脚本不同）。

| 改动 | 效果（同口径：合成 28 晚 + 全量 96 点/天心率/压力序列） |
|---|---|
| `_fnum`/`_num` 对 float/int 走免 try/except 快路径 | `_sanitize` 从 compute 主要开销降为次要 |
| 主循环 `_clip` 内联为比较赋值（5 处热路径） | 省 5 千次/次函数调用 |
| `t0` 步进累加代替每步 3 次 datetime 构造；整步 `step_h` 恒量，仅跨 `now` 一步按实际时长 | 每步 datetime 运算 6 → 2 次 |
| `_stage_at` 二分内联到主循环；运动段检查前置（空列表不做 any） | 省 2.7 千次/次调用 |
| `mi_ingest 2.2.1`：`_local_dt` 改 epoch 基准加法（与 timezone-aware 写法数值等价，附测试）；共享 JSONDecoder | ingest 80 → 64 ms |
| 新增 `examples/bench.py` 基准脚本；新增 4 项回归（24h 轨迹网格、零长/反向睡眠窗、重复调用逐字节一致、越界值夹取） | 测试 60 → **64 passed** |

基准对比（bench.py 同口径）：compute 72.4 → **7.3 ms（9.9×）**；真实全量导出端到端 98 → **73 ms（3.0×，相对 1.1.0）**。

## 1.2.0 — 2026-12-31（性能 / 稳定性 / 体验优化，算法结论不变）

依据：[`优化报告-1.2.md`](优化报告-1.2.md)（基准：真实全量导出 238 晚 + 7,212 心率点）。

| 类别 | 改动 | 效果 |
|---|---|---|
| 性能 | 心率/压力序列在入口一次规范化，compute 预建二分索引（`bisect` + 线性插值）；无序列日按常量；睡眠分期查询改二分；`mi_ingest` 夜间最低心率改二分切片 | ingest 166→**80 ms**；compute 54→**18 ms**；端到端 220→**98 ms**（2.2×） |
| 稳定性 | `_sanitize` 深度规范化（NaN/Inf/字符串数字/负时长/乱序分期/非法日期/非 dict 记录自动修复或丢弃，写 `confidence.warnings`）；非 dict/空睡眠/时间早于数据给出明确 `ValueError`；`now` 带时区按 `tz_offset_min` 换算（+08:00 与 Z 同刻同结果）；不改动入参；多线程确定性；严格 JSON（`allow_nan=False`） | 脏数据不再整条崩溃；输出永远有限、合法 JSON |
| 体验 | 新增 `summary` 一行摘要；CLI `--version`、缺文件/坏 JSON/非 UTF-8 中文报错；`--summary` 直接以摘要开头 | Agent / CLI 可直接朗读摘要 |
| 兼容 | 入口与既有字段不变；`mi_ingest` 2.2.0 新增 `derived.tz_offset_min`；算法版本 1.2.0 |
| 测试 | 原 53 项全部保留 + `tests/test_mi_battery_v120.py` 7 项 = **60 passed** | 覆盖脏数据、非法输入、时区、不改入参、并发、乱序序列 |

## 1.1.0 — 2026-12-30（真实数据回测校准）

依据：一份 2023-03 至今的小米全量导出（238 晚睡眠、其中 6 天有分钟级心率/压力/HRV）。
做法：先把导出接到 `mi_ingest` 的 entries 口径，再以「每天 23:59 为 now、只用当天及
之前的数据」逐日重放 238 天，看逐日输出与真实生理状态（睡眠评分、心率、压力、
HRV）是否自洽。完整数字见 [`回测报告-小米身体电量1.1.md`](回测报告-小米身体电量1.1.md)。

### 修缺陷（必须改）

| # | 问题 | 改法 | 证据 |
|---|---|---|---|
| 1 | 小米导出里近一半夜晚只有一段 `unknown`（有睡眠时长、无深/浅/REM 标注）。旧版把 `unknown` 当无效分期丢掉，空档填补再把整夜当 `awake` → **整夜充电 0 点** | `mi_ingest` 把 `unknown / unclassified` 按**浅睡**计；分钟数记 `unknown_stage_min`，`stage_source=unknown_as_light`，`confidence.warnings` 提示 | 238 晚里 123 晚整夜 unknown。1.0.0 回测：129 晚充电 0 点、108 个早晨电量 <10、晨起电量与睡眠评分**负相关（−0.36）**；修正后充电 0 点仅剩 1 晚（数据起点那晚），相关 +0.51 |
| 2 | `datetime.utcfromtimestamp` 自 Python 3.12 起废弃，每次换算都打 DeprecationWarning | 改用 `fromtimestamp(ts, tz=timezone.utc)` 再转本地偏移，语义不变（返回 naive 本地时刻） | 单测断言源码无 `.utcfromtimestamp(`，且调用时不产生 DeprecationWarning |

### 校准（保守微调）

| # | 参数 | 1.0.0 | 1.1.0 | 依据 |
|---|---|---|---|---|
| 3 | `ANCHOR_GAIN` | 0.35 | **0.40** | 残差 1 阶自相关 0.63（偏差会延续数日，不是纯噪声），说明锚定偏保守；增益 +14% 后逐日晨起电量与观测的相关系数 0.40→0.51、\|残差\|>20 的天数 32%→21%，日间抖动反而下降（14.0→13.6） |
| 4 | `ANCHOR_MAX_POINTS` | ±12 | **±18** | 1.0.0 的夹取上限低于残差绝对值的中位数（16.4），63% 的早晨被削平、实际修正被限在 4.2 点/天；新上限覆盖约 P57，夹取率 45%，单日最大修正 7.2 点 |
| 5 | 压力基线 `_stress_baseline` | 只认 `stress_series` 的 p35 | 无序列时退回**近 14 天日均的 p35**（需 ≥5 天） | 小米导出只有日级压力（无分钟级序列），旧版在这种情况下 `p35=None` → 压力权重完全失效；现在日级数据也能参与放电 |

### 检核后维持不变（附理由）

| 参数 | 现状 | 为什么不动 |
|---|---|---|
| 睡眠充电 深 14 / 浅 8 / REM 8 / 午睡 7（点/h） | 不变 | 设备睡眠评分几乎只看时长（回归：评分 ≈ 31 + 5.7×小时，深睡占比系数 1.5、REM −0.4，等于不区分分期），无法用它给分期定权；各权重方案与评分的相关都在 0.72–0.73 之间，没有哪一种更优。故维持生理学先验（深睡 > 浅睡 = REM），不作拟合 |
| 运动剔除 65% HRR / 连续 15 分钟 | 不变 | 唯一一次真实运动（12-27，中等强度活动 85 分钟）在 0.60–0.70 HRR 之间检出时长完全相同（60 分钟），阈值落在平坦区；0.55 会把时间放宽到 75 分钟但样本仅 1 次，不足以改。其它 5 天 0 误报 |
| 压力权重 每分 +1%、上限 1.6 倍；低于基线 −0.6%/分，下限 0.85 | 不变 | 只有 6 天日级压力（日均 26–32，p35 = 26），实际压力乘子只在 1.00–1.06 之间动，样本不足以估权重；方向（压力高 → 掉电快）在单测里保持 |
| HRV 减免 0.25、区间 0.78–1.12 | 不变 | 只有 5 晚 HRV（12-26 起），建不出稳定基线；保留 1.0.0 系数与冷启动带宽 |
| 缺心率时 `hr_mult=1.0` | 不变 | 6 天有心率的日子里，全天平均 `hr_mult` 为 0.92–0.97（白天时段接近 1.0），默认 1.0 与实测一致，不算系统性偏罚 |
| `BASE_RATE=3.6`、`NAP_RATE=7`、午睡 90 分钟上限 | 不变 | 中位夜晚充 54 点 / 中位白天耗 59.7 点（1.1.0 回测），量级一致；午睡相关记录只有 3 次（22 / 36 / 235 分钟），样本不足 |

### 顺带修复（不改变样例输出）

- **预测的典型就寝时刻改为跨零点取中位**：`_forecast` 原来把就寝时刻换回“钟点小时”后直接取中位数，23:30 与 00:30 交替时会被平均到 **12:00**（真实数据上实测输出 02:52，实际就寝约 01:17）。现改为对「距正午的连续小时」取中位，再折回当天，样例（每晚 23:10）数值完全不变。

### 兼容性

- `mi_ingest.build_mi_raw(data)` 入参、`mi_battery.compute(raw)` 入参/出参字段**不变**，旧 raw 可直接读；新增字段只有 `sleep[day].unknown_stage_min`、`stage_source=unknown_as_light`、`components.sleep.stage_source/unknown_stage_min` 与一条 `confidence.warnings`。
- 适配层版本 `mi_ingest_version` 2.0.0 → **2.1.0**；算法 `VERSION` 1.0.0 → **1.1.0**。
- 输出数值会变（锚定上限/增益变了），但字段结构、档位、方向一致性（`battery + stress_equiv = 100`）不变。
- 不读取步数与训练字段的白名单未变；测试从 44 增至 **52**。

## 1.0.0 — 2026-12-30（首版）

- 从「小米身体压力 1.1.0」重写为独立的「身体电量」：单一电量标量、睡眠分期充电、清醒按心率/压力/HRV 放电、运动时段剔除、晨间锚定、HRV 冷启动置信度。
- 移除三池、ATL/CTL/ACWR、TRIMP、训练负荷、训练模式识别、步数（NEAT）。详见 `docs/小米身体电量v1.1.md`。
