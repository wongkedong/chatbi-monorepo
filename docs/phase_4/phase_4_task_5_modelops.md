# Phase 4 - Task 5：ModelOps 双版本回归、并发性能压测与验收报告生成

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后输出完整性能与精度验收报告。

## 1. 开发目标

在 11.2 万行数据规模下，联动 Phase 3B-2 的 ModelOps 平台完成 80 题双版本离线回归评测，执行单并发与 20 并发性能压测，并自动汇总生成标准化的 Phase 4 验收报告。

## 2. 具体开发内容

1. **ModelOps 80 题双版本回归与性能压测套件（`tests/phase4/test_phase4_perf.py`）**：
   - **部分 A（ModelOps 离线回归）**：
     - 将 `golden_questions_80.json` 中数据类用例批量导入 `ai_golden_dataset`（标记 `split='EVAL'`, `tags=['phase4_110k']`）。
     - 分别针对 `base-27b`（`FULL`）与 `lora-finance-v1`（`COMPACT_LORA`）调用 `POST /api/v1/modelops/eval/run`，采集语义等价率、SQL 编译通过率、平均耗时与平均 Prompt Token 节省率。
   - **部分 B（万级数据单并发基线测试）**：
     - 覆盖 5 类典型重查询：PG `N:M` 防膨胀（1.4 万估值 × 1.8 万流水）、PG 衍生公式聚合、PG 分组 TopN、ClickHouse 4 万行按行业/交易台聚合、ClickHouse 1.2 万行环比 + 滚动均值。
     - 分别记录冷查询（首次）与热查询（Redis 缓存命中）的端到端延迟与底库执行耗时，断言**冷查询底库执行 P95 < 500ms**、热查询 `cache_hit == True` 且 P95 < 50ms。
   - **部分 C（20 并发压力测试）**：
     - 使用 `asyncio` + `httpx.AsyncClient` 模拟 20 个并发用户（混合 `admin`/`mgr_a`/`mgr_b` 身份）同时请求 PG、CK 重查询与 ES 实体消歧接口，持续 100 次请求。
     - 断言：成功率 **100%**（0 个 5xx 错误、0 连接池耗尽）、不同用户并发下 **0 缓存串台 / 0 RLS 越权**、全链路无容器 OOM 或重启。
2. **自动生成验收报告（`docs/phase_4/PHASE4_TEST_REPORT.md`）**：
   - 脚本运行完成后自动输出 Markdown 报告，包含：数据集规模与埋点汇总、80 题分维度真值对账表、ModelOps 双版本对比表、单/20 并发 P50/P95/P99 耗时表、安全与隔离复核结论。
3. **更新根目录 `README.md`**：补充 Phase 4 离线造数、高速灌库/一键还原（`--restore-lite`）及全量精度/性能压测运行指引。

## 3. 验收标准（DoD）

1. 在 11.2 万行数据就绪状态下运行 `pytest tests/phase4/test_phase4_perf.py -v`，**100% 通过，零 Failure**。
2. 成功产出 `docs/phase_4/PHASE4_TEST_REPORT.md`，所有核心指标达标（数值对账 100%、RLS/PII 漏洞 0、冷查询底库 P95 < 500ms、20 并发成功率 100%）。
3. 额外验证执行 `python scripts/phase4_datagen/load_pg_ck.py --restore-lite` 后，可无缝切回轻量种子数据。