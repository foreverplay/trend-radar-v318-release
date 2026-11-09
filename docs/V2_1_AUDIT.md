# V2.1 Phase 0 审计

审计日期：2026-11-09。只读核对仓库与磁盘结果，**本阶段不改业务代码、不改写任何已有实验文件**。

本文是 V2.1 升级基线。早前 `docs/V2_AUDIT.md` 描述的是 V2.0；其中若干数字与门禁状态已过时，以本文为准。

**研究模式修订（同日）：** 探索主口径为「最近五年全历史 + 全信号独立 10 万」；严格样本外为分离副路径（可空）。详见 `docs/V2_1_RESEARCH_MODE.md` 与 `docs/V2_1_IMPLEMENTATION_MAP.md`。下文旧切分仅描述磁盘现状，不作为探索榜验收。

---

## 1. 技术栈与入口

| 项 | 现状 |
| --- | --- |
| 研究 API | `backend/api/app.py`，端口 **8791** |
| 研究页 | `backend/api/research_page.html` |
| CLI | `./strategy-lab` → `research_lab.lab.cli` |
| Python | 项目 `.venv`（3.9.6） |
| 行情库 | `research_lab/data/raw_store.sqlite` |
| 参考 CSV | `delist_history.csv`、`industry_history.csv`、`corporate_actions.csv` |
| 生产板 | 8765 / 5173 / 8790，审计与升级不得动这些端口 |

---

## 2. 两套回测逻辑（必须统一口径）

仓库里确实存在两套成交路径，**V2.1 不得再开第三套**。

| 路径 | 文件 | 用途 | V2.1 态度 |
| --- | --- | --- | --- |
| A. 组合账户 | `research_lab/execution_loop.py` | V1.0/V1.2 连续账户、DYN_*、每日选股回测 | 只读对照，**不是**工厂主口径 |
| B. 独立 10 万 | `research_lab/lab/optimizer_lite.py` → `walk_symbol` | V1.3 Lite / V1.4 / 当前 V2 factory | **唯一正式成交入口** |

费用、涨跌停、整手：`research_lab/trading_rules_provider.py`。ETF 卖出印花税为 0；涨跌停对 ETF 仍是诊断假设 10%。

指标：`research_lab/lab/features.py`（MA、ATR、RSI、MACD、ADX、波动率、可选 RS）。

---

## 3. 「2053 组实验」实际来源（必须分清）

计划文案里的「2053」应对齐 **正在跑的 V2 factory 批次进度**（审计时已超过该数），**不是** V1.4 全库。

| 结果集 | 数量（审计时） | 股票池 | 生成方式 | 可否当 V2.1 合格榜 |
| --- | --- | --- | --- | --- |
| V1.4 股票策略 JSON | **23925**（`results/v14/catalog.json`） | 历史每日池 **33** 只 | `v14_engine.search_stock` 网格/随机/fast | 否（有限样本、幸存者偏差） |
| V1.3 Lite `L*` | `results/v13_lite` 约百级文件 | 同上 33 只 | `optimizer_lite` | 否 |
| DYN_* 组合账户 | 36 个目录 | 动态 A 级、共享资金 | `daily_universe` + `execution_loop` | 否（不是独立 10 万） |
| V2 factory | **defs≈2563 / completed≈2562**，job `v2-stock` budget 10000，done≈2553+ 仍在跑 | 合格 RAW 股票约 **2000+**（缓存仍在涨） | `factory_dsl.generate_specs` + `factory_run.run_job` | **否**（旧切分+单持仓口径；见第 7 节与 RESEARCH_MODE） |

V1.4 单票文件示例字段：`strategy_id`、`spec.conditions`、`spec.exit`、`metrics`、`trades`、`labels=LIMITED_UNIVERSE,SURVIVORSHIP_BIASED`。

旧结果 **禁止改写、禁止混入 V2.1 五年全信号排行榜**。质量等级应标为旧数据 / 有限池探索 / 旧切分口径。

---

## 4. 已有功能：可直接复用

1. **独立成交**：`walk_symbol`（T+1 次日开盘、费用、涨跌停拒单、同票持仓不叠加）。
2. **指标面板**：`features.add_indicators` + `optimizer_lite._entry_columns`（B01–B11 等）。
3. **买卖原子文本**：`ENTRY_TEXT` / `EXIT_TEXT` / `v14_engine.ATOM_TEXT`。
4. **汇总与拒绝原因**：`summarize`、`rejection_reasons`。
5. **V1.4 挂起赢家门禁**：`open_count>0` 且（无亏损或 exit 以 `profit_` 开头）不进榜——**必须保留**。
6. **季度冻结雏形**：`frozen_reference`、页面 fast_oos；语义是事后切片，不是「季度开始前冻结」。
7. **库筛选 API**：`GET /api/research/v14/library`。
8. **RAW 行情追加**：`market_store._append_bars` / `cache_missing_stocks`（勿调用会 `unlink` 库的 `sync_market`）。
9. **参考清单填充**：`factory_fill.fill_reference`（上市/退市、申万行业生效、已实施分红送转）。
10. **PBO 雏形**：`lab/overfitting.py`；walk-forward 切窗：`lab/walk_forward.py`（未接到 factory 主流程）。
11. **V2 骨架（未达标）**：`factory_dsl` / `factory_store` / `factory_run` / `factory_stats` / `factory_data` / `factory_universe`。

---

## 5. 缺失功能：V2.1 必须新增

对照本轮 Plan，下列项 **未完成或不可验收**：

| 能力 | 现状 | V2.1 要求 |
| --- | --- | --- |
| `is_stock_eligible(symbol, trade_date)` | 仅有按**当前名称**的 `eligible_stock` | 按历史日 ST、上市/退市、交易所返回原因 |
| 历史 ST 时间线 | `st_status.csv` **不存在**；`fetch_st_history` 只有当前 ST | 不可得则 `BLOCKED_ST_HISTORY`，禁止默认非 ST |
| `build_stock_universe(trade_date)` | 33 只评级池 ≠ 全市场 PIT 池 | 按上市状态重建每日快照，禁止用今日名单回填 |
| `build_etf_universe(trade_date)` | ETF 有 RAW 行情，策略几乎只跑 3 只 | 按上市日 + **当日**成交额动态筛 |
| 停牌填充标记 | 政策写「当 0%」，引擎未实现合成 K 与 `trade_status` | 价延续、量额 0、不可触发假突破；成交顺延 |
| 完整 DSL JSON | 仅 conditions+exit 扁平结构 | universe/market/entry/exit/holding/risk/cooldown/execution_policy |
| 冗余条件检测 | 无（如 vol≥1.2 与 ≥1.5 并存） | 必须识别 |
| 挂起赢家门禁进 factory | **未接入** `score_experiment` | 固定止盈未平仓亏损不得称合格 |
| Quick/Standard/Deep + worker 队列 | 单进程 `run_job` | 档位、队列、幂等、重试 |
| 五年全信号 + 默认重叠多实例 | 现 `walk_symbol` 单持仓；factory 切 2024/2025/2026 | 按 RESEARCH_MODE 改造；旧切分废弃 |
| Elite 多样性 / 知识卡片检索 | 表有、知识行≈0 | 永久卡片 + 失败经验检索 |
| `strategy-factory` CLI 全家桶 | 部分挂在 `strategy-lab factory` | Plan 命令集未齐 |

---

## 6. 数据层快照（审计时）

| 指标 | 值 |
| --- | --- |
| `daily_bars_raw` 股票代码数 | ≈ **3948**（缓存仍在跑） |
| ETF 代码数 | **1592** |
| `adj_factor` 覆盖 | ≈ **3934** |
| `factory_data` 正式状态（磁盘 JSON） | 曾报 **ALLOWED**，eligible≈2016（当时缓存水位） |
| 政策豁免（V2.0） | 当前名 ST 剔除、停牌不建表、不要指数成分、不要北交、ETF 全 T+1 |
| 退市参考 | `delist_history.csv` 有 |
| 停牌表 | `suspend_calendar.csv` 几乎空 |
| ST 历史 | **缺失** |
| 33 只每日评级库 | `historical_daily_universe.sqlite`，33 symbols |

**V2.1 与 V2.0 政策冲突（关键）：**

- V2.0：用当前名称含 ST 直接剔除整只股票。
- V2.1：必须按 **交易日** 判断 ST；ST 之前的历史仍可研究；无历史 ST → **阻断**，不得猜非 ST。

因此 V2.0 的 `POLICY_WAIVERS` **不能**原样当作 V2.1 Phase 1 验收。指数成分「暂不要」与 V2.1 一致，可保留。

---

## 7. 正在跑的 V2 批次：可用作探索，不可作 V2.1 合格证明

- 命令：`./strategy-lab factory run --budget 10000`
- 簿：eligible RAW 股票（审计时 books≈2166）
- **旧口径**：训练 ≤2024-12-31 / 验证 2025 / 测试 2026；与现行 RESEARCH_MODE 冲突，仅作历史实验。
- 持久化：`results/v2/factory.sqlite` + 可选 `trades/*.json`。
- 曾出现「样本外测试通过」且几乎纯 `profit_*` 退出的条目：**不得**写入新五年全信号榜；未平仓与利润目标退出须诚实展示，禁止为抬胜率删亏损已平仓。

页面 V2 区应按 RESEARCH_MODE 改为「最近五年全历史搜索」文案；旧 report 字段在改造前可读但不当作新模式验收。

---

## 8. 搜索 / 验证 / 进化现状

| 能力 | 实现位置 | 评价 |
| --- | --- | --- |
| 随机组合原子 | `factory_dsl.generate_specs` | 仅已有 ENTRY/部分 ATOM + EXIT，**不是**完整指标 DSL |
| 网格/fast | `v14_engine` | 绑在 33 只池 |
| 变异/交叉 | `mutate_spec` / `cross_spec` | 有，血缘表几乎空 |
| 断点续跑 | `completed_ids` + specs JSON + PAUSE 文件 | 可用；无多 worker |
| 训练/验证/测试 | `factory_stats.split_trades` | **旧代码**；V2.1 主路径取消切分 |
| 季度冻结 | `frozen_reference` | 旧页面能力；不再驱动新榜 |
| 反向挖掘 | V1.4 mined 特征 | 假设级，未进 factory DSL 闭环 |

---

## 9. 数据库与文件

### 行情 `raw_store.sqlite`

- `daily_bars_raw`：symbol, trade_date, OHLC, volume, amount, price_basis, source, adjust, security_type  
  **缺**：prev_close、change_pct、trade_status、ingest_time、data_version（计算时现算）
- `adj_factor`：研究用，**禁止当成交价**
- `symbol_meta`：当前 name/industry，非 PIT
- `index_bars`：环境/RS，**不作成分过滤**

### V2 `factory.sqlite`

已有：`strategy_definitions`、`strategy_experiments`、`strategy_validation`、`strategy_lineage`、`strategy_knowledge`、`research_jobs`。

相对 Plan 仍缺或未用满：`data_snapshots`、`hypotheses`、`market_regimes`、`features`、完整 `trades` 表、知识全文检索、validation_runs 版本快照。

### 禁止覆盖

- 不删不改 `results/v14/**`、`DYN_*`、`v13_lite`、已有 `V*.json` / `L*.json`
- 不 `unlink` `raw_store.sqlite`
- V2.1 新实验另开版本字段或新 job_id，追加写入

---

## 10. 测试基线（回归必须继续绿）

| 测试 | 作用 |
| --- | --- |
| `tests/test_factory_data.py` | 数据门禁 / ST·BJ 名过滤 |
| `tests/test_factory_v2.py` | DSL≥1000 去重、切分、暂停续跑 |
| `tests/test_v14_engine.py` | V1.4 引擎 |
| `tests/test_optimizer_lite.py` | 独立 10 万 |
| `tests/test_daily_universe.py` | 33 只每日池 |
| `backend/api/test_research_api.py` | 页面文案：研究实验室、每日选股、V1.0 对照、无 15.31 |
| `tests/test_lab_v1.py` 覆盖 | `formal_allowed` 仍可为 False（2026 规则 not_applied） |

---

## 11. 研究页接口（最小改造面）

已有：`/api/research/v14/*`、`optimizer/*`、`universe/summary`、`screen`、`/api/research/v2/report`。

V2.1 Phase 9 仅需增量：搜索任务状态、最值得研究候选（非下单）、ETF 独立榜、知识洞察折叠区。**不要**为工厂另起整页。

---

## 12. Phase 0 验收核对

1. 未修改已有实验数据：是（本阶段只写文档）。
2. 未覆盖历史实验结果：是。
3. 明确 2053/批次来源：是 → V2 factory job，不是 23925。
4. 明确回测真实入口：是 → `walk_symbol`；组合路径仅对照。
5. 给出文件级升级映射：见 `docs/V2_1_ARCHITECTURE.md`。
6. 数据缺口：见 `docs/V2_1_DATA_GAP.md`。

**结论：Phase 0 完成。研究模式以 `V2_1_RESEARCH_MODE.md` 为准。下一步 Phase 1 仍先做资格/PIT 池与数据缺口；搜索主路径改为五年全信号与多实例独立成交后，再用多目标榜展示，不再设严格样本外合格门槛。**
