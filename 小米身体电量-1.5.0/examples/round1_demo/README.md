# Round-2 personal agent 学习闭环端到端演练产物（xiaomi）

> **数据诚实声明**：本目录不含任何真实用户数据。底稿为本仓 `examples/sample_raw.json`（14 晚样例），
> 其后数据由 `examples/run_round1_demo.py` 按固定 `seed=42` 与写死的分段物理制度合成；`blind_readiness.json`
> 是按模拟公式生成的**模拟主观精力分**（1–10 分，起床 120–360 秒记录），不是真人盲测。
> 演练目的是把指南的学习闭环、门禁拦截、冻结保持、设备隔离与回滚触发做成**可重复执行、可逐条对表**的事实，
> 不作为个人生理参数在真实世界已校准的证据。

## 复现命令（零网络、零新依赖、确定性）

```bash
python3 examples/run_round1_demo.py
# 或写到指定目录核对逐字节一致：
python3 examples/run_round1_demo.py --out-dir ./round1_demo_check
```

连续两次运行生成的所有文件（含 `run_record.json` 与 `manifest.json`）**逐字节一致**：逻辑时间不取墙钟，
记录内只用相对路径/文件名与 SHA-256。设备版本库目录 `_work_registry` 在演练末尾清理，
若要单独检查版本库文件布局，可调用 `R.Registry(root, device_id=...)` 自行复建（导出 envelope 均已落盘）。

## 三个核心参数集文件的口径（避免“第一代”歧义）

- `initial_active_params.json`：**初始引导 active（INIT-01）**，版本 v1，截止 2027-01-01。
  四个时序参数为：
  `{"sleep_charge_discount": 1.2, "stress_sensitivity": 1.0, "anchor_residual": -6.0, "anchor_gain": 0.55}`
- `first_personal_params.json`：**第一代经完整闭环正式晋级的个人参数集（P-01 无豁免晋级）**，
  active 版本 v9（来源候选版本 v8，内嵌 previous 为 v1）。
  四个时序参数为：
  `{"sleep_charge_discount": 1.2, "stress_sensitivity": 1.0, "anchor_residual": -8.0, "anchor_gain": 0.55}`
- `final_active_after_rollback_params.json`：**R-03 回滚后的当前新 active**，
  版本 v11（生成更大单调版本号，参数值恢复至被内嵌 previous 保存的良好版本，曲线经 SHA-256 断言完全恢复）。
  四个时序参数为：
  `{"sleep_charge_discount": 1.2, "stress_sensitivity": 1.0, "anchor_residual": -6.0, "anchor_gain": 0.55}`
- `rolled_back_active_params.json`：**R-03 回滚执行前被替换的线上旧 active**，
  版本 v9（本次回滚的触发对象，参数值保留作前后对照）。
  四个时序参数为：
  `{"sleep_charge_discount": 1.2, "stress_sensitivity": 1.0, "anchor_residual": -8.0, "anchor_gain": 0.55}`

## 决策点与指南规则核对索引（run_record.json `decisions`）

| step | category | rule_id | 动作 | active 前 -> 后 | 核心依据 |
|---|---|---|---|---|---|
| 1 | init | INIT-01 | set_initial_active | None -> 1 | adopt_temporal_validated_update:sleep_charge_discount,anchor_residual,anchor_gain |
| 2 | archive | P-02 | archive_candidate_keep_active | 1 -> 1 | cd=None sd=None gates=None proxy_only=True |
| 3 | archive | P-03 | archive_candidate_keep_active | 1 -> 1 | cd=0.005208333333333259 sd=0.023064281711033807 gates=False proxy_only=False |
| 4 | archive | P-04 | archive_candidate_keep_active_by_policy | 1 -> 1 | cd=0.010256410256410331 sd=0.03931861476197562 gates=True proxy_only=False |
| 5 | archive | P-03 | archive_candidate_keep_active | 1 -> 1 | cd=-0.03208556149732622 sd=-0.058049968766853866 gates=False proxy_only=False |
| 6 | archive | P-03 | archive_candidate_keep_active | 1 -> 1 | cd=-0.06703910614525144 sd=-0.1533118711736151 gates=False proxy_only=False |
| 7 | archive | P-04 | archive_candidate_keep_active_by_policy | 1 -> 1 | cd=0.02472527472527475 sd=0.026413397540683836 gates=True proxy_only=False |
| 8 | promote | P-01 | promote_candidate_to_active | 1 -> 9 | cd=0.03157894736842104 sd=0.059701574633212684 gates=True proxy_only=False |
| 10 | freeze | F-01 | hold_current_active_freeze_baselines_keep_previous | 9 -> 9 | baseline_frozen=True cold=False policy=hold_cold_or_frozen |
| 11 | rollback | R-03 | rollback_active_to_embedded_previous_with_new_monotonic_version | 9 -> 11 | W1 cd=-0.067 sd=-0.069 trig=True; W2 cd=-0.208 sd=-0.503 trig=True |

## 其他文件说明

- `run_record.json`：全程步骤、CLI 调用退出码、所有决策点（含 `basis` 实测值/阈值/布尔条件/参数 diff）、护栏与攻击负例验证、最终状态摘要。
- `blind_readiness.json`：带 `score` / `wake_at` / `recorded_at` 的模拟盲测分（`timing_mode=verified_timestamps`，runner 逐日核验 0–600 秒硬边界）。
- `synthetic_full_raw.json`：合成扩展全量输入，可直接手动跑 `personal_agent_runner.py` 各子命令复核。
- `walkforward_*.json`：策略级 walk-forward 报告（只验证策略、不直接晋级单版）。
- `shadow_*.json`：C1 无盲测代理 shadow、各周候选外部盲测 shadow、冻结候选 shadow 原始报告。
- `window_*_pre_rollback.json` / `window_*_after_rollback.json`：连续 2 个互不重叠 14 天监控窗（2027-05-28 等）的回滚前后对照。
- `r03_rollback_evaluation.json`：R-03 规则纯函数评估输出（符号约定 delta = current - reference）。
- `audit_sample_only.json` / `audit_summary_sample.txt`：对原始 `sample_raw.json` 跑 `audit --summary` 的结果（含 3–16h 有效晚数、设备评分晚数与最后 ≤28 晚 `b=50.0` 重算范围）。
- `audit_full_history.json`：完整历史上 `audit` 输出（`replay_sleep_date_count=28` 封顶实证）。
- `archived_and_frozen_ledger.json`：被归档/冻结候选的非破坏性台账（原候选 envelope 仍保留在版本库中不被覆盖）。
- `manifest.json`：除自身外全部文件的 SHA-256 与字节数，供完整性核对。
