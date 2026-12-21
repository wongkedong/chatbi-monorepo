# Phase 3A - Task 2：智能图表推荐引擎（`cokeai`）与安全 Python 归因沙箱（`cokesandbox`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `cokeai` 新增规则优先的智能图表推荐与归因脚本生成能力，构建完全隔离的 Python 归因分析沙箱 `ChatbiPlatform/cokesandbox`，并在 `cokecatalog` 编排层打通脱敏数据流转。

## 2. 具体开发内容
1. **智能图表推荐（`ChatbiPlatform/cokeai/app/services/chart_service.py`）**：
   - 挂载 `POST /internal/v1/chart/recommend`，实现确定性规则推荐：1 行全数值 → `kpi`；时间列+数值 → `line`；维度+数值+百分比/增长率 → `combo`（双 Y 轴）；分类+正数值（2～8 行且问句含占比/分布/构成）→ `pie`；分类+1～2 数值（2～20 行）→ `bar`；其余或 0 行 → `table_only`。
   - 可选支持 `LLM_MODE=openai` 时用 27B 优化图表标题（失败静默回退规则结果）。
2. **归因代码生成（`ChatbiPlatform/cokeai/app/services/llm_service.py`）**：
   - 挂载 `POST /internal/v1/semantic/generate-analysis-code`，基于脱敏 `rows_preview` 与 `objective` 生成 `def analyze(df: pd.DataFrame) -> dict`（Mock 模式内置净值波动率标准差计算脚本）。
3. **隔离 Python 沙箱服务（`ChatbiPlatform/cokesandbox/`）**：
   - `app/executor.py`：
     - **AST 静态安全审计**：仅允许白名单模块（`pandas`, `numpy`, `math`, `statistics`），禁止非白名单导入、双下划线属性访问（如 `__subclasses__`、`__builtins__`）及 `open/eval/exec/compile/__import__`。
     - **独立子进程受限执行**：`multiprocessing` 子进程加载受限 `__builtins__`，强制 `timeout_sec=5` 秒硬杀进程。
   - `app/main.py`：暴露 `POST /execute` 与 `GET /health`；`Dockerfile` 使用非 root 用户 `sandboxuser`。
4. **编排串联（`ChatbiPlatform/cokecatalog/app/services/`）**：
   - 新增 `sandbox_client.py`；升级 `query_orchestrator.py`：常规出数脱敏后调 `/chart/recommend` 写入 `chart_spec`；遇 `COMPLEX_ANALYSIS` 时先执行 `base_fetch_dsl`（强制 RLS + 脱敏前置）→ 调 `cokeai` 生成脚本 → 调 `cokesandbox` 执行 → 再推荐图表，输出 `analysis_mode="PYTHON_SANDBOX"` 与 `sandbox_code`。

## 3. 验收标准（DoD）
运行 `pytest ChatbiPlatform/cokesandbox/tests/test_sandbox_security.py ChatbiPlatform/cokeai/tests/test_phase3a_chart.py` 100% 通过：
1. 沙箱成功计算 10 日净值标准差并输出正确排名表格。
2. **安全红线测试**：提交 `import os; os.system('id')`、`open('/etc/passwd')`、`().__class__.__base__.__subclasses__()` 返回 `SECURITY_REJECTED`；提交死循环返回 `TIMEOUT`。
3. 图表推荐 6 种类型（`line/bar/pie/combo/kpi/table_only`）100% 命中预期。