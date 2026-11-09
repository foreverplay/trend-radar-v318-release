# V2.1 数据缺口

审计日期：2026-11-09。对应 Plan Phase 1 前置条件。缺数时标记阻断，**禁止伪造**。

---

## 1. 总览

| 域 | 状态 | V2.1 影响 |
| --- | --- | --- |
| 沪深 A / 科创 / 创业 RAW 日 K | 缓存进行中，已约 3900+ 只 | 探索可用；全市场验收看覆盖报告 |
| 北交所 | 规则排除 | 代码层必须继续拒绝 |
| 历史 ST/*ST 按日 | **缺失** | **BLOCKED_ST_HISTORY**（严格股票研究） |
| 上市/退市日 | `delist_history.csv` 有 | 可支撑 PIT 上市区间（需过滤 ST/BJ 脏行） |
| 停牌日历 | 基本空 | 简化填充规则可开发；真源日历仍缺 |
| 历史指数成分 | 不要求 | 非缺口 |
| ETF RAW | 1592 只有行情 | 策略层几乎未用全量；缺退市 ETF 系统纳入 |
| 复权因子 | adj_factor 已大面积覆盖 | 仅研究；成交必须 RAW |
| 行业 PIT | 申万生效表有 | 有代码无中文名；E13 类名称需求仍弱 |
| 分红送转 | corporate_actions 有（已实施） | 无配股等完整公司行为 |
| 33 只评级池 | 完整 | 仅旧实验；非全市场池 |

---

## 2. 股票池

### 已有

- `raw_store.daily_bars_raw`（STOCK）+ `symbol_meta`
- 上市/退市参考 CSV（SH/SZ；CSV 可能仍含历史写入的 BJ/ST 名，读取时要滤）
- V2.0 `eligible_stock(code, name)`：北交前缀 + **当前名** ST

### 缺失

1. **按交易日的 ST/*ST 状态表**（code, start, end, st_type, source）  
   - 现有 `fetch_st_history.py` **不能**当历史  
   - 无表 → 严格模式阻断，不得默认「非 ST」
2. `build_stock_universe(trade_date)` 快照存储（按日可重建、可追溯版本）
3. 退市股 RAW：有部分（如 000003 烟测），覆盖是否 ≥ Plan 要求需在 Phase 1 报告量化
4. 行情标准化字段：`trade_status`、`prev_close`、`change_pct`、`data_version`（库内或视图层）

### 禁止

- 用当前约三千七百只名单回填 2024/2025 每日池  
- 用当日最新 A 评级名单代替历史池  
- 用指数历史成分过滤（本项目明确不要）

---

## 3. 停牌

| 规则（Plan） | 现状 |
| --- | --- |
| 价按昨收延续、涨跌 0%、量额 0% | 未实现合成层 |
| 不触发假突破/放量 | 未实现 |
| 成交日无真实量则顺延并记原因 | `walk_symbol` 对 volume≤0 拒单/等待，**无**显式停牌填充标记 |
| 区分真实行情 vs 填充 | 无 `trade_status` |

`suspend_calendar.csv` 无可用历史 → Phase 1 可先实现「无量日」行为与标记；完整交易所停牌表标为数据债。

---

## 4. ETF

| 项 | 现状 | 缺口 |
| --- | --- | --- |
| 行情 | 1592 RAW | 退市 ETF 未系统进库 |
| T+1 | 项目口径已统一 | 文案须标明「研究口径≠真实制度」 |
| 池 | 无 `build_etf_universe(trade_date)` | 必须用**当日** amount，禁止今日排名倒推 |
| 策略 | V1.4 实质 3 只；factory ETF sample 很浅 | 独立榜与 DSL 评估未验收 |
| 分类/规模/折溢价 | 基本无 | 有则用，无则 BLOCKED 该字段相关策略 |

---

## 5. 成交价与复权

| 用途 | 正确来源 |
| --- | --- |
| 成交 | `daily_bars_raw`，`price_basis=RAW` |
| 指标 | 可用 adj_factor 辅助研究序列，**不得**写入 fill |
| QFQ 直接当 fill | 禁止；门禁应保持 D 级/阻断 |

---

## 6. `data_coverage_report` 应输出的字段

Phase 1 实现时至少包含：

- 股票总数 / 分年覆盖  
- ETF 总数与每只起止日  
- ST 历史是否完整（当前：**否**）  
- 退市证券是否纳入及数量  
- 缺失类型计数  
- 数据版本 / ingest 时间  
- 正式状态：`ALLOWED` | `BLOCKED_ST_HISTORY` | `BLOCKED_DATA` | …

证券级缺失只阻断依赖该数据的实验，不阻塞整个实验室进程。

---

## 7. 与 V2.0 ALLOWED 的关系

磁盘上 `results/v2/data_quality.json` 曾出现 `formal_status=ALLOWED`，依据是 V2.0 豁免（当前名 ST、无停牌表等）。

在 V2.1 规则下，**在取得可信 ST 历史日数据之前，严格股票工厂应视为 `BLOCKED_ST_HISTORY`**。  
探索性回测可以继续跑。按 RESEARCH_MODE，上榜依据是五年全样本指标而非样本外门槛；**无可信 ST 历史时，严格全市场股票研究仍应阻断或降级标注**，不得假装已按日排除 ST。

---

## 8. Phase 1 开工前检查清单

- [ ] 选定 ST 历史真源（若无 → 正式阻断文案与测试固定）  
- [ ] 实现并测试 `is_stock_eligible(symbol, trade_date)`  
- [ ] 实现 `build_stock_universe` / `build_etf_universe` 最小版  
- [ ] 停牌/无量日标记与假信号防护测试  
- [ ] 覆盖报告落盘  
- [ ] 确认不修改 `results/v14` 与旧 DYN 实验  
- [ ] 回归：`test_factory_data`、`test_v14_engine`、`test_research_api` 等  

完成本节与审计文档验收后，才进入 Phase 1 编码。
