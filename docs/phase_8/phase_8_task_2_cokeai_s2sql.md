# Phase 8 - Task 2：`cokeai` 两轮解析、S2SQL 生成、`OnePassSC` 自洽投票与规则修正链

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokeai` 中落地 SuperSonic 风格的两轮解析、紧凑 Schema 文本构造、`OnePassSC` 并发自洽投票（默认 3 路 + 温度 `0→0.5` 失败重试）与 `sqlglot` 确定性规则修正链，严格保持 `cokeai` 零数据库/零 Redis 直连。

## 2. 具体开发内容
1. **模型与配置扩展（`ChatbiPlatform/cokeai/app/models/dsl.py`）**：
   - 解析入参新增 `engine_mode`（`DSL | S2SQL`）、`sc_votes`（默认 `1`，路由或请求可设为 `3`）；出参新增 `parsed_s2sql`、`corrected_s2sql`、`sc_consensus_score`、`rule_corrections: List[str]`。
2. **紧凑 Schema 文本与 Few-Shot 抽样器（`app/services/s2sql_prompt_builder.py`）**：
   - 将混合 RAG + 拓扑补全 + 值锚定产出的语义字段组装为 SuperSonic 风格紧凑 Schema 文本：
     - `Metrics=[<pool_id NAME '持仓份额' ALIAS '份额' AGG 'SUM' COMMENT '...'>]`
     - `Dimensions=[<pool_id NAME '产品类型' DICT 'dict_prod_type'>]`
     - `Values=[<pool_trade_side='BUY'>]`、`CurrentDate=[...]`。
   - **高相似样例锁定**：抽样多路 Few-Shot 时，凡语义相似度 `> 0.989` 的历史样例强制锁定在每一路 Prompt 中，其余样例随机组合以增加多路多样性。
3. **两轮解析与 `OnePassSC` 投票器（`app/services/s2sql_parser.py`）**：
   - **第一轮（规则快速收敛）**：复用 Phase 7B 的字典精确匹配与主数据值锚定，按 `STRICT → MODERATE → LOOSE` 收集高置信度语义候选，跳过 SQL 生成。
   - **第二轮（LLM 生成 + `OnePassSC` 并发投票）**：
     - 并发发起 `sc_votes`（默认 3）路推理，输出面向单逻辑宽表视角的扁平 S2SQL（不写物理表名、不写 `JOIN`、不写 RLS）。
     - 将每路 S2SQL 用 `sqlglot` AST 规范化（统一关键字大小写、列序与空白）后投票选出共识最高的一条，计算 `sc_consensus_score = max_votes / total_votes`。
     - 若单路解析语法失败且当前 `temperature == 0`，自动将温度调至 `0.5` 重试一次。
     - **Mock 模式完备仿真**：无 GPU 环境下准确仿真多路投票（含故意注入 1 路漂移被 2 路共识纠正的单测钩子）及 `HAVING`/`CASE WHEN` 复杂 S2SQL 输出。
4. **确定性规则修正链（`app/services/rule_corrector.py`）**：
   - 基于 `sqlglot` 串联 4 个无 LLM 成本的确定性修正器（同时为 `S2SQL` 与 `DSL` 提供修正能力）：
     1. `SchemaCorrector`：将字段中文名/别名统一归一为标准 `pool_id`。
     2. `AggCorrector`：存在 `GROUP BY` 但度量指标漏写聚合函数时，自动按元数据默认聚合规则补齐（如 `SUM(...)`）。
     3. `TimeCorrector`：校验并补全日期比较操作符规范。
     4. `GrammarCorrector`：剔除非法 Markdown 代码块包裹与多余分号，拦截非 `SELECT` 语句。
5. **集成至 `llm_service.py`**：
   - 按 `engine_mode` 分发 `DSL` 或 `S2SQL` 策略；当 `engine_mode == 'DSL'` 且 `sc_votes > 1` 时，同样支持多路 DSL 规范化共识投票（支撑 AB 对照组 A2）。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokeai/tests/test_phase8_s2sql_parser.py` 100% 通过：
1. 3 路 `OnePassSC` 投票在 1 路出错、2 路一致时精准选出共识 S2SQL 并返回 `sc_consensus_score == 0.67`（约 2/3）。
2. `RuleCorrector` 自动将漏写 `SUM` 的指标补全为默认聚合，并将别名归一为标准 `pool_id`；非 `SELECT` 语句（如 `DROP`/`DELETE`）直接被拦截。
3. 确认 `cokeai` 依然零数据库/零 Redis 直连。