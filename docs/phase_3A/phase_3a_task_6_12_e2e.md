# Phase 3A - Task 6：全栈 Docker 沙箱安全编排与 Phase 3A 12 项黑盒 E2E 验收

> **前置依赖**：Task 5 已验收通过。本轮**只执行 Task 6**，完成后运行全量 E2E 验收并输出报告。

## 1. 开发目标

在 Docker Compose 中完成 `cokesandbox` 的物理断网与只读受限容器编排，通过统一网关 `http://localhost:8080` 跑通 Phase 3A 全部 12 项端到端黑盒验收场景（覆盖 PG / MySQL / ClickHouse 三方言及沙箱隔离）。

## 2. 具体开发内容

1. **更新 `docker-compose.yml` 与 `docker-compose.dev.yml`**：

   * 新增 `sandbox_net`（配置 `internal: true`，彻底断绝外网）。

   * 新增 `cokesandbox` 服务：仅挂 `sandbox_net`，配置 `read_only: true`、`tmpfs: [/tmp]`、`mem_limit: 256m`、`cpus: "0.5"`、`security_opt: ["no-new-privileges:true"]` 及健康检查。

   * `cokecatalog` 接入 `sandbox_net`，补充环境变量 `SANDBOX_URL=http://cokesandbox:8002`、`PUBLIC_WEB_URL=http://localhost:8080`、`IM_MOCK_ENABLED=true`、`IM_CALLBACK_SECRET=dev-im-secret`。

2. **编写全栈黑盒验收测试（`tests/e2e/test_phase3a_e2e.py`，针对 `http://localhost:8080`）**：

   * **场景 1（YoY/MoM 同比环比）**：问权益类产品持仓份额及环比、同比变化 → 断言返回上期值、变动额、增长率及对比基准日。

   * **场景 2（分组 TopN）**：问每个产品类型持仓份额前 2 名 → 断言每类最多 2 条且类内降序排名正确。

   * **场景 3（滚动 5 交易日均值）**：问 Y产品 近 5 交易日每日持仓及近 5 交易日均值 → 断言首日纳入历史扩展窗口。

   * **场景 4（MySQL 8.0 与 ClickHouse 24.8 跨方言窗口/环比）**：
     - 在 `ds_mysql_risk` 上问各部门信用敞口前 2 名及环比 → 断言转译执行成功。
     - 在 `ds_ck_trade` 上问各交易台净流入前 2 名的产品及环比变化 → 断言转译执行成功，且缺失上月数据的产品增长率安全返回 `null`（`join_use_nulls=1` 生效）。

   * **场景 5（智能图表推荐）**：验证趋势返回 `line`、环比返回 `combo`、占比返回 `pie`。

   * **场景 6（Python 沙箱归因 + 安全拒绝）**：问近 10 交易日净值波动率前 2 名 → 断言走 `PYTHON_SANDBOX` 正确算出标准差排名并附带 `sandbox_code`；同时验证沙箱拒绝恶意代码。

   * **场景 7（问数收藏闭环）**：收藏 → 列表命中 → 删除。

   * **场景 8（定时订阅加密与手动推数）**：`admin` 建订阅 → GET 掩码 Webhook → `run-now` → `/api/v1/im/mock-sink/messages` 收到含快照深链接卡片。

   * **场景 9（定时订阅 RLS 防提权）**：`mgr_a` 建订阅并 `run-now` → 断言推送数据与快照仅含 `MGR_A` 的 4 只产品，0 越权。

   * **场景 10（IM 签名回调问数）**：合法签名 `im_mgr_a` 回调返回脱敏卡片与快照链接；非法签名返回 `401`。

   * **场景 11（IM 快照深链接隔离）**：`mgr_a` 读自己快照 `200`；`mgr_b` 读该快照 `403`。

   * **场景 12（网络隔离复核）**：验证 `cokesandbox` 无法解析 `postgres`、`mysql-risk`、`clickhouse-trade`、`redis` 且无外网；`cokeai` 依然零数据库直连。

3. **更新 `README.md`**：补充 Phase 3A 三方言高阶算子示例、ECharts 交互、Python 沙箱安全边界与企业 IM 接入指南。

## 3. 验收标准（DoD）

执行 `docker compose up --build -d` 全部容器（含 `cokesandbox` 与 `clickhouse-trade`）进入 `healthy` 状态后，运行 `pytest tests/e2e/test_phase3a_e2e.py tests/e2e/test_phase2_5_ck_e2e.py tests/e2e/test_phase2b_e2e.py -v`，**100% 通过，零 Failure**。