# Phase 4 - Task 2：PG 与 ClickHouse 高速批量灌库与可逆还原工具

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行灌库与只读验证测试并停止等待确认。

---

## 1. 开发目标
开发高速批量灌库脚本，在 5 秒内将 11.2 万行离线数据导入 PostgreSQL (`chatbi_warehouse`) 与 ClickHouse (`trade_ck`)，建立查询索引并确保只读账号权限隔离，同时支持一键还原轻量种子数据。

## 2. 具体开发内容
1. **扩展数仓表 DDL（`scripts/phase4_datagen/ddl_phase4_pg.sql` & `ddl_phase4_ck.sql`）**：
   - PG DDL：在 `chatbi_warehouse` 中创建/重建 Task 1 定义的 6 张业务表及 `dim_trade_calendar`（使用精确数值类型 `NUMERIC`/`DOUBLE PRECISION`/`DATE`），建立复合索引（如 `(prod_code, trade_date)`、`(desk_id, trade_date)`）并向 `wh_readonly` 授予 `SELECT` 权限。
   - CK DDL：在 `trade_ck` 中创建/重建 4 张 `MergeTree` 表（事实表按 `PARTITION BY toYYYYMM(trade_date)` 分区），确保 `ck_ro` 具备只读查询权限。
2. **编写高速灌库与还原脚本（`scripts/phase4_datagen/load_pg_ck.py`）**：
   - 支持命令行参数：
     - `--reset`：清空目标表、应用 Phase 4 扩展 DDL、使用 PG `COPY ... FROM STDIN`（6 万行控制在 3 秒内）与 `clickhouse-connect` 的 `insert_df`（5.2 万行控制在 2 秒内）高速灌入 `datasets/phase4_offline/` 数据。
     - `--restore-lite`：一键还原 Phase 1～3B 轻量演示种子数据（调用现有 `init_seed.py` 与 `init_trade.sql`），保障前序回归测试随时可跑。
     - `--verify-only`：仅比对两库实时行数与 `manifest.json` 是否 100% 一致，并输出各表灌入耗时。
3. **编写灌库与只读隔离验收测试（`tests/phase4/test_phase4_load.py`）**：
   - 校验 PG 与 CK 共 11 张表行数与 `manifest.json` 零偏差。
   - 校验 `wh_readonly` 与 `ck_ro` 执行 `SELECT COUNT(*)` 正常，执行 `DELETE`/`DROP`/`INSERT` 均抛出权限拒绝异常。

## 3. 验收标准（DoD）
1. 运行 `python scripts/phase4_datagen/load_pg_ck.py --reset`，总灌库耗时 < 10 秒且 Exit Code 0。
2. 运行 `pytest tests/phase4/test_phase4_load.py -v` 100% 通过。