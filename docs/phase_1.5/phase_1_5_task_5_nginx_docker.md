# Phase 1.5 - Task 5：Nginx 网关配置与全栈 Docker Compose 编排

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后拉起全栈容器并验证健康状态，停止等待确认。

---

## 1. 开发目标
完成前后端与双服务的容器化打包、Nginx 统一入口与 SSE 透传配置，并在 Docker 网络层实现 `ai-service` 与数据库的物理隔离。

## 2. 具体开发内容
1. **三服务 Dockerfile**：
   - `services/ai-service/Dockerfile`（`python:3.11-slim`，含健康检查）。
   - `services/core-service/Dockerfile`（`python:3.11-slim`，启动入口自动执行幂等 `init_seed.py` 后启 Uvicorn）。
   - `apps/web/Dockerfile`（多阶段构建：`node:20-alpine` 打包 → `nginx:alpine` 托管 `dist/` 与 `infra/nginx/nginx.conf`）。
2. **Nginx 网关配置（`infra/nginx/nginx.conf`）**：
   - 监听 `80`，托管前端静态文件并配置 `try_files $uri $uri/ /index.html;`。
   - `/api/v1/query/ask/stream` 独立匹配块：**强制配置 `proxy_http_version 1.1`、`proxy_set_header Connection ""`、`proxy_buffering off`、`proxy_cache off`、`chunked_transfer_encoding on`、`proxy_read_timeout 120s`**。
   - 其余 `/api/` 转发至 `http://core-service:8000`。
3. **全栈 `docker-compose.yml`（三网隔离）**：
   - `edge_net`：`web-gateway` ↔ `core-service`
   - `internal_ai_net`：`core-service` ↔ `ai-service`
   - `db_net`：`core-service` ↔ `postgres`（**`ai-service` 不加入 `db_net`**）
   - 全服务配置 `healthcheck` 与 `depends_on: condition: service_healthy`，对外仅暴露 `8080:80`。

## 3. 验收标准（DoD）
1. 执行 `docker compose up --build -d`，30 秒内 4 个容器（`postgres`、`ai-service`、`core-service`、`web-gateway`）全部进入 `healthy` 状态。
2. `curl -I http://localhost:8080` 返回 200；`curl http://localhost:8080/api/v1/users` 返回 3 个角色 JSON。