"""将 ChatbiPlatform/cokeai 加入 sys.path，确保导入本服务的 app 包。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

# 单元测试强制使用 Mock 模式，避免 .env 中配置的真实 LLM 被调用
os.environ.setdefault("LLM_MODE", "mock")
if "CORE_SERVICE_URL" not in os.environ:
    os.environ["CORE_SERVICE_URL"] = ""
