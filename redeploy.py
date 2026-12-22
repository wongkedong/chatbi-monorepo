#!/usr/bin/env python3
r"""ChatBI Platform 部署与实例启停脚本。

功能：
- 默认叠加 docker-compose.dev.yml，保留 PostgreSQL/Redis/MySQL/ClickHouse/ES 的宿主机端口映射，
  便于本地 DBeaver 等客户端连接；
- 默认（redeploy）：重建并重启前端与后端应用容器 cokeai、cokecatalog、cokeweb，
  启动前强制走 Docker 构建，启动后等待健康检查并清理 Redis 查询结果缓存；
- start：重新构建镜像、强制重建并重启全部实例（或指定服务），同时清理 Redis 查询结果缓存；
- stop：停止全部实例（或指定服务），保留容器与数据卷；
- restart：重启全部实例（或指定服务），等待健康检查通过；
- gateway：仅重启宿主机本地 Embedding OpenAI 兼容网关（F:\ai\st-env + F:\models\bge-small-finance-v2）。

当目标服务包含 ``cokeai`` 时，redeploy / start / restart / stop 会联动管理本地 Embedding 网关：
- redeploy / start / restart：重启网关并等待 /health 就绪；
- stop：停止本地网关进程。

用法（在任意目录执行均可，脚本自动定位项目根目录）：
    python redeploy.py                    # 一键重建并部署全部应用服务（默认保留本地端口映射）
    python redeploy.py --no-cache         # 忽略 Docker 构建缓存
    python redeploy.py --no-dev           # 不叠加 docker-compose.dev.yml（不暴露本地数据库端口）
    python redeploy.py cokeai             # 只重新部署指定服务
    python redeploy.py start              # 重建镜像并重新创建、启动全部实例
    python redeploy.py stop               # 关闭/停止全部实例
    python redeploy.py restart            # 重启全部实例
    python redeploy.py stop cokeai        # 仅停止指定服务
    python redeploy.py --restart          # 参数式写法：重启全部实例
    python redeploy.py gateway            # 仅重启本地 Embedding 网关
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_SERVICES = ["cokeai", "cokecatalog", "cokeweb"]
# 兜底列表：正常情况下优先通过 docker compose config --services 动态读取
FALLBACK_ALL_SERVICES = [
    "postgres",
    "redis",
    "mysql-risk",
    "clickhouse-trade",
    "elasticsearch",
    "cokesandbox",
    "cokecatalog",
    "cokeai",
    "prometheus",
    "cokeweb",
]
HEALTH_TIMEOUT_SECONDS = 180

# 本地 Embedding OpenAI 兼容网关配置（可通过环境变量覆盖）
GATEWAY_PYTHON = os.getenv("EMBEDDING_GATEWAY_PYTHON") or r"F:\ai\st-env\Scripts\python.exe"
GATEWAY_SCRIPT = ROOT / "infra" / "finetune" / "embedding" / "serve_embedding_api.py"
GATEWAY_MODEL_DIR = os.getenv("EMBEDDING_GATEWAY_MODEL_DIR") or r"F:\models\bge-small-finance-v2"
GATEWAY_HOST = os.getenv("EMBEDDING_GATEWAY_HOST") or "0.0.0.0"
try:
    GATEWAY_PORT = int(os.getenv("EMBEDDING_GATEWAY_PORT") or "8100")
except ValueError:
    GATEWAY_PORT = 8100
GATEWAY_HEALTH_TIMEOUT_SECONDS = 120
GATEWAY_STATE_DIR = ROOT / "logs"
GATEWAY_PID_FILE = GATEWAY_STATE_DIR / "embedding_gateway.pid"
GATEWAY_LOG_FILE = GATEWAY_STATE_DIR / "embedding_gateway.log"

ACTION_ALIASES: dict[str, str] = {
    "redeploy": "redeploy",
    "deploy": "redeploy",
    "start": "start",
    "up": "start",
    "begin": "start",
    "stop": "stop",
    "close": "stop",
    "off": "stop",
    "restart": "restart",
    "reboot": "restart",
    "gateway": "gateway",
    "embedding": "gateway",
    "embedding-gateway": "gateway",
}


def _run(
    command: list[str],
    *,
    capture: bool = False,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=str(ROOT),
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _detect_compose() -> list[str]:
    for candidate in (["docker", "compose"], ["docker-compose"]):
        result = _run(candidate + ["version"], capture=True)
        if result.returncode == 0:
            return candidate
    raise RuntimeError(
        "未检测到 Docker Compose，请确认已安装 Docker Desktop 并启动 Docker 服务。"
    )


# ---------------------------------------------------------------------------
# 本地 Embedding OpenAI 兼容网关管理（F:\ai\st-env + F:\models\bge-small-finance-v2）
# ---------------------------------------------------------------------------


def _gateway_available() -> bool:
    return (
        Path(GATEWAY_PYTHON).is_file()
        and GATEWAY_SCRIPT.is_file()
        and Path(GATEWAY_MODEL_DIR).exists()
    )


def _gateway_unavailable_detail() -> str:
    missing: list[str] = []
    if not Path(GATEWAY_PYTHON).is_file():
        missing.append(f"Python 环境缺失：{GATEWAY_PYTHON}")
    if not GATEWAY_SCRIPT.is_file():
        missing.append(f"网关脚本缺失：{GATEWAY_SCRIPT}")
    if not Path(GATEWAY_MODEL_DIR).exists():
        missing.append(f"模型目录缺失：{GATEWAY_MODEL_DIR}")
    return "；".join(missing) or "未知原因"


def _gateway_health_url() -> str:
    return f"http://127.0.0.1:{GATEWAY_PORT}/health"


def _gateway_healthy(timeout: float = 1.5) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(_gateway_health_url(), timeout=timeout) as response:
            return int(getattr(response, "status", 200)) == 200
    except Exception:  # noqa: BLE001 - 连接失败/超时统一视为未就绪
        return False


def _read_gateway_pid() -> int | None:
    try:
        text = GATEWAY_PID_FILE.read_text(encoding="utf-8").strip()
        return int(text.splitlines()[0].strip()) if text else None
    except Exception:  # noqa: BLE001
        return None


def _write_gateway_pid(pid: int) -> None:
    try:
        GATEWAY_STATE_DIR.mkdir(parents=True, exist_ok=True)
        GATEWAY_PID_FILE.write_text(f"{pid}\n", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 写入网关 PID 文件失败：{exc}", file=sys.stderr)


def _remove_gateway_pid() -> None:
    try:
        GATEWAY_PID_FILE.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


def _tail_gateway_log(lines: int = 20) -> str:
    try:
        if not GATEWAY_LOG_FILE.is_file():
            return ""
        content = GATEWAY_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(content[-lines:])
    except Exception:  # noqa: BLE001
        return ""


def _gateway_command_line(pid: int) -> str:
    if os.name == "nt":
        command = (
            f'(Get-CimInstance Win32_Process -Filter "ProcessId = {int(pid)}")'
            ".CommandLine"
        )
        result = _run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture=True,
        )
        if result.returncode != 0:
            return ""
        return result.stdout.strip()
    try:
        raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
        return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
    except Exception:  # noqa: BLE001
        return ""


def _looks_like_gateway_process(pid: int) -> bool:
    command_line = _gateway_command_line(pid).lower()
    if not command_line:
        return False
    return (
        "serve_embedding_api.py" in command_line
        or str(GATEWAY_SCRIPT).lower() in command_line
    )


def _listening_pids_on_port(port: int) -> list[int]:
    pids: list[int] = []
    if os.name == "nt":
        script = (
            f"Get-NetTCPConnection -LocalPort {int(port)} -State Listen "
            "-ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess"
        )
        result = _run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture=True,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                try:
                    pid = int(line.strip())
                except ValueError:
                    continue
                if pid > 0 and pid not in pids:
                    pids.append(pid)
        if not pids:
            result = _run(["netstat", "-ano", "-p", "tcp"], capture=True)
            for line in result.stdout.splitlines():
                parts = line.split()
                if len(parts) < 4:
                    continue
                local_addr = parts[1]
                if not (local_addr.endswith(f":{port}")):
                    continue
                state = parts[3].upper() if len(parts) >= 5 else ""
                if state and not state.startswith("LISTEN"):
                    continue
                try:
                    pid = int(parts[-1])
                except ValueError:
                    continue
                if pid > 0 and pid not in pids:
                    pids.append(pid)
        return pids
    result = _run(
        [
            "sh",
            "-c",
            f"command -v lsof >/dev/null 2>&1 && lsof -tiTCP:{int(port)} -sTCP:LISTEN || true",
        ],
        capture=True,
    )
    for line in result.stdout.splitlines():
        try:
            pid = int(line.strip())
        except ValueError:
            continue
        if pid > 0 and pid not in pids:
            pids.append(pid)
    return pids


def _terminate_gateway_pid(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return
    try:
        os.kill(int(pid), signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.time() + 5
    while time.time() < deadline and _looks_like_gateway_process(int(pid)):
        time.sleep(0.2)
    if _looks_like_gateway_process(int(pid)):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def _stop_gateway() -> str:
    pid_file_pid = _read_gateway_pid()
    candidates: list[int] = []
    if pid_file_pid is not None:
        candidates.append(pid_file_pid)
    for pid in _listening_pids_on_port(GATEWAY_PORT):
        if pid not in candidates:
            candidates.append(pid)

    stopped: list[int] = []
    for pid in candidates:
        if not _looks_like_gateway_process(pid):
            continue
        _terminate_gateway_pid(pid)
        stopped.append(pid)
    _remove_gateway_pid()

    if stopped:
        deadline = time.time() + 10
        while time.time() < deadline and _gateway_healthy(timeout=0.5):
            time.sleep(0.3)
        if _gateway_healthy(timeout=0.5):
            raise RuntimeError(
                f"Embedding 网关停止超时（PID {', '.join(str(pid) for pid in stopped)}）"
            )
        return f"已停止 Embedding 网关（PID {', '.join(str(pid) for pid in stopped)}）"
    if _gateway_healthy(timeout=0.8):
        return (
            f"未找到可停止的网关进程（端口 {GATEWAY_PORT} 可能被其他进程占用）"
        )
    return "Embedding 网关未运行"


def _start_gateway() -> str:
    if _gateway_healthy(timeout=1.0):
        return f"Embedding 网关已在运行（端口 {GATEWAY_PORT}）"
    if not _gateway_available():
        raise RuntimeError(f"本地 Embedding 网关环境不可用：{_gateway_unavailable_detail()}")
    GATEWAY_STATE_DIR.mkdir(parents=True, exist_ok=True)
    command = [
        str(GATEWAY_PYTHON),
        str(GATEWAY_SCRIPT),
        "--model-dir",
        str(GATEWAY_MODEL_DIR),
        "--host",
        GATEWAY_HOST,
        "--port",
        str(GATEWAY_PORT),
    ]
    popen_kwargs: dict[str, object] = {
        "cwd": str(ROOT),
        "stdin": subprocess.DEVNULL,
        "text": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = int(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True
    log_handle = GATEWAY_LOG_FILE.open("a", encoding="utf-8")
    try:
        process = subprocess.Popen(
            command,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            **popen_kwargs,  # type: ignore[arg-type]
        )
    except Exception as exc:  # noqa: BLE001
        log_handle.close()
        raise RuntimeError(f"启动 Embedding 网关失败：{exc}") from exc
    finally:
        try:
            log_handle.close()
        except Exception:  # noqa: BLE001
            pass

    _write_gateway_pid(process.pid)
    deadline = time.time() + GATEWAY_HEALTH_TIMEOUT_SECONDS
    while time.time() < deadline:
        if _gateway_healthy(timeout=1.0):
            return (
                f"Embedding 网关已启动（PID {process.pid}，端口 {GATEWAY_PORT}）"
            )
        if process.poll() is not None:
            _remove_gateway_pid()
            log_tail = _tail_gateway_log()
            detail = f"\n{log_tail}" if log_tail else ""
            raise RuntimeError(
                f"Embedding 网关进程已退出（exit={process.returncode}）：{GATEWAY_LOG_FILE}{detail}"
            )
        time.sleep(0.5)
    _terminate_gateway_pid(process.pid)
    _remove_gateway_pid()
    log_tail = _tail_gateway_log()
    detail = f"\n{log_tail}" if log_tail else ""
    raise RuntimeError(
        f"等待 Embedding 网关健康检查超时（{GATEWAY_HEALTH_TIMEOUT_SECONDS}s）：{GATEWAY_LOG_FILE}{detail}"
    )


def _ensure_gateway_running() -> str:
    if _gateway_healthy(timeout=1.0):
        return f"Embedding 网关运行正常（端口 {GATEWAY_PORT}）"
    return _start_gateway()


def _restart_gateway() -> str:
    stop_message = _stop_gateway()
    if _gateway_healthy(timeout=0.8):
        raise RuntimeError("无法停止现有 Embedding 网关进程，请检查端口占用")
    start_message = _start_gateway()
    if stop_message == "Embedding 网关未运行":
        return start_message
    return f"{stop_message}；{start_message}"


def _handle_gateway(action_label: str, services: list[str]) -> None:
    if "cokeai" not in services:
        return
    if not _gateway_available():
        print(
            f"[INFO] 未检测到本地 Embedding 网关环境，跳过网关{action_label}："
            f"{_gateway_unavailable_detail()}"
        )
        return
    print(f"[网关] {action_label}本地 Embedding 网关（端口 {GATEWAY_PORT}）...")
    try:
        if action_label == "停止":
            message = _stop_gateway()
        elif action_label == "确保启动":
            message = _ensure_gateway_running()
        else:
            message = _restart_gateway()
        print(f"  - {message}")
    except Exception as exc:  # noqa: BLE001
        if action_label == "停止":
            print(f"[WARN] {exc}", file=sys.stderr)
        else:
            raise RuntimeError(f"本地 Embedding 网关{action_label}失败：{exc}") from exc


def _run_gateway_only() -> int:
    if not _gateway_available():
        raise RuntimeError(f"本地 Embedding 网关环境不可用：{_gateway_unavailable_detail()}")
    print("=" * 60)
    print(f"项目根目录：{ROOT}")
    print(f"重启本地 Embedding 网关：{GATEWAY_PYTHON}")
    print(f"模型目录：{GATEWAY_MODEL_DIR}")
    print(f"监听地址：http://{GATEWAY_HOST}:{GATEWAY_PORT}")
    print("=" * 60)
    message = _restart_gateway()
    print(f"  - {message}")
    print("=" * 60)
    print("本地 Embedding 网关已重启并健康就绪。")
    print("=" * 60)
    return 0


def _compose_files(use_dev: bool = True) -> list[str]:
    files = ["-f", str(ROOT / "docker-compose.yml")]
    if use_dev:
        dev_file = ROOT / "docker-compose.dev.yml"
        if not dev_file.is_file():
            raise RuntimeError(f"未找到开发覆盖文件：{dev_file}")
        files.extend(["-f", str(dev_file)])
    return files


def _available_services(compose: list[str], files: list[str]) -> list[str]:
    """动态读取 compose 中声明的全部服务名，失败时回退内置列表。"""
    result = _run(compose + files + ["config", "--services"], capture=True)
    if result.returncode == 0:
        services = [
            line.strip() for line in result.stdout.splitlines() if line.strip()
        ]
        if services:
            return services
    return list(FALLBACK_ALL_SERVICES)


def _normalize_action(value: str | None) -> str | None:
    if value is None:
        return None
    key = str(value).strip().lower()
    if not key:
        return None
    if key not in ACTION_ALIASES:
        choices = " / ".join(sorted(set(ACTION_ALIASES.values())))
        raise ValueError(f"未知动作：{value!r}，可选：{choices}")
    return ACTION_ALIASES[key]


def _resolve_action_and_services(
    targets: list[str],
    *,
    flag_action: str | None,
    option_action: str | None,
    available_services: list[str],
) -> tuple[str, list[str]]:
    """解析位置参数与选项，返回 (动作, 目标服务列表)。"""
    remaining = [str(item).strip() for item in targets if str(item).strip()]
    positional_action: str | None = None
    if remaining and remaining[0].lower() in ACTION_ALIASES:
        positional_action = _normalize_action(remaining.pop(0))

    requested_actions = {
        action
        for action in (
            positional_action,
            _normalize_action(option_action),
            _normalize_action(flag_action),
        )
        if action is not None
    }
    if len(requested_actions) > 1:
        raise ValueError(f"动作参数冲突：{', '.join(sorted(requested_actions))}")
    action = next(iter(requested_actions), "redeploy")
    if action == "gateway":
        if remaining:
            raise ValueError("gateway 动作仅重启本地 Embedding 网关，不支持指定服务名")
        return action, []

    if remaining:
        selected = remaining
    elif action == "redeploy":
        selected = list(DEFAULT_SERVICES)
    else:
        # start / stop / restart 未指定服务时作用于 compose 全部实例
        selected = list(available_services)

    normalized_available = {str(name).lower(): str(name) for name in available_services}
    normalized_services: list[str] = []
    unknown: list[str] = []
    for name in selected:
        key = name.lower()
        if key not in normalized_available:
            unknown.append(name)
            continue
        actual = normalized_available[key]
        if actual not in normalized_services:
            normalized_services.append(actual)
    if unknown:
        raise ValueError(
            f"未知服务：{' '.join(unknown)}；可选服务：{' '.join(available_services)}"
        )
    if not normalized_services:
        raise ValueError("未解析到任何可执行的服务")
    return action, normalized_services


def _container_id(compose: list[str], files: list[str], service: str) -> str:
    result = _run(compose + files + ["ps", "-q", service], capture=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"查询容器失败：{service}")
    ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not ids:
        raise RuntimeError(f"服务未创建容器：{service}")
    return ids[-1]


def _container_state(container_id: str) -> str:
    result = _run(
        [
            "docker",
            "inspect",
            "--format",
            "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
            container_id,
        ],
        capture=True,
    )
    if result.returncode != 0:
        return "missing"
    return result.stdout.strip().lower() or "unknown"


def _wait_healthy(
    compose: list[str], files: list[str], services: list[str]
) -> dict[str, str]:
    ids = {service: _container_id(compose, files, service) for service in services}
    deadline = time.time() + HEALTH_TIMEOUT_SECONDS
    states: dict[str, str] = {}
    while time.time() < deadline:
        states = {
            service: _container_state(container_id)
            for service, container_id in ids.items()
        }
        if all(state == "healthy" for state in states.values()):
            return states
        failed = {
            service: state
            for service, state in states.items()
            if state in {"unhealthy", "exited", "dead", "missing"}
        }
        if failed:
            for service, state in failed.items():
                print(f"[ERROR] 服务 {service} 状态异常：{state}")
                logs = _run(
                    compose + files + ["logs", "--tail=80", service],
                    capture=True,
                )
                if logs.stdout.strip():
                    print(logs.stdout.strip())
                if logs.stderr.strip():
                    print(logs.stderr.strip(), file=sys.stderr)
            raise RuntimeError(f"服务健康检查失败：{failed}")
        time.sleep(2)
    raise RuntimeError(
        f"等待服务健康检查超时（{HEALTH_TIMEOUT_SECONDS}s）：当前状态 {states}"
    )


def _clear_result_cache(compose: list[str], files: list[str], services: list[str]) -> str:
    if "cokecatalog" not in services:
        return "跳过（本次未部署 cokecatalog）"
    code = (
        "from app.db import redis_client; "
        "print(redis_client.clear_result_cache())"
    )
    result = _run(
        compose + files + ["exec", "-T", "cokecatalog", "python", "-c", code],
        capture=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return f"失败（不影响服务运行）：{detail}"
    cleared = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "0"
    return f"已清理 {cleared} 条热点查询缓存"


def _print_states(states: dict[str, str]) -> None:
    for service, state in states.items():
        print(f"  - {service}: {state}")


def _run_redeploy(
    compose: list[str], files: list[str], services: list[str], *, no_cache: bool
) -> int:
    print("=" * 60)
    print(f"项目根目录：{ROOT}")
    print(f"重建并重启服务：{' '.join(services)}")
    print("=" * 60)
    _handle_gateway("重启", services)

    if no_cache:
        build_cmd = compose + files + ["build", "--no-cache", *services]
        print("[1/3] 无缓存构建镜像...")
        build_result = _run(build_cmd)
        if build_result.returncode != 0:
            return build_result.returncode
        up_cmd = compose + files + ["up", "-d", "--force-recreate", *services]
    else:
        print("[1/3] 构建镜像并强制重建容器...")
        up_cmd = compose + files + [
            "up",
            "-d",
            "--build",
            "--force-recreate",
            *services,
        ]

    up_result = _run(up_cmd)
    if up_result.returncode != 0:
        print("[ERROR] 容器启动失败，请查看上方 Docker 输出。")
        return up_result.returncode

    print("[2/3] 等待容器健康检查通过...")
    states = _wait_healthy(compose, files, services)
    _print_states(states)

    print("[3/3] 清理 Redis 热点查询缓存...")
    print(f"  - {_clear_result_cache(compose, files, services)}")

    print("=" * 60)
    print("部署完成，修改后的新代码已生效。")
    print("前端地址：http://localhost:8080")
    print("如浏览器仍显示旧内容，请按 Ctrl+F5 强制刷新。")
    print("=" * 60)
    return 0


def _buildable_services(
    compose: list[str], files: list[str], services: list[str]
) -> list[str]:
    """返回选中服务中具备 build 配置、可重新构建镜像的服务列表。"""
    result = _run(compose + files + ["config", "--format", "json"], capture=True)
    if result.returncode == 0 and result.stdout.strip():
        try:
            config = json.loads(result.stdout)
            service_configs = config.get("services") or {}
            return [
                service
                for service in services
                if isinstance(service_configs.get(service), dict)
                and service_configs[service].get("build")
            ]
        except (TypeError, ValueError):
            pass
    fallback = {"cokeai", "cokecatalog", "cokesandbox", "cokeweb"}
    return [service for service in services if service in fallback]


def _run_start(
    compose: list[str],
    files: list[str],
    services: list[str],
    *,
    no_cache: bool = False,
) -> int:
    print("=" * 60)
    print(f"项目根目录：{ROOT}")
    print(f"重建并重启实例：{' '.join(services)}")
    print("=" * 60)
    _handle_gateway("重启", services)
    build_services = _buildable_services(compose, files, services)
    if no_cache and build_services:
        print("[1/3] 无缓存构建镜像...")
        build_result = _run(compose + files + ["build", "--no-cache", *build_services])
        if build_result.returncode != 0:
            print("[ERROR] 镜像构建失败，请查看上方 Docker 输出。")
            return build_result.returncode
        print("[2/3] 强制重建并启动容器...")
        up_cmd = compose + files + ["up", "-d", "--force-recreate", *services]
    elif build_services:
        print("[1/3] 构建镜像并强制重建容器...")
        up_cmd = compose + files + [
            "up",
            "-d",
            "--build",
            "--force-recreate",
            *services,
        ]
    else:
        print("[1/3] 强制重建并启动容器（选中服务无需构建镜像）...")
        up_cmd = compose + files + ["up", "-d", "--force-recreate", *services]

    up_result = _run(up_cmd)
    if up_result.returncode != 0:
        print("[ERROR] 容器启动失败，请查看上方 Docker 输出。")
        return up_result.returncode

    print("[2/3] 等待容器健康检查通过...")
    states = _wait_healthy(compose, files, services)
    _print_states(states)

    print("[3/3] 清理 Redis 热点查询缓存...")
    print(f"  - {_clear_result_cache(compose, files, services)}")

    print("=" * 60)
    print("实例已全部重建并启动，修改后的新代码已生效。")
    print("如浏览器仍显示旧内容，请按 Ctrl+F5 强制刷新。")
    print("=" * 60)
    return 0


def _run_stop(compose: list[str], files: list[str], services: list[str]) -> int:
    print("=" * 60)
    print(f"项目根目录：{ROOT}")
    print(f"停止实例：{' '.join(services)}")
    print("=" * 60)
    stop_result = _run(compose + files + ["stop", *services])
    if stop_result.returncode != 0:
        print("[ERROR] 停止容器失败，请查看上方 Docker 输出。")
        return stop_result.returncode
    _handle_gateway("停止", services)
    print("=" * 60)
    print("实例已全部停止（容器与数据卷均保留，可使用 start 恢复）。")
    print("=" * 60)
    return 0


def _run_restart(compose: list[str], files: list[str], services: list[str]) -> int:
    print("=" * 60)
    print(f"项目根目录：{ROOT}")
    print(f"重启实例：{' '.join(services)}")
    print("=" * 60)
    _handle_gateway("重启", services)
    print("[1/2] 重启容器...")
    restart_result = _run(compose + files + ["restart", *services])
    if restart_result.returncode != 0:
        print("[ERROR] 重启容器失败，请查看上方 Docker 输出。")
        return restart_result.returncode

    print("[2/2] 等待容器健康检查通过...")
    states = _wait_healthy(compose, files, services)
    _print_states(states)

    print("=" * 60)
    print("实例已全部重启完成。")
    print("=" * 60)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "ChatBI Platform 部署与实例启停：默认重建部署应用服务；"
            "支持 start / stop / restart 控制全部或指定实例"
        )
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help=(
            "可选动作（start | stop | restart | redeploy | gateway，"
            "别名 close/off/up/embedding）与服务名；仅提供服务名时等价于 redeploy 指定服务"
        ),
    )
    parser.add_argument(
        "--action",
        choices=["redeploy", "start", "stop", "restart", "gateway"],
        default=None,
        help="显式指定动作",
    )
    action_group = parser.add_mutually_exclusive_group()
    action_group.add_argument(
        "--start",
        dest="flag_action",
        action="store_const",
        const="start",
        help="重新构建镜像并重启全部实例（或 targets 中指定服务）",
    )
    action_group.add_argument(
        "--stop",
        dest="flag_action",
        action="store_const",
        const="stop",
        help="关闭/停止全部实例（或 targets 中指定服务）",
    )
    action_group.add_argument(
        "--restart",
        dest="flag_action",
        action="store_const",
        const="restart",
        help="重启全部实例（或 targets 中指定服务），并联动重启本地 Embedding 网关",
    )
    action_group.add_argument(
        "--gateway",
        dest="flag_action",
        action="store_const",
        const="gateway",
        help="仅重启本地 Embedding OpenAI 兼容网关",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Docker 构建时禁用缓存（仅 redeploy / start 生效）",
    )
    dev_group = parser.add_mutually_exclusive_group()
    dev_group.add_argument(
        "--dev",
        dest="dev",
        action="store_true",
        default=True,
        help="叠加 docker-compose.dev.yml（默认已启用，保留本地数据库/中间件端口映射）",
    )
    dev_group.add_argument(
        "--no-dev",
        dest="dev",
        action="store_false",
        help="不叠加 docker-compose.dev.yml（不向宿主机暴露数据库/中间件端口）",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    raw_targets = [str(item).strip() for item in args.targets if str(item).strip()]
    requested_actions: set[str] = set()
    if raw_targets and raw_targets[0].lower() in ACTION_ALIASES:
        normalized = _normalize_action(raw_targets.pop(0))
        if normalized:
            requested_actions.add(normalized)
    for value in (args.action, args.flag_action):
        normalized = _normalize_action(value)
        if normalized:
            requested_actions.add(normalized)
    if len(requested_actions) > 1:
        parser.error(f"动作参数冲突：{', '.join(sorted(requested_actions))}")
    early_action = next(iter(requested_actions), None)
    if early_action == "gateway":
        if raw_targets:
            parser.error("gateway 动作仅重启本地 Embedding 网关，不支持指定服务名")
        if args.no_cache:
            print("[INFO] 动作 gateway 不执行镜像构建，已忽略 --no-cache。")
        try:
            return _run_gateway_only()
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

    try:
        compose = _detect_compose()
        files = _compose_files(args.dev)
        available_services = _available_services(compose, files)
        try:
            action, services = _resolve_action_and_services(
                list(args.targets),
                flag_action=args.flag_action,
                option_action=args.action,
                available_services=available_services,
            )
        except ValueError as exc:
            parser.error(str(exc))

        if args.no_cache and action not in {"redeploy", "start"}:
            print(f"[INFO] 动作 {action} 不执行镜像构建，已忽略 --no-cache。")

        if action == "redeploy":
            return _run_redeploy(compose, files, services, no_cache=args.no_cache)
        if action == "start":
            return _run_start(
                compose, files, services, no_cache=args.no_cache
            )
        if action == "stop":
            return _run_stop(compose, files, services)
        if action == "restart":
            return _run_restart(compose, files, services)
        print(f"[ERROR] 不支持的动作：{action}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
