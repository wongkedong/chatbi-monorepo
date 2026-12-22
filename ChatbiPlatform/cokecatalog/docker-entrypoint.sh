#!/bin/sh
set -e

echo "[cokecatalog] 幂等初始化 chatbi_meta / chatbi_warehouse 并应用 Phase 2A/2B/3A/3B-1/3B-2/5B/6A/6B/7A/8/9/10A 迁移..."
ATTEMPT=0
until python -m app.db.init_seed; do
  ATTEMPT=$((ATTEMPT + 1))
  if [ "$ATTEMPT" -ge 30 ]; then
    echo "[cokecatalog] init_seed 重试 30 次仍失败，退出" >&2
    exit 1
  fi
  echo "[cokecatalog] 数据库尚未就绪，1 秒后重试（${ATTEMPT}/30）..."
  sleep 1
done

echo "[cokecatalog] 启动 Uvicorn..."
exec "$@"
