# Phase 5A - Task 4：业务人话版《取数说明书》、金融级表格升级与全栈回归验收

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行前端构建与全栈回归验收并输出报告。

---

## 1. 开发目标
将底层确定性引擎的“白盒技术细节”翻译为业务人员一眼看懂、点击即可微调的《人话版取数说明书》，全面升级数据表格的金融排版与导出能力，补齐 0 结果急救与一键追问胶囊，完成 Phase 5A 全栈验收。

## 2. 具体开发内容
1. **双轨白盒口径卡升级（`src/components/CaliberCapsule.vue`）**：
   - **默认展示：人话版《取数说明书》**：
     - 清晰呈现：数据来源与时效（数据源名 + 方言徽章 + 截至日期；若触发跨表公共水位线对齐，用醒目浅蓝提示条说明原因）、计算防错说明（如命中 `N:M` 防膨胀或衍生公式中文表达式）、安全与权限范围（RLS 角色范围 + 脱敏列提示）。
     - **口径胶囊“所见即改”**：将时间区间、筛选条件、TopN 数量渲染为带微编辑图标的可点击胶囊；点击弹出轻量 Popover 修改后直接调用 `/api/v1/query/rerun-dsl` 毫秒级重算并同步更新多轮状态。
   - **折叠展开：专家技术白盒**：收纳带一键复制的 SQL 代码块、DSL JSON 与各阶段耗时分布，不干扰普通业务阅读。
2. **金融级数据表格升级（`src/components/DataTable.vue`）**：
   - 表头吸顶（`sticky top-0`）与首列冻结（`sticky left-0`），宽表横向滚动不丢主键名称。
   - 数值列强制启用等宽数字排版（`tabular-nums`）+ 右对齐 + 千分位格式化；含“涨跌/环比/同比/收益/净流入”语义的数值列默认渲染国内金融**红涨绿跌**配色（提供右上角小开关可切换）。
   - 工具栏新增 **“复制表格（TSV）”** 与 **“导出 Excel/CSV”**（带 UTF-8 BOM 防中文乱码）按钮，复用 `useToast.ts` 给出反馈。
3. **0 结果急救与一键追问胶囊（`src/components/ZeroResultCard.vue` & `src/views/ChatView.vue`）**：
   - `ZeroResultCard.vue`：根据归因结果自动生成可执行急救按钮（如 `[放宽时间范围至近 30 天重查]`、`[移除当前筛选条件重查]`），点击直接触发重查。
   - 每条成功回答气泡底部生成 2～3 个上下文追问胶囊（如 `按类型看环比`、`只看前 5 名`、`切换图表视图`），点击直接驱动多轮对话或视图切换。
4. **全栈回归验收与文档更新**：
   - 在 `ChatbiPlatform/cokeweb` 执行 `npm run type-check` 与 `npm run build` 更新 `dist/`。
   - 启动全栈 `docker compose up --build -d`，运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase5a_sse_suggest.py tests/e2e/test_phase3b_2_e2e.py -v` 验证零退化。
   - 更新 `README.md`，补充 Phase 5A 的 3 种导航布局、实时流程图与业务可解释性特性说明。

## 3. 验收标准（DoD）
1. `ChatbiPlatform/cokeweb` 下 `npm run type-check` 与 `npm run build` 均 0 报错通过。
2. 全栈容器健康运行，Phase 5A 后端单测与既有 E2E 回归测试 **100% 通过，零 Failure**。