# Phase 10B - Task 1：`cokeai` 干净四件套、字段分组召回与业务口径规则匹配

> **前置依赖**：请先阅读 `docs/phase_10B/phase10b_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokeai` 中落地噪声列过滤（彻底屏蔽 `ai_visible=False` / `is_join_only=True`）、字段分组（Aspect）主题召回、三类业务口径规则匹配器，并将 DSL 与 S2SQL 的 Prompt 同步升级为结构化的“干净四件套”。

## 2. 具体开发内容
1. **业务口径规则匹配器（`ChatbiPlatform/cokeai/app/services/rule_matcher.py`）**：
   - 基于快照内存中的 `business_rules`（仅匹配 `is_active == True`），实现三类规则的精准触发：
     1. **`NAMED_FILTER`（命名筛选）**：当用户问句命中 `trigger_keywords`（如“存续产品”“大额申购”）时触发，返回规则定义及结构化 `filter_expr_json` / `rule_prompt_text`。
     2. **`DEFAULT_SCOPE`（实体默认防坑）**：当召回结果命中对应 `entity_id`（且若规则约束“未指定日期”时，检测到问句无显式时间条件）时自动触发。
     3. **`TERM_CONVENTION`（术语与时间口径）**：命中触发词或所属业务域时注入口径说明（如 YTD 起算日）。
2. **召回升级（`ChatbiPlatform/cokeai/app/services/recall_service.py`）**：
   - **噪声硬过滤**：在 BM25 / 向量召回及候选组装阶段，严格过滤掉 `ai_visible == False` 或 `is_join_only == True` 的字段，记录 `filtered_noise_count` 供调试沙箱展示。
   - **字段分组（Aspect）主题召回**：扫描快照中的 `field_groups`，当用户问句命中某分组的 `group_name` 或 `trigger_keywords`（如“查一下产品的**风险情况**”命中 `grp_prod_risk`）时，自动将该分组下的核心 `ai_visible` 字段打包补入候选集，并记录 `matched_field_groups`。
   - **四件套收敛**：将 `实体 + 最小连通关系 + 去重后的分组语义字段 + 触发的业务规则` 组装为统一召回结果对象，并在 `/internal/v1/rag/debug-recall` 调试接口中完整透出。
3. **双引擎 Prompt 升级（`prompt_builder.py` & `s2sql_prompt_builder.py`）**：
   - 将语义字段按 **`实体 → 字段分组（如 基本信息 / 估值与持仓 / 风险指标）`** 分层缩进渲染，告别大平表。
   - 新增独立 `[Business Rules / 业务口径与规则]` 区块，明确指令模型优先遵守命中的命名筛选与默认口径规则；更新 Mock 模式仿真以支持泛化主题问句与命名规则问句。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokeai/tests/test_phase10b_quad_set_rag.py` 100% 通过：
1. 标记 `is_join_only = True` 的从表 `prod_code` 绝不出现在召回结果和 Prompt 中，模型只看到主表唯一的 `产品代码`。
2. 问句“看看稳健成长1号的风险情况”命中 `grp_prod_risk` 分组，自动拉起最大回撤、波动率等风控指标。
3. 问句“查一下存续产品的最新持仓”同时触发 `NAMED_FILTER`（存续产品）与 `DEFAULT_SCOPE`（最新交易日），并正确写入 DSL 与 S2SQL Prompt。
4. 确认 `cokeai` 依然零业务数据库/零 Redis 直连。