#!/usr/bin/env python3
"""轻量本地 Embedding OpenAI 兼容网关（使用 sentence-transformers 本地权重）。

供 ``cokeai`` 以 ``EMBEDDING_MODE=openai_api`` 调用：
    POST /v1/embeddings
    {"model": "...", "input": ["文本1", "文本2"]}
    -> {"object": "list", "model": "...", "data": [{"object":"embedding","index":0,"embedding":[...]}], ...}

运行示例（使用已安装 sentence-transformers 的本地虚拟环境）：
    F:\\ai\\st-env\\Scripts\\python.exe infra/finetune/embedding/serve_embedding_api.py \
        --model-dir F:\\models\\bge-small-finance-v2 --host 0.0.0.0 --port 8100
"""

from __future__ import annotations

import argparse
import json
import math
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_MODEL_DIR = r"F:\models\bge-small-finance-v2"
DEFAULT_MODEL_NAME = "/models/bge-small-finance-v2"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8100

_MODEL: Any = None
_MODEL_LOCK = threading.Lock()


def _load_model(model_dir: str) -> Any:
    global _MODEL
    with _MODEL_LOCK:
        if _MODEL is not None:
            return _MODEL
        from sentence_transformers import SentenceTransformer

        print(f"[embedding-gateway] loading model: {model_dir}", flush=True)
        _MODEL = SentenceTransformer(model_dir)
        print("[embedding-gateway] model ready", flush=True)
        return _MODEL


def _normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(float(value) ** 2 for value in vector))
    if norm <= 0 or not math.isfinite(norm):
        return [0.0 for _ in vector]
    return [float(value) / norm for value in vector]


def _parse_inputs(payload: dict[str, Any]) -> list[str]:
    raw = payload.get("input")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        if all(isinstance(item, str) for item in raw):
            return [str(item) for item in raw]
        # 兼容部分客户端以 token id 列表传入的场景：仅接受字符串数组
        raise ValueError("input 数组仅支持字符串")
    raise ValueError("input 必须为字符串或字符串数组")


class EmbeddingHandler(BaseHTTPRequestHandler):
    server_version = "ChatBIEmbeddingGateway/1.0"
    args: argparse.Namespace

    def _json_response(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        print(f"[embedding-gateway] {self.address_string()} {format % args}", flush=True)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") in {"", "/health", "/v1/models"}:
            self._json_response(
                200,
                {
                    "status": "ok",
                    "service": "embedding-gateway",
                    "model_dir": self.args.model_dir,
                    "model": self.args.model_name,
                },
            )
            return
        self._json_response(404, {"error": {"message": "Not Found"}})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/")
        if path not in {"/v1/embeddings", "/embeddings"}:
            self._json_response(404, {"error": {"message": "Not Found"}})
            return
        try:
            content_length = int(self.headers.get("Content-Length") or "0")
            body_raw = self.rfile.read(content_length) if content_length > 0 else b"{}"
            payload = json.loads(body_raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("请求体必须为 JSON 对象")
            texts = _parse_inputs(payload)
            model_name = str(
                payload.get("model") or self.args.model_name or DEFAULT_MODEL_NAME
            ).strip() or DEFAULT_MODEL_NAME
            started = time.perf_counter()
            if texts:
                model = _load_model(self.args.model_dir)
                with _MODEL_LOCK:
                    embeddings = model.encode(texts, normalize_embeddings=True)
                if hasattr(embeddings, "tolist"):
                    embeddings = embeddings.tolist()
                vectors = [_normalize(list(item)) for item in embeddings]
            else:
                vectors = []
            dim = len(vectors[0]) if vectors else int(self.args.dim)
            data = [
                {
                    "object": "embedding",
                    "index": index,
                    "embedding": vector,
                }
                for index, vector in enumerate(vectors)
            ]
            self._json_response(
                200,
                {
                    "object": "list",
                    "model": model_name,
                    "data": data,
                    "dim": dim,
                    "usage": {
                        "prompt_tokens": sum(len(text) for text in texts),
                        "total_tokens": sum(len(text) for text in texts),
                    },
                    "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                },
            )
        except ValueError as exc:
            self._json_response(400, {"error": {"message": str(exc)}})
        except Exception as exc:  # noqa: BLE001
            self._json_response(500, {"error": {"message": f"embedding failed: {exc}"}})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本地 Embedding OpenAI 兼容网关")
    parser.add_argument("--model-dir", default=DEFAULT_MODEL_DIR)
    parser.add_argument("--model-name", default=DEFAULT_MODEL_NAME)
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--dim", type=int, default=512)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    # 预加载模型，避免首个请求超时，并让启动日志明确反馈就绪
    _load_model(args.model_dir)
    EmbeddingHandler.args = args
    server = ThreadingHTTPServer((args.host, args.port), EmbeddingHandler)
    print(
        f"[embedding-gateway] listening on http://{args.host}:{args.port} "
        f"(model_dir={args.model_dir})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
