# backtest/ —— 真实导出回测脚手架（不含任何数据）

给「小米身体电量」做参数校准/回归用。脚本只读你本机的导出目录，不写死路径、不联网。
结果与结论见 [`../docs/回测报告-小米身体电量1.1.md`](../docs/回测报告-小米身体电量1.1.md)。

| 文件 | 作用 |
|---|---|
| `export_adapter.py` | 小米导出（`sleep.json` / `heart_rate.json` / `heart_rate_daily.json` / `stress_daily.json` 的 `records`）→ `mi_ingest` 认的 `entries`；顺带从 `sleep.raw.segment_details[].avg_hrv` 取近几晚 HRV，从 `sleep.raw.sleep_score` 取睡眠评分 |
| `run_backtest.py` | **逐日滚动回放**：每天把 `now` 设为当天 23:59 且只喂当天及之前的数据，重放 28 晚窗口，输出逐日行 + 摘要（残差、削平率、相关、抖动） |
| `sweep_anchor.py` | 锚定参数网格（增益 × 夹取上限），每格全量重放一次 |

```bash
# 在包根目录
python3 backtest/run_backtest.py --export /path/to/小米 --out out/v110.json
python3 backtest/sweep_anchor.py --export /path/to/小米 --gains 0.35,0.40 --caps 12,18,24

# 对照旧版：把旧包的 src 指过去
python3 backtest/run_backtest.py --export /path/to/小米 --pkg /path/to/旧版/src
```

## 指标怎么读

| 指标 | 含义 | 期望 |
|---|---|---|
| `residual_*` | 晨间观测 `B_obs` − 锚定前电量；`clip(±cap)` 后再乘增益才是当天修正 | 均值接近 0（无系统偏移）、标准差小 |
| `residual_clip_share` | \|残差\| > cap 的天数占比 | 别太高（太高=上限把修正卡死） |
| `corr_wake_obs` | 晨起电量 vs 生理观测的相关系数 | 越高越好（负值=结论反了） |
| `gap_abs_mean` / `gap_gt20_share` | 晨起与观测的平均绝对差、\|差\|>20 的天数占比 | 越低越好 |
| `jitter_wake` vs `jitter_obs` | 相邻日晨起电量变化的 sd 对比观测自身 sd | 不应明显大于观测（否则在追噪声） |
| `residual_lag1_rho` | 残差 1 阶自相关 | 持续为正 = 系统偏差该修；接近 0 = 修正到位 |

## 说明

- 导出里 `workouts` / `workout_detail` 为空是正常的（手环不记运动）；步数/活动/卡路里不在
  算法白名单，脚本也不转换。
- 导出里没有分钟级压力（只有日级），适配层把日均值放在当日 12:00 一个点上，仅用于回测。
- 心率只有最近约 6 天是分钟级；更早的日子算法按缺测兜底推进，报告里已注明这一限制。
