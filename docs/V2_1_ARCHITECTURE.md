# V2.1 架构与逐文件升级映射

审计日期：2026-11-09。配合 `docs/V2_1_AUDIT.md`。  
研究模式以 `docs/V2_1_RESEARCH_MODE.md` 为准（五年全历史、全信号、独立 10 万；**无**训练/验证/测试切分）。本阶段文档映射优先；编码按 Phase 顺序。

---

## 1. 目标闭环（后台）

```text
DSL 生成 → 合法性/去重 → 入队
    → 五年区间全信号扫描
    → 多实例独立 10 万成交（复用 walk_symbol 填价/费用；默认允许重叠）
    → 全样本指标 + 多目标榜（非样本外门槛）
    → 进化（血缘）→ 知识卡片 → 下一轮
```

页面只读结果；不自动下单；不碰 8765/5173/8790。

---

## 2. 推荐模块边界

| 层 | 职责 | 落点 |
| --- | --- | --- |
| 资格 | `is_stock_eligible(symbol, trade_date)` | **新建** `lab/eligibility.py`（或扩展 `factory_universe.py`） |
| 历史池 | `build_stock_universe` / `build_etf_universe` | **新建** `lab/universe_pit.py` |
| 行情标准化 | RAW 成交价 vs 复权研究价、停牌标记 | 扩展 `market_store.py` + 只读视图，不换库 |
| DSL | 完整 JSON、hash、冗余检测 | 扩展 `factory_dsl.py`，勿另起引擎 |
| 成交 | 独立 10 万 T+1；默认多实例重叠 | 复用 `walk_symbol` 填价；新建多实例包装（勿第三套价格口径） |
| 搜索 | 五年全信号；Quick/Standard/Deep；暂停续跑 | 扩展 `factory_run.py` + `factory_store.py` |
| 评估 | 全样本多指标；可选 DSR/PBO 诊断附注 | 重写 `factory_stats.py` 主路径；`overfitting.py` 仅附注 |
| 进化 | Top-K、差异度、Elite | 扩展 `factory_dsl` 变异 + lineage 表 |
| 知识 | 卡片、失败经验、检索 | 扩展 `factory_store` + 小模块 `factory_knowledge.py` |
| CLI | `strategy-lab factory …` 对齐 Plan 子命令 | `lab/cli.py` |
| 页面 | 最小增量 | `research_page.html` + `app.py` 只加只读 API |

---

## 3. 逐文件映射

### 3.1 必须复用（默认只读或薄封装）

| 文件 | 作用 | V2.1 动作 |
| --- | --- | --- |
| `lab/optimizer_lite.py` | `walk_symbol`、`summarize`、费用入口 | **禁止改成交价口径**；单持仓逻辑外另包多实例；`summarize` 扩展合计净利润等 |
| `trading_rules_provider.py` | 佣金/印花税/涨跌停/整手 | 检查过户费是否缺失；缺则显式假设并记入 ASSUMPTIONS |
| `lab/features.py` | 指标 | 新原子从这里取数，禁止用未来数据 |
| `lab/v14_engine.py` | `_mask`、catalog、library | 复用 `_mask`/原子；新榜不套旧「样本外合格」；不得为抬胜率过滤亏损已平仓 |
| `execution_loop.py` | 组合账户 | 不扩展为工厂主路径 |
| `lab/daily_universe.py` | 33 只评级池 | 保留页面「每日选股」；**不是**全市场 PIT 池 |
| `lab/market_store.py` | RAW 缓存 | 增量字段/标记；禁止 `sync_market` 清库 |
| `lab/factory_fill.py` | 上市退市/行业/分红 | 继续真源拉取；过滤 BJ |
| `lab/factory_data.py` | 覆盖门禁 | Phase 1 按 V2.1 重写 ST 规则（取消「当前名 ST 豁免」） |
| `lab/factory_store.py` | sqlite | 追加表/字段，不覆盖旧 experiment 行语义 |
| `lab/factory_run.py` | 批跑 | 接资格函数、门禁、档位；job_id 区分 v2.1 |
| `lab/factory_dsl.py` | 生成/变异 | 扩展完整 DSL 与冲突检测 |
| `lab/factory_stats.py` | 旧 2024/2025/2026 切分 | **改为**五年全样本指标；切分函数仅兼容读旧实验 |
| `lab/walk_forward.py` | 切窗 | 不作为主验收；可选诊断 |
| `lab/overfitting.py` | PBO | 可选诊断附注，不上「合格门槛」 |
| `lab/cli.py` | CLI | 增加 coverage/universe/search profile |
| `backend/api/app.py` | API | 只读：job 状态、知识、ETF 榜 |
| `backend/api/research_page.html` | UI | Phase 9 最小块 |

### 3.2 明确不要当 ST 真源

| 文件 | 原因 |
| --- | --- |
| `utils/fetch_st_history.py` | 仅当前 ST；文档已写无时间线；**禁止**回填整段历史 |
| `stock_zh_a_st_em` 类接口 | 当前截面 |
| 用今日名称含 ST 涂抹全部历史 | 违反 V2.1 |

### 3.3 建议新建（最小集合）

| 文件 | Phase | 内容 |
| --- | --- | --- |
| `lab/eligibility.py` | 1 | `is_stock_eligible` / ETF 资格 |
| `lab/universe_pit.py` | 1 | 按日股票池/ETF 池快照 |
| `lab/halt_fill.py` | 1 | 停牌合成与标记（若不宜塞进 market_store） |
| `lab/factory_knowledge.py` | 7 | 卡片生成与检索 |
| `lab/factory_search_profiles.py` | 4/8 | Quick/Standard/Deep 配置 |
| `tests/test_eligibility.py` 等 | 各阶段 | 先测后码 |

### 3.4 结果目录约定

| 路径 | 规则 |
| --- | --- |
| `results/v14/**` | 冻结只读 |
| `results/v13_lite/**`、`DYN_*` | 冻结只读 |
| `results/v2/**` | V2 探索批次；V2.1 可用新 job_id / `schema_version`，追加不覆盖 |
| `data/raw_store.sqlite` | 只追加行情；禁止 unlink |

---

## 4. 策略标识

沿用并扩展：

- `strategy_hash`：canonical DSL + 资产类型 + 执行口径（capital=100000, t+1）
- `strategy_id`：如 `F` + hash 前缀；ETF 独立前缀或 `strategy_type=etf`
- `generation` / `parent_strategy_ids` / `mutation_operations` / `random_seed` / `created_at`
- 相同 hash **不**重复入队

旧 V1.4 的 `V*` / Lite `L*` / 组合 DYN **不**自动升级为 V2.1 合格 ID。

---

## 5. 实验状态（页面与库）

新研究模式建议：

`排队中` | `运行中` | `已完成` | `失败` | `数据不足` | `已暂停` | `旧口径只读`

不再使用「严格样本外合格」决定是否上榜。排行榜均为**五年历史全样本搜索结果**，页面固定过拟合风险提示。

---

## 6. 分阶段实施顺序（再次锁定）

0 审计 + 研究模式修订 → 1 数据/资格/PIT 池 → 2 DSL → 3 多实例独立成交与逐笔报告 → 4 五年全信号搜索与多目标榜 → 5 （原严格 OOS：**取消主交付**；改为全样本诊断指标）→ 6 进化 → 7 知识库 → 8 CLI/调度 → 9 页面最小改造。

每阶段：测试 → 实现 → 回归旧实验未改 → 更新文档 → 列出文件与阻塞。

---

## 7. 与正在运行任务的关系

- 股票缓存 `cache-stocks`、V2 `factory run` 可继续作为 **探索算力**，但结果默认 `探索中`。
- 不要杀生产端口；不要为审计重跑 `sync_market` / `factory-fill`（除非 Phase 1 明确需要并避开写冲突）。
- Phase 1 开工时：新资格函数与 ST 阻断优先；旧 job 不删，标记数据质量等级即可。
