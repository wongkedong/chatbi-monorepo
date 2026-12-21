# Phase 4 万级离线数据集全链路测试与基线验收报告

> 自动生成时间：2026-12-20T05:55:58+00:00 ｜ 固定随机种子：`20261220` ｜ 数据集版本：`1.0.0`

## 1. 数据集规模与 6 类埋点汇总

- 离线数据集：`datasets/phase4_offline/`，共 **12 张表 / 112,276 行**（不含交易日历业务表 111,180 行），固定种子 `20261220` 可 100% 复现。

| 引擎 | 表名 | 行数 |
|---|---|---:|
| postgres | `dim_trade_calendar` | 1,096 |
| postgres | `dwd_org_hierarchy` | 60 |
| postgres | `dwd_prod_info` | 120 |
| postgres | `dws_prod_val_daily` | 14,400 |
| postgres | `dws_prod_perf_daily` | 14,280 |
| postgres | `dwd_prod_flow_detail` | 18,000 |
| postgres | `dwd_limit_rule` | 80 |
| postgres | `dws_limit_usage_daily` | 12,000 |
| clickhouse | `dim_security_info` | 200 |
| clickhouse | `dim_trader_broker` | 40 |
| clickhouse | `dwd_trade_execution` | 40,000 |
| clickhouse | `dws_trade_flow_daily` | 12,000 |

| # | 刻意埋点 | 命中摘要 |
|---|---|---|
| 1 | 相似名称实体消歧 | 产品相似名称 3 组（稳健系列:3只 / 蓝筹系列:3只 / 价值系列:3只）；证券相似简称簇 8 组 |
| 2 | 估值/业绩 1 日水位错位 | 估值最新 2026-12-18（120 个交易日），业绩最新 2026-12-17（119 个交易日） |
| 3 | 估值/流水 N:M 多对多 | 估值产品日组合 14,400，流水 18,000 行；多流水组合 3,000（3 笔 600 / 2 笔 2400） |
| 4 | limit_cap=0 除零边界 | 2 条规则：LIM003(Y003, cap=0.0, 占用=6546771.31)、LIM006(Y006, cap=0.0, 占用=1442292.57) |
| 5 | CK 上月基期空成交 | 2026-11-18 无成交/无汇总产品 10 只（Y111, Y112, Y113, Y114, Y115, Y116, Y117, Y118, Y119, Y120）；当日成交 2,910 笔 |
| 6 | PII 与多级 RLS | PII 列 9 处（contact/owner/trader 姓名/手机号/邮箱）；权限源 3 部门 / 6 交易台 / 60 经理 |

## 2. 80 题黄金题库分维度真值对账（Layer 1 确定性引擎）

- 黄金题库：`tests/phase4/golden_questions_80.json`（80 题，9 大能力维度）；绝对真值：`tests/phase4/ground_truth_80.json`（直连底库参考 SQL 计算）。
- Layer 1 数值对账：**80/80 = 100.0%** 通过；数值容差 `abs(a - b) <= 1e-4`；RLS 越权数 **0**；PII/NLG 明文泄露数 **0**。

| 能力维度（category） | 题数 | 真值行数 | Layer1 通过 | 通过率 |
|---|---:|---:|---:|---:|
| `single_table_zero_join` | 10 | 140 | 10 | 100.0% |
| `multi_table_steiner_watermark` | 10 | 231 | 10 | 100.0% |
| `nm_preaggregation` | 10 | 711 | 10 | 100.0% |
| `formula_and_zero_division` | 10 | 171 | 10 | 100.0% |
| `advanced_analytics` | 12 | 45 | 12 | 100.0% |
| `multi_turn_context` | 8 | 568 | 8 | 100.0% |
| `entity_disambiguation_and_zero_diag` | 8 | 0 | 8 | 100.0% |
| `rls_and_pii_masking` | 6 | 66 | 6 | 100.0% |
| `ck_high_freq_and_cross_ds_block` | 6 | 124 | 6 | 100.0% |

| 预期行为 | 题数 | Layer1 通过 | 通过率 |
|---|---:|---:|---:|
| `DATA_MATCH` | 67 | 67 | 100.0% |
| `DISAMBIGUATE` | 4 | 4 | 100.0% |
| `ZERO_RESULT_DIAG` | 4 | 4 | 100.0% |
| `MASKED_CHECK` | 3 | 3 | 100.0% |
| `CROSS_DS_BLOCKED` | 2 | 2 | 100.0% |

## 3. ModelOps 双版本离线回归对比（Phase 4 80 题黄金集）

- 黄金集导入：`POST /api/v1/modelops/golden` 批量导入 **80 条**用例（`split=EVAL`、`tags=['phase4_110k']`、`status=VERIFIED`）。
- 双版本评测：`POST /api/v1/modelops/eval/run` 分别执行 `base-27b`（`FULL`）与 `lora-finance-v1`（`COMPACT_LORA`），结果已落库 `ai_eval_run / ai_eval_item`。

| 模型版本 | Prompt 模式 | Phase4 题数 | 语义等价率 | SQL 编译通过率 | 平均延迟(ms) | 平均 Prompt Tokens | Prompt Token 节省率 |
|---|---|---:|---:|---:|---:|---:|---:|
| 基座 27B (`base-27b`) | `FULL` | 80 | 3.8% | 93.8% | 13.49 | 3690.10 | 基线 |
| 金融 LoRA v1 (`lora-finance-v1`) | `COMPACT_LORA` | 80 | 3.8% | 93.8% | 12.64 | 754.29 | 79.6% |

- 结论：LoRA 紧凑 Prompt 在 80 题 Phase4 黄金集上平均 Prompt Token 节省 **79.6%**，SQL 编译通过率 `93.8%`（与基座一致），语义等价率受 Mock 规则解析器边界影响，作为基线留档。

## 4. 万级数据单并发基线（冷查询 / 热缓存查询）

- 测量口径：经网关 `POST /api/v1/query/rerun-dsl` 执行；端到端延迟为 HTTP 全链路墙钟耗时；底库执行耗时取 Prometheus 指标 `chatbi_sql_exec_seconds_sum/count` 单次增量（热查询命中 Redis 结果缓存不触达底库）。
- 验收阈值：冷查询底库执行 P95 < **500ms**；热查询 `cache_hit == True` 且端到端 P95 < **50ms**。

| 重查询场景 | 结果行数 | 冷查询端到端(ms) | 冷查询底库耗时(ms) | 热查询端到端(ms) | 热查询底库耗时(ms) | 缓存命中 |
|---|---:|---:|---:|---:|---:|---|
| PG N:M 防膨胀（1.4 万估值 × 1.8 万流水） (`pg_nm_fanout`) | 120 | 30.95 | 10.38 | 16.92 | 0.00 | 是 |
| PG 衍生公式聚合（限额使用率 1.2 万占用） (`pg_formula_agg`) | 80 | 23.09 | 4.20 | 16.41 | 0.00 | 是 |
| PG 分组 TopN（14,400 估值分组排名） (`pg_group_topn`) | 15 | 22.05 | 3.45 | 14.79 | 0.00 | 是 |
| CK 4 万行按行业/交易台聚合 (`ck_industry_desk`) | 84 | 31.00 | 10.23 | 15.95 | 0.00 | 是 |
| CK 1.2 万行环比 + 滚动均值（环比） (`ck_mom_flow`) | 120 | 27.16 | 9.91 | 10.86 | 0.00 | 是 |
| CK 1.2 万行环比 + 滚动均值（近 5 日滚动均值） (`ck_rolling_flow`) | 200 | 23.56 | 7.77 | 12.88 | 0.00 | 是 |

| 统计口径 | P50 | P95 | P99 |
|---|---:|---:|---:|
| 冷查询端到端(ms) | 25.36 | 30.99 | 31.00 |
| 冷查询底库耗时(ms) | 8.84 | 10.35 | 10.38 |
| 热查询端到端(ms) | 15.51 | 17.16 | 17.72 |

- 结论：冷查询底库执行 P95 = **10.35ms**（< 500ms）；热查询端到端 P95 = **17.16ms**（< 50ms），全部 `cache_hit=True`，热查询底库执行次数增量为 0。

## 5. 20 并发压力测试（100 次混合请求）

- 负载：20 个并发用户 × 5 次请求 = **100 次**，混合 `admin / mgr_a / mgr_b` 身份并发访问 PG 重查询、CK 重查询与 ES 实体消歧链路；成功率 **100.0%**，缓存串台/RLS 越权 **0** 次。

| 请求类型 | 请求数 | 成功数 | P50(ms) | P95(ms) | P99(ms) |
|---|---:|---:|---:|---:|---:|
| PG 重查询（N:M 防膨胀） | 40 | 40 | 170.41 | 256.59 | 274.56 |
| CK 重查询（4 万行成交聚合） | 40 | 40 | 189.64 | 276.47 | 279.54 |
| ES 实体消歧（ask/stream） | 20 | 20 | 364.64 | 405.64 | 414.31 |
| **全部混合请求** | 100 | 100 | 198.37 | 385.40 | 405.18 |

| 汇总指标 | P50(ms) | P95(ms) | P99(ms) | 最大值(ms) |
|---|---:|---:|---:|---:|
| 20 并发端到端 | 198.37 | 385.40 | 405.18 | 416.48 |

- 容器稳定性：检查 `cokecatalog, cokeai, chatbi-postgres, chatbi-clickhouse-trade, chatbi-redis, chatbi-elasticsearch`，重启列表 `[]`，OOM 列表 `[]`。

## 6. 安全与隔离复核结论

| 核查项 | 结果 |
|---|---|
| `wh_readonly` / `ck_ro` 只读权限隔离 | 通过（Task 2 验收：SELECT 正常，INSERT/DELETE/DROP/DDL 全部被拒绝） |
| 多级 RLS（rls_manager / rls_desk / rls_dept） | 越权数为 **0**（Layer 1 与 20 并发回归均为 0；`mgr_a`/`mgr_b` 行集严格隔离） |
| 6+ 处 PII 脱敏前置与 NLG 防泄密 | 明文泄露数为 **0**（脱敏列遮蔽、结果与流式 NLG 均无明文手机号/姓名/邮箱；`compliance_01` 按角色明文放行） |
| 结果缓存多用户隔离 | 20 并发 100 次混合请求 **0 缓存串台**，缓存键包含 `user_id + role_scope + DSL` |
| 跨物理数据源 JOIN 守卫 | `CROSS_DS_BLOCKED` 2/2 拦截成功，返回明确跨库错误 |
| 容器稳定性 | 压测前后关键容器无重启、无 OOM，健康运行 |

## 7. 复跑指引

```bash
python scripts/phase4_datagen/load_pg_ck.py --reset
python scripts/phase4_datagen/apply_meta_bundle.py
python tests/phase4/build_ground_truth.py
pytest tests/phase4/test_phase4_accuracy.py -v
pytest tests/phase4/test_phase4_perf.py -v
python scripts/phase4_datagen/load_pg_ck.py --restore-lite   # 一键还原轻量种子
```
