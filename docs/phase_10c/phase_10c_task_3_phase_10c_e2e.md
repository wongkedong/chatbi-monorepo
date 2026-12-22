# Phase 10C - Task 3：Phase 10C 全栈黑盒 E2E 验收与历史回归

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行全栈 E2E 验收与历史回归并输出报告。

---

## 1. 开发目标
通过全栈黑盒 E2E 测试验证 `recall_trace` 召回字段与确定性理由透传、噪声过滤记录以及全链路零“字段池”术语，同时确保 Phase 10A、Phase 10B 与前序核心功能零退化。

## 2. 具体开发内容
1. **编写全栈黑盒验收测试（`tests/e2e/test_phase10c_e2e.py`，针对 `http://localhost:8080`）**：
   - **场景 1（召回白盒与理由完整性）**：发起泛化主题问句（如“查一下存续产品的风险情况”），断言 SSE `result` 与审计日志中均包含完整 `recall_trace`，其中 `field_groups` 命中风险分组、`business_rules` 命中存续产品规则、每条 `fields` 均含非空 `source_channel` 与可读中文 `reason`，且 `filtered_noise.count >= 0` 结构合法。
   - **场景 2（全链路零“字段池”术语校验）**：收集本次完整 SSE 流（全部 `stage`、`result`、`summary` 事件）与 `CaliberCard` 文本，断言不包含“字段池”“公共池”字样。
   - **场景 3（安全与架构隔离复核）**：复核 `cokeai` 零数据库/零 Redis 直连，前端构建产物静态加载正常。
2. **更新根目录 `README.md`**：补充 Phase 10C 召回白盒理由、问数输出精简收纳与内置「建模指南」特性说明，并附 `docs/DATA_ASSET_MODELING_GUIDE.md` 文档索引。

## 3. 验收标准（DoD）
全栈 `docker compose up --build -d` 健康启动后，运行：
`pytest tests/e2e/test_phase10c_e2e.py tests/e2e/test_phase10b_e2e.py tests/e2e/test_phase10a_e2e.py -v`
**100% 通过，零 Failure**。