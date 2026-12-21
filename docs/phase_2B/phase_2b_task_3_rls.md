# Phase 2B - Task 3：企业级认证（JWT/SSO）、通用 RLS 引擎与脱敏前置

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行安全测试并停止等待确认。

---

## 1. 开发目标
升级为标准 JWT/SSO 身份鉴权与 RBAC 菜单控制，彻底消除 RLS 硬编码实现多维通用模板注入（Fail-Closed），并在结果出数与 NLG 总结前建立不可绕过的敏感列脱敏防线。

## 2. 具体开发内容
1. **JWT / SSO 鉴权模块（`ChatbiPlatform/cokecatalog/app/security/auth.py` & `app/api/auth_routes.py`）**：
   - 实现 `POST /api/v1/auth/sso/mock-login`、`GET /api/v1/auth/sso/users`、`GET /api/v1/auth/me`，并在 `app/main.py` 挂载路由。
   - 实现 `get_current_user`（解析 `Authorization: Bearer <token>`，支持 `mock_sso` 与 `oidc` 双模式）及 `require_roles(["ADMIN"])`。
   - 为 `/api/v1/meta/*` 写接口与 `/api/v1/audit/*` 强制挂载 `ADMIN` 角色守卫。
   - 同步更新 `ChatbiPlatform/cokecatalog/tests/conftest.py` 鉴权夹具，确保前序测试无缝兼容。
2. **通用 RLS 引擎升级（`ChatbiPlatform/cokecatalog/app/services/sql_compiler.py`）**：
   - 移除所有 `manager_id`/`desk_id` 硬编码，完全按 `meta_rls_rule` 与 JWT `attributes` 动态渲染。
   - 若用户角色命中 `allow_bypass_roles`（如 `ADMIN`）则放行；否则读取 `user.attributes.get(user_attr_key)`，**若缺失或为空强制 Fail-Closed 注入 `AND 1 = 0`**，绝不放行全表。
3. **确定性脱敏前置引擎（`ChatbiPlatform/cokecatalog/app/services/masking_service.py`）**：
   - 实现 `PHONE`、`ID_CARD`、`NAME`、`EMAIL`、`HASH` 五种脱敏规则；按字段池 `unmask_roles` 与用户角色比对决定是否脱敏。
   - 在 `app/services/query_orchestrator.py` 强制执行顺序：`数仓出数 → masking_service 脱敏 → 推送 result SSE & 发送脱敏后 rows_preview 给 cokeai`。
4. **管理接口扩展（`ChatbiPlatform/cokecatalog/app/api/meta_routes.py`）**：
   - 新增 `/api/v1/meta/datasources`（CRUD + `POST /{ds_id}/test`，GET 响应密码恒掩码为 `"******"`）与 `/api/v1/meta/rls-rules` CRUD。

## 3. 验收标准（DoD）
运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase2b_security.py` 100% 通过：
1. 无 JWT 返回 `401`；`mgr_a` 写元数据返回 `403`。
2. **Fail-Closed 测试**：缺少 `allowed_dept_codes` 属性的 JWT 查询绑定了 `rls_dept` 的对象，验证编译出 `AND 1 = 0` 返回 0 行。
3. **脱敏前置测试**：`mgr_a` 查询含手机号/身份证号的发行人表，断言返回表格已脱敏且发往 `cokeai` 的 `rows_preview` 绝不含明文；`compliance_01` 与 `admin` 返回明文。