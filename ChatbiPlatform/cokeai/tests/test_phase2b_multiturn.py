"""Phase 2B Task 4 cokeai 验收入口。

cokecatalog 与 cokeai 均使用顶层 ``app`` 包；同一 pytest 进程同时收集两个服务时会发生
包名冲突。本入口在非隔离模式下通过子进程运行真实 cokeai 验收用例，保证联合命令可执行。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1]
IMPL_FILE = Path(__file__).with_name("_phase2b_multiturn_impl.py")


def test_phase2b_multiturn_isolated() -> None:
    env = os.environ.copy()
    env["CHATBI_COKEAI_ISOLATED"] = "1"
    env["PYTHONPATH"] = str(SERVICE_ROOT)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(IMPL_FILE), "-q"],
        cwd=str(SERVICE_ROOT.parent),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        "cokeai 多轮验收子进程失败\n"
        f"STDOUT:/n{result.stdout}/nSTDERR:/n{result.stderr}"
    )
