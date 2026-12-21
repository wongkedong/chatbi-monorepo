# Phase 2B - Task 1：基础设施扩展（Redis + MySQL 异构模拟库）与元数据迁移

> **前置依赖**：请先阅读 `docs/phase_2B/phase2b_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行测试并停止等待确认。

---

## 1. 开发目标
在现有容器底座上引入隔离的 Redis 与 MySQL 8.0 异构模拟库，建立数据源凭证 Fernet 加密能力，并完成 Phase 2B 元数据表的向后兼容迁移（**严禁预先写入 MySQL 风险域元数据，留待 Task 6 检验零代码接入**）。

## 2. 具体开发内容
1. **更新 `docker-compose.yml` 与 `docker-compose.dev.yml`**：
   - 新增 `redis`（`redis:7-alpine`，带 `redis-cli ping` 健康检查，**仅挂 `db_net`**）。
   - 新增 `mysql-risk`（`mysql:8.0`，挂载 `infra/mysql/init_risk.sql`，带 `mysqladmin ping` 健康检查，**仅挂 `db_net`**）。
   - 在 `docker-compose.dev.yml` 中暴露 `redis`（`6379`）与 `mysql-risk`（`3306`）供本地调试。
   - 为 `cokecatalog` 增加环境变量（同步更新 `.env.example`）：`REDIS_URL`、`MASTER_ENCRYPTION_KEY`、`JWT_SECRET_KEY`、`AUTH_MODE=mock_sso`。
2. **编写 MySQL 模拟信用风险库初始化脚本（`infra/mysql/init_risk.sql`）**：
   - 创建 `risk_db` 及严格只读账号 `risk_ro`（仅 `SELECT` 权限）。
   - 表 1 `dwd_issuer_info`：`issuer_id`, `issuer_name`, `ext_rating`, `dept_code` (`DEPT_CREDIT`/`DEPT_MARKET`), `contact_name`（姓名敏感列）, `contact_phone`（手机号敏感列）, `legal_id_card`（身份证敏感列），至少 6 条数据。
   - 表 2 `dws_credit_exposure_daily`：`issuer_id`, `trade_date`, `credit_exposure`, `var_95`, `dept_code`（覆盖 `2026-12-07` 至 `2026-12-18`）。
3. **凭证加解密工具（`ChatbiPlatform/cokecatalog/app/security/crypto.py`）**：
   - 基于 `cryptography.fernet.Fernet` 实现 `encrypt_secret` 与 `decrypt_secret`。
4. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase2b.sql`）**：
   - 创建 `meta_datasource` 并自动加密写入默认数据源 `ds_default_pg`（指向 `chatbi_warehouse`）。
   - 扩展 `meta_data_object`、`meta_field_pool`、`meta_rls_rule`、`query_audit_log`。
   - 集成至 `ChatbiPlatform/cokecatalog/app/db/init_seed.py` 与 `ChatbiPlatform/cokecatalog/docker-entrypoint.sh`，确保容器启动自动幂等迁移。

## 3. 验收标准（DoD）
1. `docker compose up -d postgres elasticsearch redis mysql-risk` 全部进入 `healthy` 状态。
2. 运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase2b_infra.py` 100% 通过：验证 `meta_datasource` 密文落库可解密、Redis 连通读写正常、MySQL `risk_ro` 可执行 `SELECT` 但执行 `DELETE` 抛出权限异常。