# AI Factory OS — 产品差距与演进规划

> 版本：v1.0
> 日期：2026-11-25
> 基线 HEAD：`955b2384`
> 性质：**只读评估 + 规划**。未修改任何业务代码。

---

# 一、执行摘要

## 1.1 一句话结论

**AI Factory OS 拥有一套架构完整、经受过测试的执行内核，但当前没有任何一条从「用户说出目标」到「交付可用结果」的完整链路在生产环境中真实跑通过。**

问题不在基础设施不足，而在**最后一公里缺失**：入口薄、不透明、无交付物呈现。

## 1.2 支撑结论的关键事实

| 事实 | 证据 |
|---|---|
| 生产环境几乎为空 | `~/.factory`：**0 个 Agent、0 个 Skill、0 个 Workflow、0 个 Task 文件**；1 个占位公司（`name: ""`）、1 个空项目（`demo_repo`，`goal: ""`） |
| 无真实前端 | `apps/web/` 与 `apps/mobile/` **只有 `.gitkeep`**；`apps/api/*.html` 是**服务端静态快照**（无 fetch 调用）；`apps/desktop` 仅 305 行启动器 |
| 会话层用文本协议 | 非结构化工具调用，靠解析 `RUN: <命令>` 字符串（`docs/对比-Hermes-CLI-与AIFactoryOS-会话层.md`） |
| 全链止于"细拆" | `chain` 命令只到 ⑦细拆，**执行/验证/交付不在同一条命令内** |
| 真实执行有入口 | `run --plan --project` 已实现，`HermesRuntimeAdapter` 真实 subprocess 调用 |

## 1.3 与 DeepSeek Harness 的本质差异

**不是能力差，是范式差**：Harness 是「模型用结构化工具干任意事」，Factory 是「解析模型写的文本行转发给自家命令」。

但 Factory 有 Harness 没有的东西：**任务树、多 Agent 派工、公司/项目归属、全链审计、需求门禁**。这些是真正对标企业级的部分。

**结论**：不应该把 Factory 改成 Harness，应该**把 Harness 的体验层搬到 Factory 的治理层之上**。

---

# 二、事实与证据

## 2.1 评估方法

- 只读检查代码、文档、生产数据（只读方式）
- 优先复用已有实测文档（`能力地图`、`会话层对比`、`项目进度交接`）
- **未运行大规模测试**（遵守任务约束）
- 每个判断标注真实代码位置或数据证据

## 2.2 已检查的文件与入口

| 类别 | 文件/入口 |
|---|---|
| 能力清单 | `docs/CAPABILITY_MATRIX.md`（58 能力，全标 100%） |
| 实测能力 | `docs/能力地图-做什么-查看什么-控制什么.md`（含"还做不到"清单） |
| 会话层对比 | `docs/对比-Hermes-CLI-与AIFactoryOS-会话层.md` |
| 项目交接 | `docs/项目进度与交接.md`（v1.3.49 快照） |
| 架构裁决 | `docs/adr/0038-api-layer-retirement.md`、`docs/ssot/architecture.md` |
| CLI 入口 | `apps/cli/main.py`、`registry.py`、`domains/*.py`（13 域） |
| API | `apps/api/main.py`（1028 行）、`security.py`（814 行） |
| 前端 | `apps/api/*.html`、`apps/desktop/`、`apps/web/`、`apps/mobile/` |
| 执行内核 | `services/execution/runtime/adapters/{hermes,echo}.py` |
| 验证/交付 | `services/validation/`、`services/delivery/` |
| 生产数据 | `~/.factory/`（只读统计） |

## 2.3 关于 CAPABILITY_MATRIX 的可信度

该表将 58 项能力全部标为 **100%**（Core/CLI/API/Intent/-h/Test 全 ✅）。

**按任务原则，文档声明不能证明生产能力**。本次评估**不采用**该表的完成度数值，只把它作为"能力清单"参考。

**实证反例**：表中「21 API ~62 endpoints」标 100%，但 ADR-0038 已裁决 API 层退役，且 `docs/项目进度与交接.md:56` 明确写「`api/` 已删，待从 CLI 命令定义重建（**不是现役**）」。

---

# 三、产品现状总结（用户视角）

## 3.1 Factory 现在能做什么

**能做（有真实入口和证据）**：

1. **建组织**：`create company|department|project|task`
2. **需求→文档链**：`chain "需求原话" --project P-…` 跑完 ①定位→②会话→③理解→④PRD→⑤分析产物→⑥拆解→⑦细拆
3. **读代码库**：`understand <目录>`
4. **真执行**：`run --plan PLAN-… --project P-…` 派活给 Agent，在**项目仓库**里改代码并提交
5. **查看**：`status` / `dashboard` / `project show` / `tasktree` / `kanban` / `event` / `verification`（全部只读）
6. **控制**：`approval`（批准门）、`tasktree edit`（任务树可编辑）、`org member set`（归属）
7. **备份**：`backup create|list|restore`

## 3.2 哪些能力真正可用

| 能力 | 状态 | 依据 |
|---|---|---|
| 任务树 / 依赖 / 门禁 | **PRODUCTION_READY** | 1093 叶历史数据、`tasktree` 全套命令实测 |
| 多 Agent 派工 / CAS 认领 / 卡死回收 | **PRODUCTION_READY** | `run` 实现，会话层文档确认「这块 Factory 更强」 |
| 审计 / 事件 / 证据链 | **PRODUCTION_READY** | 3116 条 events，`event`/`evd` 命令 |
| 公司/项目归属 | **PRODUCTION_READY**（数据结构层） | `org/companies.json`、`projects.json` |
| Foundation 生命周期（Doctor/Repair/Uninstall/Lifecycle） | **PRODUCTION_READY** | 本会话已验收，1351+ 测试 |

## 3.3 需要人工大量介入的

- **任务分解**：分解器「不按缺口拆」（能力地图 #2），续做/返工容易拆错方向
- **验收判定**：只看模块自测，**没有端到端可玩性验收**（能力地图 #3）⇒ 假完成能一路绿灯
- **工作目录**：只能进入**项目**，公司/部门/工作空间不能进入（#4）
- **假完成回退**：不能把 done 的叶标回未完成（#1）

## 3.4 有代码但没形成用户体验的

| 能力 | 现状 | 用户看不到什么 |
|---|---|---|
| Execution Trajectory | 执行记录存在 `execution_records` | **无实时轨迹展示** |
| Artifact 交付 | `services/delivery/release_service.py` 存在 | **无 CLI/API/UI 入口**（盘点确认） |
| Verification 结果 | `verification` 命令可查 | 无 UI，无实时推送 |
| Agent 执行过程 | `HermesRuntimeAdapter` 真跑 | 用户只看到最终文本，**过程不可见** |
| 多 Agent 协作 | 派工机制存在 | 无协作可视化 |

## 3.5 用户最明显的阻碍

**第一位：入口薄。** 会话层用文本行协议，模型输出 `RUN: xxx` 被字符串切分后转发。这导致：
- 意图全靠模型即兴猜（环境事实不注入）
- `RUN: SESSION:` 这种输出会漏成命令
- 失败判定靠"退出码 + 抓错字样"⇒ 假成功

**第二位：过程不透明。** 用户看不到 Agent 在做什么、做到哪、为什么失败。

**第三位：无交付物呈现。** 做完了，结果在哪？需要自己去仓库找。

---

# 四、产品差距矩阵

> 状态词：PRODUCTION_READY / IMPLEMENTED / PARTIAL / CODE_ONLY / MISSING / UNKNOWN

## GAP-01 · 自然语言目标入口

| 字段 | 内容 |
|---|---|
| **产品场景** | 用户说"给 MarkPad 加一个协同编辑功能"，系统理解并组织工作 |
| **参考体验** | Harness：结构化工具调用，模型直接调 `run_conversation()` 派发工具 |
| **Factory 现状** | 会话层解析文本行 `RUN: <命令>`（`apps/cli/domains/chat.py`）；环境事实只注入"会话归属" |
| **状态** | **PARTIAL** |
| **用户影响** | 说人话经常被误解；`RUN: SESSION:` 这类输出会漏成命令；模型不知道仓库里有什么，只能编 |
| **已有资产** | `chat.py` 五区渲染、`domains/` 13 域命令表、`_top_command_names()` |
| **缺失能力** | ① 动作清单结构化（意图→动作→参数 schema）② 从命令注册表自动生成 ③ 环境事实注入（cwd/项目/命令清单/上一步结果）④ 结果结构化 `{ok, code, stdout, stderr}` |
| **优先级** | **P0** |
| **验收标准** | 用户说三种不同意图的话，系统在 3 轮内选对命令并执行，无需人工指路 |

## GAP-02 · 执行过程透明

| 字段 | 内容 |
|---|---|
| **产品场景** | 用户想知道"Agent 现在在干什么，为什么卡住了" |
| **参考体验** | Harness：实时流式输出 + 结构化 tool_calls 展示 |
| **Factory 现状** | `execution_records` 存结果；`run` 输出最终文本；**无实时流** |
| **状态** | **PARTIAL** |
| **用户影响** | 长时间任务像黑盒；失败只看到一句话，无法诊断 |
| **已有资产** | `services/execution/execution_records.py`、`traces/` 目录、`event` 命令 |
| **缺失能力** | 执行轨迹流（stdout/stderr 增量）、工具调用记录可视化、失败原因结构化 |
| **优先级** | **P0** |
| **验收标准** | 一次 10 分钟以上执行，用户能实时看到至少 3 个阶段进展 |

## GAP-03 · Workbench 工作台

| 字段 | 内容 |
|---|---|
| **产品场景** | 左边项目树、中间对话、右边看代码/Diff/Terminal/Artifact |
| **参考体验** | Harness：终端 + 文件 + 工具结果同屏 |
| **Factory 现状** | `apps/web/` 空占位；`apps/api/*.html` 是**静态快照**（无 fetch）；`apps/desktop` 仅 305 行 launcher |
| **状态** | **MISSING** |
| **用户影响** | 没有任何可视化工作界面；只能用 CLI 看文字 |
| **已有资产** | `apps/api/main.py` 的路由（Foundation/Plugin/MCP 已有真实 API）、`status.html` 生成器 |
| **缺失能力** | 真实前端工程、WebSocket/SSE 实时通道、Diff/Artifact 视图 |
| **优先级** | **P1**（P0 完成后再做，避免过早重做 UI） |
| **验收标准** | 一个真实项目在 Workbench 中完成"对话→执行→看 Diff→交付" |

## GAP-04 · Canonical Path 断裂

| 字段 | 内容 |
|---|---|
| **产品场景** | 从"我想要 X"到"X 做完并验收"一条链 |
| **参考体验** | Harness：单会话内闭环 |
| **Factory 现状** | `chain` 只到 ⑦细拆；`run` 是独立命令；验证/交付又各是独立命令 |
| **状态** | **PARTIAL** |
| **用户影响** | 用户要记住 4+ 条命令的正确顺序，任何一步断了不知道下一步 |
| **已有资产** | `chain.py`、`run`、`verification`、`delivery` 服务全部存在 |
| **缺失能力** | 阶段衔接的编排器 + 断点续跑 + 每阶段真实证据回填 |
| **优先级** | **P0** |
| **验收标准** | 一条命令从需求跑到验证通过并产出交付物 |

## GAP-05 · 真实验收与假完成防护

| 字段 | 内容 |
|---|---|
| **产品场景** | "这个功能真的能用了么？" |
| **参考体验** | Harness：工具返回结构化结果，ok/fail 明确 |
| **Factory 现状** | 验收只看模块自测（44 脚本全绿），**无端到端验收**（能力地图 #3 明确记录） |
| **状态** | **PARTIAL** |
| **用户影响** | **假完成能一路绿灯** —— 这是最危险的差距 |
| **已有资产** | `services/validation/{acceptance,engine,check_policy}.py`、`verification` 命令 |
| **缺失能力** | 端到端可玩性验收、真实用户路径验证、假完成检测 |
| **优先级** | **P0** |
| **验收标准** | 一个故意做假的实现能被验收拦住并给出证据 |

## GAP-06 · 后台任务与可恢复

| 字段 | 内容 |
|---|---|
| **产品场景** | 长任务跑着，用户去干别的，回来能继续 |
| **参考体验** | Harness：`/background`、`/stop`、`/queue`、cron |
| **Factory 现状** | `run` 有 `--limit --parallel`，`recover` 回收卡死认领；**无后台常驻 + 无恢复会话** |
| **状态** | **PARTIAL** |
| **用户影响** | 关掉终端任务就没了；工作目录重开就丢（能力地图 #5） |
| **已有资产** | `runlock`、`recover`、`checkpoint` 命令 |
| **缺失能力** | 后台守护、会话持久化工作目录、断点续跑 |
| **优先级** | **P1** |
| **验收标准** | 退出终端再回来，任务仍在跑且状态可见 |

## GAP-07 · Workforce 真实可用

| 字段 | 内容 |
|---|---|
| **产品场景** | 用户说"帮我找个擅长前端的 Agent" |
| **参考体验** | Harness：skills 自动发现/创建 |
| **Factory 现状** | 生产 `agents/` **0 文件**；`agent add` 命令存在但无真实注册 |
| **状态** | **CODE_ONLY** |
| **用户影响** | 派工机制存在但没人可派 |
| **已有资产** | `agent add|assign|release`、`HermesRuntimeAdapter` |
| **缺失能力** | 真实 Agent 注册、能力声明、自然语言创建 Agent |
| **优先级** | **P0**（否则 run 无从执行） |
| **验收标准** | 通过自然语言创建一个 Agent 并成功派活 |

## GAP-08 · Plugin/Skill 生态

| 字段 | 内容 |
|---|---|
| **产品场景** | 安装一个 MCP 工具让 Agent 能用 |
| **参考体验** | Harness：MCP 一行配置即接入 |
| **Factory 现状** | Plugin Kernel、MCP 安装器已实现且**本会话验证过真实 npm 安装** |
| **状态** | **IMPLEMENTED**（非 PRODUCTION_READY，因生产环境 0 安装） |
| **用户影响** | 能用但没人在用；默认无任何工具 |
| **已有资产** | `infrastructure/plugins/`、`apps/api/mcp_*.py`、`mcp_installer.py` |
| **缺失能力** | 默认技能集、自然语言安装体验 |
| **优先级** | **P1** |
| **验收标准** | 用户说"我需要能读网页"，系统推荐并安装 MCP |

## GAP-09 · 企业级语义的真实使用

| 字段 | 内容 |
|---|---|
| **产品场景** | 多公司隔离、跨部门协作、权限边界 |
| **参考体验** | （Harness 无此概念，这是 Factory 优势） |
| **Factory 现状** | 数据结构完整（`org/companies.json` 有 `parent_company`、`departments`、`knowledge_space`），但**只 1 个空公司** |
| **状态** | **PARTIAL** |
| **用户影响** | 语义完整但无真实使用验证；用户感受不到企业级能力 |
| **已有资产** | `org` 域全套、`workspace init` |
| **缺失能力** | 多公司真实用例、跨公司隔离验证 |
| **优先级** | **P2**（先跑通单公司闭环） |
| **验收标准** | 两个公司数据完全隔离，各自项目互不可见 |

## GAP-10 · API 与架构张力

| 字段 | 内容 |
|---|---|
| **产品场景** | 外部系统/移动端接入 |
| **参考体验** | — |
| **Factory 现状** | ADR-0038 裁决 API 退役，但当前 `apps/api/` 有 1842 行、31 文件闭包刚提交 |
| **状态** | **PARTIAL**（且**架构张力**） |
| **用户影响** | 无外部接入能力；UI 重建时规则不明 |
| **已有资产** | 现有 `main.py` 的 Foundation/Plugin/MCP 路由全部真实可用并有测试 |
| **缺失能力** | **需要裁决**：API 是"从 CLI 生成"还是"保留现有手写层" |
| **优先级** | **P1** |
| **验收标准** | 裁决明确后，UI 和数据源有唯一权威定义 |

---

# 五、目标产品形态：AI Factory Workbench

## 5.1 三栏 + 一区结构

```
┌─────────────┬──────────────────────────┬─────────────────────────┐
│  左：上下文  │      中：工作入口          │   右：Workbench         │
│             │                          │                         │
│ Company     │  自然语言对话流            │  ┌─ 执行轨迹（实时）    │
│  └ Project  │  ┌────────────────────┐  │  │  → 读文件 xxx       │
│     └ Session│  │ 用户：给 MarkPad   │  │  │  → 改 xxx           │
│        └ Work│  │ 加协同编辑         │  │  │  → 跑测试…          │
│             │  ├────────────────────┤  │  ├─ 代码 / Diff        │
│ Workforce   │  │ 系统：明白，计划 3 │  │  ├─ Terminal           │
│  ├ Agent    │  │ 步：①… ②… ③…      │  │  ├─ 浏览器/预览        │
│  ├ Skill    │  │ [批准] [修改]      │  │  └─ Artifact / 交付物  │
│  └ Tool     │  ├────────────────────┤  │                         │
│             │  │ 进度：② 执行中…    │  │                         │
│             │  └────────────────────┘  │                         │
└─────────────┴──────────────────────────┴─────────────────────────┘
┌──────────────────────────────────────────────────────────────────┐
│ 底部：任务与执行监控 — 运行中 N / 排队 M / 失败 K / 待审批 J      │
└──────────────────────────────────────────────────────────────────┘
```

## 5.2 每个区域调用哪些已有服务

| 区域 | 展示内容 | 已有服务 | 缺失 |
|---|---|---|---|
| **左：Company/Project** | 组织树、项目列表 | `org` 域、`projects.json` ✅ | 快速切换 UI |
| **左：Session/Work** | 会话、工作项 | `conversations/`、`tasks/` ✅ | 会话持久化工作目录 ❌ |
| **左：Workforce** | Agent/Skill/Tool | `agents/`、`plugins/` ✅ | **真实数据为空** ❌ |
| **中：对话** | 自然语言入口 | `chat.py` ✅ | **结构化动作** ❌ |
| **中：计划** | 生成的计划 + 批准 | `plan`/`approval` ✅ | 计划→执行的 UI 绑定 ❌ |
| **右：执行轨迹** | 实时 Agent 动作 | `execution_records` ✅ | **实时流通道** ❌ |
| **右：Diff** | 代码变更 | git ✅ | 展示层 ❌ |
| **右：Terminal** | 命令执行 | `exec` ✅ | Web 端 ❌ |
| **右：Artifact** | 交付物 | `delivery` ✅（无入口） | **CLI/API/UI 入口** ❌ |
| **底部：监控** | 运行状态 | `run-status`、`metrics` ✅ | 实时推送 ❌ |

## 5.3 关键约束

**所有区域必须调用同一套业务服务**，UI 只是投影。
不得在 UI 层写第二套业务逻辑（这是任务明令，也是 ADR-0038 的精神）。

---

# 六、Canonical Production Path 差距

```
Understand → Resolve → Plan → Schedule → Execute → Verify → Repair → Deliver → Learn
```

| 阶段 | 当前实现 | CLI | API | UI | 真实证据 | 断点 |
|---|---|---|---|---|---|---|
| **Understand** | `understand <目录>` 读代码库成事实 | ✅ | ❌ | ❌ | 命令存在 | 无 |
| **Resolve** | `chain ①定位`（会话/仓库定位） | ✅ | ❌ | ❌ | chain 内 | 无 |
| **Plan** | `chain ⑥拆解`→`⑦细拆`、`tasktree` | ✅ | ❌ | ❌ | 1093 叶历史 | **⚠️ 分解器不按缺口拆** |
| **Schedule** | 调度器 + 派工 | ✅ | ❌ | ❌ | `agent assign` | **⚠️ 生产 0 个 Agent** |
| **Execute** | `run --plan --project` + HermesAdapter | ✅ | ❌ | ❌ | 真实 subprocess | **⚠️ 过程不可见** |
| **Verify** | `verification` + `acceptance.py` | ✅ | ⚠️ | ❌ | 命令存在 | **⚠️ 无端到端验收** |
| **Repair** | `recover` 回收卡死 | ✅ | ❌ | ❌ | 命令存在 | **⚠️ 无失败诊断修复闭环** |
| **Deliver** | `delivery/release_service.py` | ❌ | ❌ | ❌ | 服务存在 | **❌ 无任何入口** |
| **Learn** | `learning/` 经验库 | ✅ 查 | ❌ | ❌ | `memory` 命令 | **❌ 不回灌到会话** |

## 6.1 真实断点（按严重度）

1. **Deliver 完全没入口** —— 有服务无 CLI/API/UI，用户拿不到交付物
2. **Learn 不回灌** —— 会话每次从零猜，经验库形同摆设
3. **Execute 过程不可见** —— 用户只能看到最终文本
4. **Verify 无端到端** —— 假完成能过
5. **Schedule 无人可派** —— 生产 0 个 Agent

## 6.2 可直连 vs 需新实现

| 连接 | 类型 |
|---|---|
| Understand → Resolve → Plan | ✅ 已连（chain 内） |
| Plan → Schedule | ⚠️ 需补：Task 到 Agent 的显式绑定 |
| Schedule → Execute | ✅ 已连（run） |
| Execute → Verify | ⚠️ 需补：执行结果自动触发验证 |
| Verify → Repair | ❌ 需新实现：失败诊断→修复建议→重试 |
| Verify → Deliver | ❌ 需新实现：验证通过→产出交付物 |
| Deliver → Learn | ❌ 需新实现：交付后经验回流 |

---

# 七、演进优先级

## P0 — 直接阻碍用户完成真实工作

| # | 能力 | 对应 GAP | 依赖 |
|---|---|---|---|
| 1 | 会话层结构化动作 + 环境注入 | GAP-01 | 无 |
| 2 | 执行过程透明（轨迹流） | GAP-02 | 无 |
| 3 | Canonical Path 编排器 | GAP-04 | 1、2 |
| 4 | 端到端验收（防假完成） | GAP-05 | 3 |
| 5 | 真实 Agent 注册与派活 | GAP-07 | 无 |

**实施顺序**：`1 → 2 → 5 → 3 → 4`

理由：1/2 是体验地基；5 是 Execute 的前置（否则没人可派）；3 串起来；4 保证结果可信。

## P1 — 提升效率与可靠性

| # | 能力 | 对应 GAP | 依赖 |
|---|---|---|---|
| 6 | Workbench 真实前端 | GAP-03 | P0 完成 |
| 7 | 后台任务与会话恢复 | GAP-06 | 3 |
| 8 | Plugin/Skill 默认集 | GAP-08 | 5 |
| 9 | API/架构裁决 | GAP-10 | 6 |

## P2 — 长期扩展

| # | 能力 | 对应 GAP |
|---|---|---|
| 10 | 多公司真实隔离 | GAP-09 |
| 11 | 其他 Factory（Data/Ops/Marketing） | — |
| 12 | 增量升级/回滚深化 | Foundation P1 已完成部分 |

---

# 八、第一轮 Sprint 候选方案

## 8.1 关于 MarkPad 作为验收对象

**检查结果：本机未找到 MarkPad 项目。**

- `find /home/shenl -maxdepth 3 -iname "*markpad*"` → **无结果**
- 生产 `~/.factory/org/projects.json` 只有 `P-4ae65065`（`demo_repo`，`repo_path=/home/shenl/demo_repo`，`goal` 为空）

**结论：MarkPad 当前不适合作为本轮验收对象**（项目不存在）。需要用户确认：
- 是否在其他路径？
- 是否要在本轮创建？
- 还是改用 `demo_repo` 或新建测试项目？

**这是待裁决事项，不独立决定。**

## 8.2 Sprint 建议：S1「说人话能执行，做完看得见」

**目标**：让用户能用自然语言发起一个任务，看到它被执行，并拿到结果。

| 项 | 内容 |
|---|---|
| **周期** | 2 周（时间盒） |
| **承诺范围** | 只做 P0 的 #1、#2、#5 |
| **明确不做** | UI 重做、多公司、其他 Factory、Upgrade |

### 8.2.1 验收场景（真实端到端）

```
用户在一个隔离 root 中：
  1. 说："帮我建一个项目，把 demo_repo 的 README 补上简介"     ← 自然语言
  2. 系统理解 → 提议计划（3 步）→ 用户批准
  3. Agent 真实在仓库改文件 → 用户实时看到动作
  4. 完成后显示 Diff + 交付物
  5. verification 显示真实通过
```

### 8.2.2 任务拆分

| Task | 内容 | 负责人建议 | 文件边界 | 依赖 |
|---|---|---|---|---|
| **S1-T1** | 动作清单结构化（意图→命令→参数 schema），从 `_top_command_names()` 自动生成 | Hermes | `apps/cli/domains/chat.py`、新增 `contracts/actions/` | 无 |
| **S1-T2** | 环境事实注入（cwd/项目/仓库路径/命令清单/上一步结果） | Hermes | `apps/cli/domains/chat.py`、`bootstrap/` | 无 |
| **S1-T3** | 结果结构化 `{ok,code,stdout,stderr}` 全命令统一 | Codex | `apps/cli/` dispatch 层 | 无 |
| **S1-T4** | 执行轨迹流（SSE 或日志增量） | Codex | `services/execution/`、`apps/api/main.py` | S1-T3 |
| **S1-T5** | Agent 注册 + 真实派活闭环 | Hermes | `plugins/agents/`、`services/execution/` | 无 |
| **S1-T6** | 端到端验收（真实用户路径） | Codex | `services/validation/acceptance.py` | S1-T1..T5 |

### 8.2.3 验收要求

| 层 | 要求 |
|---|---|
| CLI | `factory chat` 能理解 3 种意图并执行，无需人工指路 |
| API | `GET /api/foundation/execution/{id}/trajectory` 返回真实轨迹 |
| UI | 暂不要求（P1） |
| 证据 | 一次完整会话录制 + 真实 Diff + verification 通过 |

### 8.2.4 风险

| 风险 | 缓解 |
|---|---|
| 会话层改造影响现有 143 个会话 | 保持旧文本协议兼容，新协议并行 |
| 结构化动作与命令注册表不同步 | 从 `_top_command_names()` 单一来源生成 |
| 真实 Agent 执行不可控 | 隔离 root + 超时 + 审批门 |

---

# 九、暂缓事项

| # | 暂缓 | 理由 |
|---|---|---|
| 1 | 重做整个 UI | P0 未完成就做 UI，会做出"好看但没数据"的壳 |
| 2 | 重建 Kernel | 现有调度/派工/审计是 Factory 优势，不要动 |
| 3 | 为 Data/Ops/Marketing Factory 预建模块 | 没有用户场景，浪费时间 |
| 4 | 大量创建 Agent | 先有 1 个真能跑的，再扩展 |
| 5 | 只做管理后台 | 无执行能力的后台没有价值 |
| 6 | 引入新的 Agent 框架 | 现有 HermesAdapter 已能真实调用 |
| 7 | 多公司隔离优化 | 先跑通单公司闭环 |
| 8 | API 层重建 | 需先裁决（GAP-10），否则白做 |

---

# 十、风险与 UNKNOWN

## 10.1 UNKNOWN（证据不足，不判断）

| # | 事项 | 缺口 |
|---|---|---|
| U1 | DeepSeek Harness 的**具体产品能力** | 未访问其产品资料；本报告只引用 Hermes 官方文档作对标 |
| U2 | `run` 命令在**生产环境**真实执行过几次 | 生产 `agents/` 为 0、`tasks/` 为 0 ⇒ 无证据 |
| U3 | `delivery/release_service.py` 的实际可用性 | 无 CLI/API/UI 入口，无法验证 |
| U4 | 143 个会话中哪些是真实工作、哪些是测试 | 抽查 1 个是 `nosuchcmd` 测试 |
| U5 | MarkPad 项目位置 | 本机搜索无结果 |
| U6 | `apps/api` 与 ADR-0038 的最终关系 | 需用户裁决 |
| U7 | 生产 `events` 3116 条的构成 | 无法区分测试与真实工作 |

## 10.2 风险

| # | 风险 | 影响 |
|---|---|---|
| R1 | CAPABILITY_MATRIX 全标 100% 可能误导决策 | 高（已在本报告标注不可采用） |
| R2 | ADR-0038 与现有 API 代码的张力 | 中（需裁决） |
| R3 | 生产环境几乎为空，任何"生产能力"结论都缺乏证据 | 高 |
| R4 | 会话层改造可能破坏现有 143 个会话 | 中 |
| R5 | 完成度数值来自文档而非实证 | 中 |

---

# 十一、事实 / 建议 / 待裁决 区分

## 11.1 现状事实（有代码或数据证据）

- 生产环境 0 Agent / 0 Skill / 0 Task 文件
- `apps/web`、`apps/mobile` 只有 `.gitkeep`
- `apps/api/*.html` 无 fetch 调用（静态快照）
- `chain` 只到 ⑦细拆
- `delivery` 服务无 CLI/API 入口
- 会话层用文本行协议

## 11.2 产品建议（本报告的判断）

- 先做 P0（入口+透明+Agent），后做 UI
- Sprint S1 范围限定在 #1/#2/#5
- 不重做 Kernel、不预建其他 Factory

## 11.3 待用户裁决

| # | 事项 |
|---|---|
| D1 | **MarkPad 在哪？** 本轮验收对象用哪个项目 |
| D2 | ADR-0038 与现有 `apps/api` 的关系（API 是生成还是保留） |
| D3 | S1 的两周时间盒是否可接受 |
| D4 | 是否接受"先不做 UI"的 P0 策略 |
| D5 | CAPABILITY_MATRIX 是否需要按本报告修订（本任务禁止修改 SSOT） |

---

# 附录：本次实际检查清单

## A.1 读取的文档

| 文件 | 行数/规模 |
|---|---|
| `docs/CAPABILITY_MATRIX.md` | 917 行（读前 80 行 + 结构） |
| `docs/能力地图-做什么-查看什么-控制什么.md` | 97 行（全读） |
| `docs/对比-Hermes-CLI-与AIFactoryOS-会话层.md` | 92 行（全读） |
| `docs/项目进度与交接.md` | 230 行（读前 90 行） |
| `docs/adr/0038-api-layer-retirement.md` | 前 30 行 |
| `AGENTS.md` | 全文（自动加载） |

## A.2 检查的代码入口

| 类别 | 文件 |
|---|---|
| CLI | `apps/cli/main.py`、`registry.py`、`domains/chain.py`、`domains/chat.py` |
| API | `apps/api/main.py`（1028 行）、`security.py`（814 行） |
| 前端 | `apps/api/{index,status,chat}.html`、`apps/desktop/src/ui/launcher.js`、`apps/web/`、`apps/mobile/` |
| 执行 | `services/execution/runtime/adapters/{hermes,echo}.py`、`execution_records.py` |
| 验证 | `services/validation/{acceptance,engine,verification_service}.py` |
| 交付 | `services/delivery/release_service.py` |

## A.3 检查的生产数据（只读）

| 路径 | 方式 | 结果 |
|---|---|---|
| `~/.factory/*/` 文件计数 | `find -type f \| wc -l` | agents 0 / skills 0 / tasks 0 / workflows 0 / projects 1 / conversations 143 |
| `~/.factory/factory.db` | sqlite `mode=ro` | 只有 `events` 表，3116 行 |
| `~/.factory/org/{projects,companies}.json` | `cat` | 1 空公司 + 1 空项目 |
| 一个 conversation | `head -c 350` | 内容为 `nosuchcmd`（测试数据） |

## A.4 未执行

- 未运行任何大规模测试
- 未启动服务
- 未修改任何代码、文档、配置
- 未执行 Git 写操作
- 未触碰 `~/factory-venv`
- 未修改 CAPABILITY_MATRIX 或任何 SSOT
