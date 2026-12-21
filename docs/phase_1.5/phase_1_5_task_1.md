# Phase 1.5 - Task 1：Monorepo 骨架与 PostgreSQL (`pgvector`) 底座迁移

> **前置依赖**：请先阅读 `phase1_5_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行测试并停止等待确认。

---

## 1. 开发目标
搭建 Monorepo 目录骨架，将 MVP 阶段的 SQLite 迁移至容器化 PostgreSQL (`pgvector`)，并在数据库引擎层实现读写账号物理隔离。

## 2. 具体开发内容
1. **目录与配置**：创建 `phase1_5_00_SPEC_OVERVIEW.md` 定义的根目录结构与 `.env.example`。
2. **PostgreSQL 初始化脚本（`infra/postgres/init.sql`）**：
   - 基于官方 `pgvector/pgvector:pg16` 镜像，创建 `chatbi_meta`（启用 `CREATE EXTENSION IF NOT EXISTS vector;`）与 `chatbi_warehouse`。
   - 创建两套账号：`meta_app`（对 `chatbi_meta` 读写）与 **`wh_readonly`（对 `chatbi_warehouse` 仅授予 `CONNECT`、`USAGE` 和表级 `SELECT` 权限）**。
3. **基础编排（`docker-compose.yml`）**：先配置 `postgres` 服务及 `pg_isready` 健康检查。
4. **种子数据迁移（`services/core-service/app/db/init_seed.py`）**：
   - 将 MVP 的 6 张元数据表迁移至 `chatbi_meta`（使用原生 `JSONB`、`TEXT[]`、`BOOLEAN`、`VECTOR(1024)`）。
   - 将 MVP 的 4 张金融数仓表（6 只产品、10 天错位估值/业绩数据、全年交易日历）写入 `chatbi_warehouse`，并向 `wh_readonly` 授予 `SELECT` 权限。支持幂等重复执行。

## 3. 验收标准（DoD）
启动 `docker compose up -d postgres` 并运行 `init_seed.py`，执行 `pytest services/core-service/tests/test_pg_seed.py` 100% 通过：
1. 验证两库所有表与种子数据行数完整。
2. 验证 `meta_pool_mapping` 每池唯一主映射约束生效。
3. 验证使用 `wh_readonly` 执行 `DELETE FROM dwd_prod_info` 抛出 PostgreSQL `InsufficientPrivilege` 异常。