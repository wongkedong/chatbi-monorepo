# Phase 4 - Task 3：万级测试集零代码元数据配置包与治理巡检验证

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行配置导入与巡检测试并停止等待确认。

---

## 1. 开发目标
在不修改核心引擎代码的前提下，通过外部 API 配置包将 PG 与 ClickHouse 的 60+ 扩展业务字段、8+ 衍生公式、3 个高基数 ES 实体索引及多级 RLS/脱敏规则完整挂载到平台，并跑通全链路血缘与巡检验证。

## 2. 具体开发内容
1. **编写全量元数据配置包（`configs/phase4/phase4_full_meta_bundle.json`）**：
   - **4 个业务域**：`dom_product`（资管产品与业绩）、`dom_limit`（合规限额监控）、`dom_trade_flow`（ClickHouse 高频交易与资金流）、`dom_org_security`（证券标的与交易员维度）。
   - **10+ 个数据对象**：完整覆盖 PG 6 表与 CK 4 表，配置好粒度、时间轴、分区键、所属数据源（`ds_default_pg` / `ds_ck_trade`）与绑定 RLS 策略（`rls_manager`、`rls_desk`、`rls_dept`）。
   - **60+ 个基础字段池**：覆盖净值、累计净值、持仓份额（`SEMI_ADDITIVE_LAST`）、AUM（`SEMI_ADDITIVE_LAST`）、杠杆率、超额收益、最大回撤、夏普比率、申赎渠道/金额、限额上限/敞口、成交金额、滑点 bps、佣金、净流入、行业/评级等，并配置丰富业务同义词。
   - **8+ 个衍生公式池（`FORMULA`）**：如限额使用率、平均超额收益、净流入占比、单位成交平均滑点、手续费率(bps)、现金占比、权益仓位加权均值、申赎净额（全带 `NULLIF` 防除零）。
   - **3 个高基数 ES 实体索引**：`idx_product`（120 产品）、`idx_security`（200 标的）、`idx_limit_rule`（80 限额）。
   - **6+ 处 PII 脱敏列**：`contact_name`/`contact_phone`/`owner_name`/`owner_phone`/`trader_name`/`trader_phone`/`trader_email`（`unmask_roles=["ADMIN", "COMPLIANCE_OFFICER"]`）。
   - **多域 Few-Shot 样例**：每个业务域至少 3 条代表性问句与标准 DSL。
2. **编写配置导入脚本（`scripts/phase4_datagen/apply_meta_bundle.py`）**：
   - 以 `admin` JWT 登录网关 `http://localhost:8080`，幂等顺序调用 `/api/v1/meta/*` 导入数据源、RLS、业务域、对象、字段池、映射、关联边、实体配置与 Few-Shot。
   - 导入完成后自动调用 `/api/v1/governance/lineage/rebuild` 重建血缘、调用 `/api/v1/governance/inspection/run` 触发三方言全量巡检，并触发 `cokeai` 全量索引同步。

## 3. 验收标准（DoD）
1. 运行 `python scripts/phase4_datagen/apply_meta_bundle.py`，零报错完成 60+ 字段池与 8+ 公式导入。
2. 编写并运行 `pytest tests/phase4/test_phase4_meta_gov.py -v` 通过：
   - 全量巡检报告中 PG 与 CK 全部对象均为 `HEALTHY`（0 `BROKEN`）。
   - 血缘图谱包含全部 10+ 物理表与公式节点。
   - 调用 ES 实体对齐接口搜“稳健”返回多候选 `AMBIGUOUS`；搜具体标的简称返回 `EXACT_MATCH`。