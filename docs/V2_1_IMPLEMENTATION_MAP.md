# V2.1 实现映射（Cursor 执行版）

创建日期：2026-11-09。  
配合：`docs/V2_1_AUDIT.md`、`docs/V2_1_ARCHITECTURE.md`、`docs/V2_1_DATA_GAP.md`、`docs/V2_1_RESEARCH_MODE.md`。

**本文件回答：Plan 每一项落在哪个现有文件、要改什么、要新建什么、依赖什么。**  
在映射确认前不批量空建模块。

---

## 0. 口径对齐（两份文档如何一起用）

| 文档 | 管什么 |
| --- | --- |
| `V2_1_RESEARCH_MODE.md` | **探索主路径**：最近五年全历史、全信号、独立 10 万、默认重叠持仓；探索榜**不**用时间留出当门槛 |
| 本执行版 Plan Phase 6 | **严格验证副路径**：Train/Val/Test 或季度冻结，单独「严格样本外」榜，可为空；**不得**用探索成绩冒充已验证 |

固定规则两边一致：本金 10 万、非组合账户、沪深非北交、历史日 ST、停牌平盘简化、ETF 全 T+1、不下单、无信号可空仓、不新建第二套成交价引擎。

磁盘现状（映射时快照，会变）：V2 job `done≈4253/10000`（旧切分口径）；V1.4 策略文件 23925（33 池）；RAW 股票≈4477、ETF 1592。

---

## 1. Phase 0 审计 — 状态：已完成文档

| Plan 要求 | 落点 |
| --- | --- |
| 审计报告 | `docs/V2_1_AUDIT.md`（已有） |
| 实现映射 | **本文** `docs/V2_1_IMPLEMENTATION_MAP.md` |
| 架构映射 | `docs/V2_1_ARCHITECTURE.md` |
| 数据缺口 | `docs/V2_1_DATA_GAP.md` |
| 研究模式 | `docs/V2_1_RESEARCH_MODE.md` |

不再重复空审计；下列为改造方案与文件表。

---

## 2. Phase 1 历史数据与每日股票池 — P0 下一步

| 任务 | 复用 | 修改 | 新建 |
| --- | --- | --- | --- |
| `is_stock_eligible(symbol, trade_date)` | `factory_universe.py`（名/北交初筛） | 改为按日；未知 ST → `ST_STATUS_UNKNOWN` | `lab/eligibility.py` |
| 历史 ST | — | 禁止用 `utils/fetch_st_history.py` 当时间线 | ST 真源接入或正式阻断标记；表/CSV TBD |
| `build_stock_universe(trade_date)` | `delist_history.csv`、`raw_store` | — | `lab/universe_pit.py` + 日快照存储 |
| 北交排除 | `is_bj_code` | 池构建强制调用 | — |
| 停牌平盘 | — | — | `normalize_suspended_bar`（`halt_fill.py` 或 `market_store`）+ `suspension_flat_assumption` |
| 字段标准化 / version | `daily_bars_raw`、`adj_factor` | 只追加列或视图；**成交仍 RAW** | coverage 报告 |
| 历史评级 | `daily_universe` / `historical_trend` | 仅当日及以前；缺评级实验打标 | — |
| `reports/data_coverage_report.json` | `factory_data.inspect_store` | 扩展字段 | `reports/` 写出 |

**验收挂钩测试（先写测）：** `tests/test_eligibility.py`、`tests/test_universe_pit.py`、`tests/test_halt_fill.py`；回归 `test_factory_data.py`。

**阻塞：** 无可信 ST 历史日数据时，严格全市场池标 `BLOCKED_ST_HISTORY` / `ST_STATUS_UNKNOWN`，不猜非 ST；其他不依赖 ST 日的模块可继续。

---

## 3. Phase 2 统一回测执行 — P0

| 任务 | 复用 | 修改 | 禁止 |
| --- | --- | --- | --- |
| 成交价/费用/涨跌停/整手 | `optimizer_lite.walk_symbol`、`trading_rules_provider` | 抽可测的 fill 辅助；显式过户费假设 | 新建第三套引擎；改 `execution_loop` 当主路径 |
| 信号与成交分离 | 已有 T+1 | 单测钉死 | 收盘价当日成交 |
| 默认多实例重叠（研究模式） | fill 函数 | **包装层**并行独立持仓；`allow_overlap` 可关 | 静默丢信号 |
| 交易明细字段 | 现 trade dict | 扩展 snapshot/MAE/MFE/未完成状态 | 未平仓混入完整胜率 |
| ETF 费用 | board=ETF 印花税 0 | 独立滑点/费率配置入口 | 与股票混榜 |
| 回撤语义 | — | 报告拆：单笔 MAE、回吐、序列回撤；禁称组合 MDD | — |

**文件：** 主改 `lab/optimizer_lite.py`（薄）、新建 `lab/independent_trades.py`（多实例调度）、测 `tests/test_independent_trades.py`。  
**组合账户：** `execution_loop.py` 只读对照。

---

## 4. Phase 3 策略 DSL 与自动生成 — P1

| 任务 | 复用 | 修改 | 新建 |
| --- | --- | --- | --- |
| DSL JSON | `factory_dsl.py` | 升到 Plan 结构（entry/exit/holding/risk/cooldown/execution_policy） | 校验器 |
| 原子条件 | `ENTRY_TEXT`、`EXIT_TEXT`、`features.py`、`v14_engine._mask` | 逐步挂新原子；未实现原子不得声称已搜 | — |
| Hash / 血缘 | `strategy_hash`、`factory_store.strategy_definitions` | 规范化去重、冗余条件检测 | — |
| 种子库 | 现有 B01 等 | 文档化种子列表 | `factory_seeds.py`（可选） |

**禁止：** 复制同规则改名冲实验数。

---

## 5. Phase 4 自动搜索引擎 — P1

| 任务 | 复用 | 修改 |
| --- | --- | --- |
| 随机/网格/变异/交叉 | `factory_dsl`、`v14_engine`、`factory_run` | 五年全信号主跑；profile quick/standard/deep |
| 断点/暂停 | `PAUSE`、`completed_ids`、`research_jobs` | 保留并加固幂等 |
| 多目标榜 | `summarize`、`v14 library` | 按 RESEARCH_MODE 指标集；交易数门槛可配 |
| 反向挖掘 | V1.4 mined | 只产假设 → 再前向回测 |
| Worker | 现单进程 | 有需要再加；不先上 Optuna |

**旧 `v2-stock`：** 只读旧口径；新 job_id + `research_mode=five_year_full_signal`。

---

## 6. Phase 5 ETF 专项 — P1

| 任务 | 复用 | 修改 |
| --- | --- | --- |
| 行情 | `raw_store` ETF 1592 | `build_etf_universe(trade_date)`；当日 amount 门槛 |
| 搜索 | `walk_symbol` board ETF | 独立 job / 独立榜；分类分榜（有数据才分） |
| 文案 | 页面 etf note | 现货清单 ≠ 历史池 ≠ 已回测数 三分开展示 |

---

## 7. Phase 6 严格验证 — P0（副路径，可空榜）

| 任务 | 复用 | 规则 |
| --- | --- | --- |
| 切分/冻结 | `walk_forward.py`、旧 `frozen_reference` | 仅写入「严格样本外」状态；**不**门控探索榜 |
| purge/embargo | `walk_forward` | 持有期重叠处理 |
| DSR/PBO | `factory_stats`、`overfitting.py` | 诊断附注 |
| 合格门槛 | 可配置 | 无合格则显示暂无；禁止降门槛填榜 |

与 RESEARCH_MODE：**探索榜**全五年；**严格榜**另算，可为空。

---

## 8. Phase 7–8 进化与知识库 — P1

| 任务 | 复用 | 修改 |
| --- | --- | --- |
| 变异交叉/多样性 | `mutate_spec`、`cross_spec` | Elite/失败库；强制差异度 |
| 血缘 | `strategy_lineage` | 写满 parent/generation/ops |
| 知识卡 | `strategy_knowledge` | `factory_knowledge.py`；必须挂 experiment_id；禁空想 |
| 检索 | sqlite | 全文优先；不上向量库 |

---

## 9. Phase 9 CLI / 调度 / 页面 — P1

| 任务 | 落点 |
| --- | --- |
| CLI | 扩展现有 `./strategy-lab`（`lab/cli.py`），子命令对齐 Plan；不必另起 `strategy-factory` 二进制 |
| 调度 | 后置；先 CLI 可跑通 |
| 页面 | `research_page.html` + `app.py` 只读：任务进度、探索榜、严格榜（可暂无）、ETF 分榜、知识折叠；固定过拟合提示 |

---

## 10. Phase 10 端到端与性能 — P0

| 任务 | 内容 |
| --- | --- |
| 回归 | `test_v14_engine`、`test_optimizer_lite`、`test_research_api`、`test_factory_*` |
| 一致性 | 同策略同数据双跑 trade hash 一致 |
| 旧数据 | 不改 `results/v14`、`DYN_*`、旧 `v2-stock` 行 |
| 性能 | standard≥1000 以机器为准；记成功/失败/跳过/阻断 |

---

## 11. 建议改造顺序（确认后执行）

```text
① Phase 1：eligibility + PIT 池 + 停牌平盘 + coverage 报告（测试先行）
② Phase 2：多实例独立成交包装 + 明细字段（钉死 T+1/费用单测）
③ Phase 3–4：DSL 扩展 + 五年全信号搜索 job（新 job_id）
④ Phase 5：ETF 独立池与搜索
⑤ Phase 6：严格冻结副路径（可空）
⑥ Phase 7–8：进化与知识卡
⑦ Phase 9–10：CLI/最小页/端到端
```

---

## 12. 明确不复用 / 不碰

| 项 | 原因 |
| --- | --- |
| `sync_market` unlink 清库 | 毁数据 |
| `execution_loop` 作工厂主路径 | 组合账户 |
| `fetch_st_history` 当前 ST 回填全史 | 违反按日 ST |
| 用今日名单/评级回填历史池 | 未来函数 |
| qfq 当成交价 | 禁止 |
| 8765/5173/8790 | 生产端口 |
| 改写 23925 / DYN / 旧 factory 行 | 追加新版本即可 |

---

## 13. 改造方案一页纸（供确认后开工）

1. **不推倒、不第二套成交价**：继续 `walk_symbol` 填价；外加多实例调度满足五年全信号+默认重叠。  
2. **先数据再海搜**：无 ST 日状态则严格池阻断/降级，探索可标未知；coverage 报告落盘。  
3. **双榜**：探索榜=五年全样本多目标；严格样本外榜=冻结验证，可「暂无」。  
4. **旧 4253+ 组 v2-stock**：旧口径只读，不升级为新合格。  
5. **CLI 挂 `strategy-lab`**；页面最后、最小。  
6. **每阶段**：测试 → 小改 → 回归 → 按固定格式汇报。

**是否可以进入 Phase 1 编码：文档与映射已就绪；待你确认本映射后立即开始 Phase 1（先写 eligibility / 停牌 / coverage 测试与实现）。**
