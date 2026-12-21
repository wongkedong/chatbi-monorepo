-- ============================================================================
-- ChatBI PostgreSQL 初始化脚本（适用于官方 pgvector/pgvector:pg16 镜像）
-- 由 docker-entrypoint-initdb.d 在数据卷首次初始化时以 POSTGRES_USER 身份执行。
-- 幂等设计：角色与数据库不存在时创建，存在时校正密码与属主。
-- ============================================================================

-- 1. 创建两套业务账号 --------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meta_app') THEN
        CREATE ROLE meta_app LOGIN PASSWORD 'meta_app_pwd';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wh_readonly') THEN
        CREATE ROLE wh_readonly LOGIN PASSWORD 'wh_readonly_pwd';
    END IF;
END
$$;

ALTER ROLE meta_app WITH LOGIN PASSWORD 'meta_app_pwd';
ALTER ROLE wh_readonly WITH LOGIN PASSWORD 'wh_readonly_pwd';

-- 2. 创建两个数据库（chatbi_meta 归 meta_app 所有，chatbi_warehouse 归管理员） ---
SELECT 'CREATE DATABASE chatbi_meta OWNER meta_app'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'chatbi_meta')\gexec

SELECT 'CREATE DATABASE chatbi_warehouse OWNER postgres'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'chatbi_warehouse')\gexec

ALTER DATABASE chatbi_meta OWNER TO meta_app;
ALTER DATABASE chatbi_warehouse OWNER TO postgres;

-- 3. 库级权限隔离 ------------------------------------------------------------
-- chatbi_meta：仅 meta_app 可连接，禁用 PUBLIC 默认权限
REVOKE ALL ON DATABASE chatbi_meta FROM PUBLIC;
GRANT CONNECT ON DATABASE chatbi_meta TO meta_app;

-- chatbi_warehouse：仅授予 wh_readonly CONNECT（USAGE 与表级 SELECT 在库内授予）
REVOKE ALL ON DATABASE chatbi_warehouse FROM PUBLIC;
REVOKE ALL ON DATABASE chatbi_warehouse FROM wh_readonly;
GRANT CONNECT ON DATABASE chatbi_warehouse TO wh_readonly;

-- 4. chatbi_meta：启用 pgvector，并只允许 meta_app 在 public 下建表 -------------
\connect chatbi_meta

CREATE EXTENSION IF NOT EXISTS vector;

REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM wh_readonly;
GRANT USAGE, CREATE ON SCHEMA public TO meta_app;

-- 5. chatbi_warehouse：wh_readonly 仅 USAGE + 表级 SELECT --------------------
\connect chatbi_warehouse

REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM wh_readonly;
GRANT USAGE ON SCHEMA public TO wh_readonly;

-- 管理员（postgres）后续在 public 新建的表自动授予 wh_readonly SELECT
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
    GRANT SELECT ON TABLES TO wh_readonly;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLES FROM wh_readonly;
