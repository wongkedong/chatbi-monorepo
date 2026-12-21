# Phase 2B - Task 6：可观测性（Prometheus）、零代码 MySQL 接入包与全栈 E2E 验收

> **前置依赖**：Task 5 已验收通过。本轮**只执行 Task 6**，完成后运行全量 E2E 验收并输出报告。

## 1. 开发目标

接入 Prometheus 全链路监控指标，在不改一行代码的前提下通过外部配置 API 动态挂接 MySQL 信用风险库与脱敏/部门 RLS 策略，完成 Phase 2B 全栈 12 项黑盒验收。

## 2. 具体开发内容

1. **Prometheus 监控接入**：

   * `cokecatalog` 与 `cokeai` 暴露 `/metrics`，含自定义业务指标 `chatbi_query_total{status, dialect, cache_hit}`、`chatbi_llm_latency_seconds`、`chatbi_sql_exec_seconds`。

   * 编写 `infra/prometheus/prometheus.yml`（采集目标配置为 `cokecatalog:8000` 与 `cokeai:8001`），并在 `docker-compose.yml` 挂载 `prometheus` 容器（端口 `9090`）。

2. **编写零代码跨库配置包（`configs/datasource_mysql_risk_bundle.json`）**：

   * 注册 `ds_mysql_risk`（MySQL 只读）、`rls_dept`（按 `dept_code` 隔离）、业务域 `dom_credit_risk`、2 个 MySQL 数据对象、含 `PHONE`/`ID_CARD`/`NAME` 脱敏规则（`unmask_roles=["ADMIN", "COMPLIANCE_OFFICER"]`）的字段池、映射、关联边与 Few-Shot。

3. **全栈黑盒验收测试（`tests/e2e/test_phase2b_e2e.py`，针对 `http://localhost:8080`）**：

   * **场景 1～2**：无 Token 返回 401；`mgr_a` 写元数据返回 403；`admin` 登录成功。

   * **场景 3～5**：连续 4 轮多轮追问条件零丢失 → `rollback/2` 分叉追问 → `reset` 开启新查询。

   * **场景 6**：`/rerun-dsl` 微调条件后，下一轮自然语言追问正确继承。

   * **场景 7**：Redis 热点缓存命中（`cache_hit == True`）且跨用户不串缓存。

   * **场景 8（零代码挂接 MySQL 风险专题）**：通过网关 API 灌入 `datasource_mysql_risk_bundle.json`，连通性测试通过，**不重启容器**立即问“查信用风险敞口前3的发行人名称、外部评级、联系人手机号和信用敞口” → 验证 `sqlglot` 转译 MySQL 执行成功。

   * **场景 9**：跨 PG 与 MySQL 联合提问被精准拦截。

   * **场景 10**：`mgr_a`（`DEPT_CREDIT`）与 `mgr_b`（`DEPT_MARKET`）查 MySQL 发行人严格按部门 RLS 隔离。

   * **场景 11（脱敏前置）**：`mgr_a` 查手机号与身份证号，断言表格已脱敏且 **NLG 解读中绝无明文**；`compliance_01` 返回明文。

   * **场景 12**：验证 `/metrics` 含 `chatbi_*` 指标；复核 `cokeai` 容器无法解析或连接 `postgres`、`mysql-risk`、`redis`。

4. **更新 `README.md`**：补充 SSO 演示账号表、OIDC 切换指南、多数据源配置说明与 Prometheus 访问方式。

## 3. 验收标准（DoD）

全栈 `docker compose up --build -d` 全部容器进入 `healthy` 状态后，运行 `pytest tests/e2e/test_phase2b_e2e.py -v`，12 项用例 **100% 通过，零 Failure**。