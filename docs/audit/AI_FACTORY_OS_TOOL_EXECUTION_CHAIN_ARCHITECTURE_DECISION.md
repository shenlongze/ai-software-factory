# AI Factory OS 工具执行链统一架构决策（阶段 0）

> 日期：2026-11-29
> 性质：**只读决策分析**。未修改任何代码、配置、数据库；未访问 `~/.factory`；未提交 Git；未实施任何迁移。
> 基线：`main` @ `955b2384`，v1.4.0
> 依据报告：`docs/audit/AI_FACTORY_OS_DEEPSEEK_HARNESS_SOURCE_REUSE_ANALYSIS.md` §11/§12（B-1 的前置决策）

---

## 决策（先给结论）

**推荐方案 C，但必须附带一条修正。**

> **以 `tool.py` 的 `Tool` / `ToolRegistry` / `ToolExecutor` 作为唯一执行核心（吸收方案 B 的内核），
> `registry.py` + `adapters.py` 作为"工具目录 + 适配器"降格为被调用的叶子，`executor.py` 退役。**
>
> 即：**C 的形态（编排与执行分离），B 的内核（谁是执行者）**。

**不推荐 A。理由不是命名，而是实测：`executor.py` 的真实解析器只能执行 23 条已实现工具中的 6 条（26%）。**

**不推荐纯 B。理由：B 若直接删掉 `executor.py`，会丢失它唯一独有的能力——按 `module.func` 字符串动态解析（17 个调用方中的 6 个正依赖这条路径）。必须先把该能力收敛进 `ToolRegistry.register`。**

---

## 1. 当前双轨真实结构

### 1.1 先纠正一个前提：不是"双轨"，是"三段式 + 一条旁路"

报告中此前描述的"两条执行链"经本轮完整取证后需要修正为：

```
                    ┌─────────────────────────────────────────────┐
   目录层           │ registry.py  (39 条 TOOL_DEFS 静态元数据)     │
   (谁存在)         │   status: implemented 23 / planned 16        │
                    │   fn: 16 条 None, 其余多为不可解析的自由文本  │
                    └────────────────┬────────────────────────────┘
                                     │ 被 list_tools/get_tool 读取
                    ┌────────────────┴────────────────┐
                    │                                 │
   适配器层   adapters.py (11 个函数)              ← 无权限、无 schema、无审计
              code_search/scan/list_tasks/read_doc/
              backup/git_status/monitor/quality_score
                    │                                 │
                    │ 被 executor._resolve_fn 解析     │ 被 CLI 直接调用（旁路）
                    ▼                                 ▼
   ┌──────────────────────────┐        ┌───────────────────────────────┐
   │ 链 A: executor.py        │        │ 链 C: CLI `factory tool run`  │
   │ execute_tool()           │        │ _dispatch_tool()  →  adapters │
   │ Registry→Permission→     │        │ 无 ToolResult、无权限、无审计   │
   │ Schema→Execute           │        └───────────────────────────────┘
   └──────────────────────────┘
              │ fn(root, project_id, params)
              ▼
   ┌──────────────────────────────────────────────────────────────┐
   │ 链 B: tool.py                                                │
   │ Tool(契约) / ToolRegistry(注册表) / ToolPermissionPolicy     │
   │ ToolExecutor.execute(): Lookup→Enabled→Permission→Schema→    │
   │                         Handler → ToolResult                 │
   └──────────────────────────────────────────────────────────────┘
              ▲
              │ 唯一真实装配点（均为"可装配但未装配"）
              │
   ┌──────────┴───────────┬──────────────────┬─────────────────┐
   │ AgentExecutionLoop   │ MCPToolRegistry  │ Skills            │
   │ _tool_executor(Any)  │ .register(tool)  │ check_tool_access │
   └──────────────────────┴──────────────────┴─────────────────┘
```

**三段式**：目录（`registry.py`）→ 适配器（`adapters.py`）→ 执行器（`executor.py` 或 `tool.py`）。
**一条旁路**：CLI `factory tool run` 跳过全部执行器，直接调 `adapters`。

### 1.2 两条链的性质差异（对象契约层面）

| 维度 | 链 A `executor.py` | 链 B `tool.py` |
|---|---|---|
| 工具标识 | 字符串 `tool_id`，查 `registry.TOOL_DEFS` | `Tool` 对象，查 `ToolRegistry` 实例 |
| 工具来源 | **仅 39 条静态元数据** | 任意 `Tool` 注册（internal / mcp） |
| 执行函数 | `fn` 字段的 `"module.func"` 字符串，**动态 import** | `Tool.handler` 可调用对象，**构造时绑定** |
| 返回值 | `dict {"ok":bool,"error"/"output"}` | `ToolResult{success,output,error,metadata}` |
| 权限 | `SENSITIVE_TOOLS` 硬编码 4 个 + `ctx["confirm"]` 布尔 | `ToolPermissionPolicy{allowed_agent_ids, allow_all}`，**默认全拒** |
| 输入校验 | `_check_schema`（自写 required/int） | `validate_against_schema`（JSON Schema 子集） |
| 输出校验 | **无** | `output_schema` 字段存在但**未调用** |
| 审计/事件 | 无 | `event_callback` → `RuntimeEvent` |
| 来源可溯 | 无 | `Tool.source`（internal/mcp）+ `metadata` |

**结论：链 B 的对象模型严格包含链 A 的能力集合，且多出权限模型、来源溯源、事件回调、`ToolResult` 契约。链 A 唯一独有的是"字符串动态解析"。**

### 1.3 调用方实测（关键发现）

**链 A `execute_tool` 的调用方：0 个。**

```
$ grep -rn --include=*.py 'execute_tool' . | grep -v .git/
./build/lib/ai_factory_os/plugins/tools/executor.py:63:def execute_tool(
./src/ai_factory_os/plugins/tools/executor.py:63:def execute_tool(
```
—— 命中仅两处，均为定义本身（`build/` 是构建产物副本）。**全仓（含测试）零调用。**

**链 B `ToolExecutor` 的构造点：0 个。**

```
$ grep -rn --include=*.py 'ToolExecutor(' src      → 0 命中
$ grep -rn --include=*.py 'tool_executor=' src    → 0 命中
$ grep -rn --include=*.py 'AgentExecutionLoop(' src → 0 命中
```

`AgentExecutionLoop` 里 `tool_executor: Any = None`（`execution_loop.py:291`），
且**没有任何地方构造它**。`_run_tool_action` 在未装配时走诚实失败：
`"tool executor not configured"`（`execution_loop.py:540-546`）。

> **这意味着：两条执行链在生产代码中都没被装配。当前"实际能跑的执行路径"只有 CLI 旁路。**

**CLI 旁路（链 C）**：`apps/cli/main.py:5434 _dispatch_tool`，
`sub == "run"` 时 `fn = getattr(A, tid)` 直接调 `adapters` 函数（`:5449-5468`）。
**不经 `ToolResult`、不经权限、不经 schema、不经审计。**

---

## 2. 两条链的调用关系图

### 2.1 链 A 实际调用关系

```
[无任何调用方]

executor.py:63 execute_tool(tool_id, params, context)
  ├─ registry.get_tool(tool_id)            → dict 元数据
  ├─ 检查 status == "implemented"
  ├─ SENSITIVE_TOOLS & ctx.get("confirm")  → 硬编码 4 工具
  ├─ _check_schema(tool, params)           → required + int 类型
  ├─ _resolve_fn(tool["fn"])               → importlib "module.func"
  └─ fn(root, project_id, params)          → dict
```

**注意**：`_resolve_fn` 会尝试把 `tools.adapters.x` 重写成
`ai_factory_os.plugins.tools.x`（`executor.py:32-34`），所以它能解析 `adapters` 里的函数。

### 2.2 链 B 实际调用关系

```
[无生产构造点；以下为设计意图 + 可达的注册入口]

MCP 侧（唯一真实写入者）
  plugins/mcp/client.py:599  self._tool_registry.register(tool)
      └─ MCPToolAdapter: MCP tool → Tool(source="mcp")
         client.py:419/490 注明"执行权仍在 ToolExecutor"

Skills 侧（读权限，不执行）
  plugins/skills/skill.py:294 check_tool_access(agent_id, agent_skills, tool_id)
      ├─ 环1 Agent has Skill
      ├─ 环2 Skill includes Tool
      └─ 环3 Tool Permission allows（未装配 tool_registry 时"宽容"）

Agent 侧（装配点，未接线）
  execution_loop.py:540  if self._tool_executor is None: → 诚实失败
  execution_loop.py:556  self._tool_executor.execute(tool_id, tool_input, agent.id, context=...)
      └─ 期待返回对象带 .success / .error

ToolExecutor.execute(tool_id, tool_input, agent_id, context)   tool.py:335
  ├─ registry.get(tool_id)                    → Tool | None
  ├─ tool.enabled
  ├─ tool.permission_policy.allows(agent_id)  → 默认全拒
  ├─ validate_against_schema(input_schema)    → tool.py:187
  ├─ 注入 workspace_root / event_callback
  └─ tool.handler(tool_input, ctx) → ToolResult
```

### 2.3 能力矩阵（谁能执行什么）

| 入口 | 能执行的工具 | 权限 | 输入校验 | 输出校验 | 审计事件 | 可执行数量 |
|---|---|---|---|---|---|---|
| 链 C（CLI `tool run`） | `adapters` 里 8 个函数名 | ❌ | ❌ | ❌ | ❌ | 8（但只按 `adapters` 名，非工具 id） |
| 链 A（`executor.py`） | `TOOL_DEFS` 中可解析的 `fn` | 硬编码 4 | 弱 | ❌ | ❌ | **6 / 23** |
| 链 B（`tool.py`） | 任何已 `register` 的 `Tool` | ✅ 白名单 | ✅ | 字段有、未调用 | ✅ 回调 | **取决于注册数（当前生产为 0）** |

---

## 3. 所有主要调用方

| 调用方 | 文件:行 | 用哪条链 | 现状 |
|---|---|---|---|
| **CLI `factory tool list/show`** | `apps/cli/main.py:5443-5452` | 只读 `registry.py` | ✅ 可用（列目录，不执行） |
| **CLI `factory tool run`** | `apps/cli/main.py:5453-5468` | **旁路 adapters** | ✅ 可用（**无治理**） |
| **AgentExecutionLoop** | `execution_loop.py:540,556` | 期望链 B（`ToolExecutor`） | ⚠️ **未装配**，走诚实失败 |
| **MCP 注册** | `plugins/mcp/client.py:599` | 写链 B（`ToolRegistry`） | ✅ 注册逻辑存在，但**无执行器消费** |
| **Skills 权限链** | `plugins/skills/skill.py:294` | 读链 B（`ToolPermissionPolicy`） | ✅ 逻辑存在，依赖 `tool_registry` 装配 |
| **Plugin Kernel** | `infrastructure/plugins/kernel.py` | **不涉及工具执行** | 仅 `PLUGIN_TYPES` 含 `"tool"` 作为插件类型标签（`:30`），无执行 |
| **MCP Session Manager** | `infrastructure/plugins/mcp_session_manager.py` | **不涉及**（`ToolExecutor`/`ToolRegistry` 均 0 命中） | 走自己的 `invoke_tool` |
| **Services / API** | — | 无 | 0 命中 |
| **测试** | `scripts/`（57 个 test_*.py，约 1,218 用例） | **两条链均无直接测试** | 见 §7 |

### 3.1 测试覆盖实测（负证据）

```
$ grep -rn --include=*.py 'ToolExecutor\|execute_tool' . | grep -v ./build/ | grep -v .git/ \
    | grep -v '^./src/ai_factory_os/plugins/tools/'
→ 仅 execution_loop.py / skill.py / mcp/client.py 的注释提及，无测试文件

$ grep -rln 'ToolExecutor\|ToolRegistry\|validate_against_schema' scripts/ → 0
$ grep -rln 'execute_tool\|tools.executor' scripts/ → 0
$ grep -rln 'AgentExecutionLoop\|execution_loop' scripts/ → 0
```

**结论：两条执行链在 `scripts/` 下覆盖率为 0。**
`scripts/` 中只有 MCP 层测试（`test_mcp_*.py` 8 个），它们测的是 MCP 连接/安装/会话，
**不测 `ToolExecutor.execute` 路径**。

---

## 4. 三种方案对比

### 方案 A：以 `executor.py` 为统一执行入口

| 维度 | 评估 |
|---|---|
| 架构一致性 | ❌ **差**。执行入口是"字符串 → 动态 import"，与 AI Factory OS 的 Contract 化方向相反；且 `executor.py` 无 `Tool` 契约、无 `ToolResult`、无来源溯源 |
| 现有调用方兼容 | ⚠️ **0 个生产调用方，兼容性无从谈起**——这既是不冲突，也是**没人在用** |
| Security / Governance | ❌ **不可接受**。权限只有硬编码 `SENSITIVE_TOOLS` 4 项 + 布尔 `confirm`；无 agent 级白名单；无事件/审计 |
| 插件扩展能力 | ❌ 差。新工具必须改 `registry.py` 静态列表并保证 `fn` 是可 import 的字符串——**已实测 17/23 做不到** |
| 测试迁移成本 | 低（无测试可迁），但**意味着要新写全部测试** |
| 是否需要兼容层 | 需要（供 MCP/Skill 接入） |
| 是否产生重复 | 是。`Tool`/`ToolRegistry`/`ToolPermissionPolicy` 已存在，选 A 等于**废弃并重写** |
| 对 A-1/A-2/A-3/B-1 影响 | ❌ **B-1 无法实施**：管线需要"执行对象（含 token、signal、定义快照）"，而 A 的输入只有 `dict`。A-1（schema 子集）挂上去也没有对象可校验；A-2（错误分类）无 `ToolResult` 可承载 |

**实测致命缺陷**：用 `executor._resolve_fn` 真实解析 23 条 `implemented` 工具：

```
OK   6 条：code_search / quality_score / coverage / quality_gate / monitor / backup
FAIL 17 条：req_discovery('pipeline.discovery') / prd_generate('actions.generate_prd') /
            arch_design / task_decompose('FeatureTaskGenerator') / impact_analysis /
            code_exec('exec run') / retry_switch('B-5 路由') / experience_reuse /
            git_ops('cli_factory.git') / test_run('pytest') / contract_test /
            longrun / version_mgmt('version 流程') / release_gate('eval gate') /
            health_check('cli_doctor') / audit_trace('audit_trace') / alert('monitor.check_alerts')
```

**26% 的可用率。** 方案 A 若成为唯一入口，等于让 17 个"已实现"工具全部变成不可执行。

### 方案 B：以 `tool.py` 为统一执行入口

| 维度 | 评估 |
|---|---|
| 架构一致性 | ✅ **最好**。`Tool` 是协议无关领域模型（`tool.py:90`），`ToolResult` 是显式契约，`ToolPermissionPolicy` 默认最小权限 |
| 现有调用方兼容 | ✅ MCP 已按此模型注册（`client.py:599`）；Skills 已按此模型鉴权（`skill.py:294`）；`execution_loop` 已在等它 |
| Security / Governance | ✅ **最强**。agent 级白名单 + `event_callback` 可接审计 |
| 插件扩展能力 | ✅ 好。新工具 = 构造 `Tool` 注册，无需改静态列表 |
| 测试迁移成本 | 中（无现存测试，需新写；但 `Tool` 模型易测） |
| 是否需要兼容层 | **需要**——见下 |
| 是否产生重复 | ⚠️ 若直接删 `executor.py`，会丢失"字符串动态解析"能力 |
| 对 A-1~B-1 影响 | ✅ 全部可实施（有对象可承载） |

**风险点（必须解决，否则 B 不成立）**：
1. **CLI `tool run` 旁路必须改造**，否则"统一入口"是假的。
2. **`TOOL_DEFS` 的 `fn` 字段有 17 条不可解析**——若强行让 `ToolRegistry` 从其自动构造 `Tool`，会注册出一批必然失败的 Tool。**必须在注册期 fail-loud**。
3. 丢掉 `executor.py` 的 `module.func` 动态解析后，`adapters` 的接入方式要重新定义。

### 方案 C：编排 / 契约 / 执行三层分离

> `executor.py` 保留编排职责，`tool.py` 统一 Tool 契约与执行，形成单一管线。

| 维度 | 评估 |
|---|---|
| 架构一致性 | ✅ 好——但**前提是"编排职责"确实存在** |
| 现有调用方兼容 | ✅ 兼容（`executor` 保留为薄编排层，旧调用不受影响） |
| Security / Governance | ✅ 由 `tool.py` 承担 |
| 插件扩展能力 | ✅ 好 |
| 测试迁移成本 | 中（编排态与执行态都要测） |
| 是否需要兼容层 | **不需要额外层**（`executor.py` 本身就是兼容层） |
| 是否产生重复 | ⚠️ **中度风险**：若"编排"只是把 `executor` 的旧逻辑再包一层，就是第三套逻辑 |
| 对 A-1~B-1 影响 | ✅ 同 B |

**方案 C 的关键问题**：`executor.py` 当前**根本没有"编排"逻辑**——
它只有"查元数据 → 查权限 → 查 schema → 解析 fn → 调 fn"。这与 `ToolExecutor.execute` 的前四步**完全重叠**。
所谓"编排"如果只是重复这四步，C 就退化成了"两套执行 + 一层壳"。

**但经过实测，C 有一个 B 不具备的真实价值**：`executor.py` 独占**字符串动态解析**能力
（`registry.py` 的 39 条元数据是"目录"，`adapters.py` 是"适配器"，二者靠 `_resolve_fn` 拼接）。
这个"目录 + 适配器 + 解析"的职责在 B 中无处安放。

---

## 5. 推荐方案及具体理由

### 5.1 推荐：**C 的形态 + B 的内核**（记为 C′）

```
C′ = tool.py 拥有【契约 + 注册 + 执行 + 权限】
   + registry.py/adapters.py 降格为【工具目录 + 适配器叶】
   + executor.py 退役（其动态解析能力迁入 ToolRegistry 的注册适配器）
```

### 5.2 具体理由（逐条基于实测）

**理由 1：B 的对象模型严格超集于 A。**
`Tool` 有 `input_schema`/`output_schema`/`handler`/`permission_policy`/`source`/`metadata`/`created_at`；
`ToolResult` 有 `success`/`output`/`error`/`metadata`。A 只有 `dict` 进出。
选 A = 主动放弃契约层，与后续 A-1/A-2/A-3/B-1 **全部冲突**。

**理由 2：A 的可用面实测只有 26%。**
6/23 可解析。这不是"实现不完整"的偶发问题，而是**设计使然**：
`TOOL_DEFS.fn` 是"给人看的描述"（`exec run`、`version 流程`、`B-5 路由`），不是可执行引用。
把描述当执行入口，必然大面积失败。

**理由 3：B 已有三个真实接入点，A 有零个。**
MCP 已 `register`（`client.py:599`）、Skills 已按 `ToolPermissionPolicy` 鉴权（`skill.py:294`）、
`execution_loop` 已按 `.success/.error` 契约接（`execution_loop.py:556`）。
**选 B 是顺着已有的接线方向；选 A 要拆掉这三处。**

**理由 4：但 C 的"编排层"不能空设——它必须承载 A 独有的能力。**
A 独有的只有一件事：**把 `registry` 的目录条目与 `adapters` 的可执行函数连接起来**。
C′ 把它变成 `ToolRegistry` 的一个**注册适配器**（catalog adapter）：
读 `TOOL_DEFS` → 解析 `fn` → 构造 `Tool` → 注册。解析失败即 `ToolValidationError`（fail-loud）。
**这样"编排"就是真实职责，不是空壳。**

**理由 5：CLI 旁路必须收编，否则统一入口不成立。**
`_dispatch_tool` 当前直接调 `adapters`，绕过一切治理。C′ 要求它改为
"构造 `ToolRegistry` → 调 `ToolExecutor.execute`"。

### 5.3 为什么不选纯 A / 纯 B

| | A | B | C′ |
|---|---|---|---|
| 可执行工具数 | 6/23 | 取决于注册 | 取决于注册 |
| 权限模型 | 硬编码 4 项 | 白名单（默认全拒） | 白名单 |
| 契约承载 A-1~B-1 | ❌ | ✅ | ✅ |
| `adapters` 接入路径 | 原生 | **丢失** | 保留（注册适配器） |
| 已有接线（MCP/Skill/Loop） | 需拆 | 保留 | 保留 |
| 需要第三套逻辑 | 是（重写） | 否 | **否**（若编排只是注册适配器） |

**C′ 唯一需要警惕的**：若把 `executor.py` 的"查权限 + 查 schema"逻辑原样搬到编排层，
就有两处校验。**必须规定：编排层只做"目录→Tool 的翻译"，不做任何校验。**
这一条写进 §7 的验收标准。

---

## 6. 目标架构图

```
┌─────────────────────────────────────────────────────────────────────┐
│  目录层（保留，只读）                                                 │
│  plugins/tools/registry.py — 39 条 TOOL_DEFS                        │
│    · 职责降为"工具目录/清单"（面向 CLI list/show 与文档）              │
│    · 不再是执行入口                                                   │
└──────────────────────────────┬──────────────────────────────────────┘
                               │ CatalogAdapter（新增，约 40 行）
                               │ 读 TOOL_DEFS → 解析 fn → 构造 Tool
                               │ 解析失败 → ToolValidationError（fail-loud）
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│  契约 + 注册 + 执行核心（唯一核心）                                   │
│  plugins/tools/tool.py                                              │
│    Tool                领域模型（input/output schema + handler）      │
│    ToolRegistry        register/unregister/get/list/validate         │
│    ToolPermissionPolicy 默认全拒的白名单                              │
│    ToolExecutor        Lookup→Enabled→Permission→Schema→Handler      │
│                        → ToolResult                                  │
└──────────────┬──────────────────────────────┬───────────────────────┘
               │                              │
               │ 适配器层（保留）              │ 未来增强（§9）
               ▼                              ▼
┌──────────────────────────────┐   ┌──────────────────────────────────┐
│ plugins/tools/adapters.py    │   │ 工具执行管线（B-1 目标形态）       │
│  纯函数 fn(root,pid,params)  │   │  参数无损快照 → 定义快照复核 →     │
│  无权限/无 schema（由核心管） │   │  取消态二分 → post-execute →      │
│  通过 CatalogAdapter 注册     │   │  输出 schema 强制（A-1）          │
└──────────────────────────────┘   └──────────────────────────────────┘
               ▲
               │ 统一调用入口
    ┌──────────┴──────────┬────────────────┬──────────────────┐
    │                     │                │                  │
┌───┴────┐        ┌───────┴──────┐  ┌──────┴──────┐   ┌───────┴──────┐
│ CLI    │        │ AgentExecution│  │ MCP         │   │ Skills       │
│ tool   │        │ Loop          │  │ register    │   │ check_tool_  │
│ run    │        │ (装配         │  │ (已就位)     │   │ access(已就位)│
│ (改造) │        │  ToolExecutor)│  │             │   │              │
└────────┘        └───────────────┘  └─────────────┘   └──────────────┘

    ❌ 退役：plugins/tools/executor.py
        · execute_tool() 删除
        · _resolve_fn() 逻辑迁入 CatalogAdapter
        · SENSITIVE_TOOLS / _check_schema 删除（由核心承担）
```

---

## 7. 迁移步骤

> 每一步都可独立回滚；**未获得授权前不执行**。

### S0：前置冻结（0 代码）
1. 写 ADR 记录本次决策（C′）。
2. 冻结 `executor.py`（标记 deprecated，不删、不改）。
3. 全量快照当前 `factory tool run` 的输出行为作为回归基线（见 §8）。

### S1：测试先行（先建安全网）
1. 为 `ToolExecutor` 补契约测试（当前 **0 覆盖**）：Lookup / disabled / permission denied / schema 失败 / handler 异常 / 成功。
2. 为 `registry.py` 的 39 条元数据做**可解析性快照测试**：断言"6 条可解析、17 条不可解析"的现状，
   作为迁移前后的对照基线。

### S2：引入 CatalogAdapter（不删旧）
1. 新增 `CatalogAdapter`：`TOOL_DEFS` → `Tool` 列表。
2. **解析失败必须 fail-loud**（抛 `ToolValidationError` 并带 `tool_id`），不得静默跳过。
3. 为 6 条可解析项建 `Tool`，注册进 `ToolRegistry`，断言其 `handler` 与原 `_resolve_fn` 结果一致。

### S3：CLI 收编
1. `_dispatch_tool` 的 `run` 分支改为：构造 `ToolRegistry`（含 CatalogAdapter 结果）→ `ToolExecutor.execute`。
2. 保留原 `adapters` 直调作为 `--legacy` 开关（**一次性回退手段**），并输出 deprecation 提示。
3. 回归：改造前后对同一 `tool_id + params` 的输出必须一致（6 条内）。

### S4：装配 `AgentExecutionLoop`
1. 在构造 `AgentExecutionLoop` 的地方传入真实 `ToolExecutor`（当前 0 构造点，需新增接线）。
2. 验证 `_run_tool_action` 从"`tool executor not configured`"变为真实执行。

### S5：退役 `executor.py`
1. 确认 S1 基线测试、S3 的 `--legacy` 已无调用后，删除 `execute_tool`。
2. **保留 `_resolve_fn` 的**解析规则**（作为文档/S2 的 CatalogAdapter），删除其实现。**

### S6：不可解析的 17 条工具定性
- 逐条判定：改为真实可执行（补 adapter）、标记 `planned` 降级、或明确标注"由 CLI 子命令提供，非 Tool"。
- **不得**在 `ToolRegistry` 里注册一个必然失败的 `Tool`。

---

## 8. 回归测试要求

| # | 要求 | 为什么 |
|---|---|---|
| R1 | 迁移前后 `factory tool list` / `show` 输出**逐字节一致** | 目录层行为不得变 |
| R2 | 6 条可解析工具的 `factory tool run` **输出一致**（迁移前 vs S3 后） | CLI 收编的最大风险点 |
| R3 | 17 条不可解析工具迁移后**行为明确**：要么可执行，要么报明确错误（不得静默成功） | 防止"看起来统一了，实际更糟" |
| R4 | `ToolExecutor` 六条路径全覆盖（lookup/disabled/permission/schema/handler异常/成功） | 当前 0 覆盖 |
| R5 | 权限回归：`ToolPermissionPolicy` 默认全拒；`allow_all=False` 时白名单外 agent 必须被拒 | 安全默认值不得被迁移破坏 |
| R6 | MCP 注册回归：`MCPToolRegistry.register` 后工具出现在 `ToolRegistry` 且可被 `ToolExecutor` 执行 | 现有真实接入点不能被破坏 |
| R7 | Skills 权限链回归：环 1/2/3 分别拒绝的场景 | `check_tool_access` 依赖 `ToolRegistry` |
| R8 | **反重复校验**：编排层（CatalogAdapter）不得再做权限或 schema 校验（用代码审查 + 单测断言"越权调用会走到核心层"） | 防 C′ 退化成两套校验 |
| R9 | 现有 57 个 `scripts/test_*.py`（约 1,218 用例）全绿 | 不引入回归 |

---

## 9. 对 A-1 至 B-3 实施顺序的影响

原报告 §12 的实施顺序是：A-1 → A-3 → A-2 → B-1 → B-2 → B-3。
**本次决策使顺序必须调整。**

| 能力 | 原顺序 | 新顺序 | 影响说明 |
|---|---|---|---|
| **A-1 强制 JSON Schema 子集** | 1 | **1（不变）** | 可独立实施，落在 `validate_against_schema` 的替换上。**不阻塞** |
| **A-3 无损快照** | 2 | **2（不变）** | 落在 `ToolResult` 边界，与执行核心归属无关 |
| **A-2 错误分类表** | 3 | **3（不变）** | 但要**落到 `ToolResult` 而非 `dict`** —— 依赖 C′ 的契约（`tool.py:120`），不能落到 `executor.py` 的 `{"ok":False}` |
| **B-2 守卫层** | 5 | **4（提前）** | `ToolGuard` 只需 `ToolExecution` 对象。在 C′ 下 `ToolExecutor` 已是唯一核心，守卫有明确挂载点；若按原顺序放在 B-1 之后，会先无谓等待 |
| **B-1 执行管线四属性** | 4 | **5（推后到 S5 之后）** | **最大影响**：B-1 的"定义快照复核"依赖"注册表 → 定义"的单一来源。**C′ 未落地前，`ToolRegistry` 与 `TOOL_DEFS` 是两份事实，复核无从定义** |
| **B-3 审批四值** | 6 | **6（不变）** | 扩展现有审批契约，与执行核心解耦 |

### 9.1 新的实施顺序

```
阶段 0（本次）     决策 C′  ← 已完成
S1-S4              测试安全网 → CatalogAdapter → CLI 收编 → Loop 装配
并行可做           A-1（schema 子集） / A-3（无损快照）  ← 与 S1-S4 无依赖
S5                 退役 executor.py
之后               A-2（错误分类，落 ToolResult）
                   B-2（守卫层）
                   B-1（执行管线四属性）  ← 必须在 S5 之后
                   B-3（审批四值）
```

### 9.2 关键结论

> **B-1 的正确前置不是"讨论"，而是"执行核心收敛已完成"。**
> 原报告把 B-1 排在第 6 位（因"需先收敛"），本次决策把收敛路径具体化为 S1–S5。
> **B-1 只有在 `ToolRegistry` 成为唯一工具事实源之后才有意义**——
> 否则"dispatch 时复核定义"无法判断"定义是否被替换"，因为存在两个定义来源。

---

## 10. 决策摘要（一句话）

> **统一到 `tool.py`（B 的内核），保留 `registry.py`/`adapters.py` 作为目录与适配器叶，
> 由 `ToolRegistry` 的 CatalogAdapter 承担 `executor.py` 独有的"字符串解析"职责（C 的形态），
> `executor.py` 退役。**
>
> 依据不是模块命名，而是三条实测：① `executor.py` 全仓零调用；② 其解析器只能执行 23 条已实现工具的 6 条；
> ③ `tool.py` 的对象契约是前者的严格超集，且 MCP / Skills / AgentLoop 三处已按它接线。

---

## 附录 A：取证方法与负证据

**方法**：全仓 `grep -rn --include=*.py`（排除 `build/`、`.git/`、`__pycache__`），
关键结论用 `.venv/bin/python` 实际执行验证，而非静态推断。

**负证据清单**：

```
execute_tool 调用方               → 0（仅 src 与 build 各 1 处定义）
ToolExecutor( 构造点              → 0
tool_executor= 关键字传参          → 0
AgentExecutionLoop( 构造点         → 0
scripts/ 中 ToolExecutor 引用      → 0
scripts/ 中 execute_tool 引用      → 0
scripts/ 中 AgentExecutionLoop 引用 → 0
Plugin Kernel 涉及工具执行          → 0（仅 PLUGIN_TYPES 含 "tool" 标签）
mcp_session_manager 用 ToolRegistry → 0
```

**非静态证据（实跑）**：用 `.venv/bin/python` 导入真实 `executor._resolve_fn`，
对 39 条 `TOOL_DEFS` 逐条解析 → `OK=6 / FAIL=17`（23 条 implemented 中）。

**测试规模**：`scripts/` 下 57 个 `test_*.py`，约 1,218 个用例（`grep -c '^def test_'`）。

## 附录 B：本轮未做的事

- 未修改任何代码、配置、数据库；未访问 `~/.factory`；未提交 Git。
- 未实施任何迁移步骤（S0–S6 全部为建议）。
- 未改动他人未提交的工作区修改（`plugins/tools/tool.py` 等有 lint 重构，本报告基于其当前磁盘内容）。
- **未运行完整测试套件**——R1–R9 是回归要求，不是已执行结果。

## 附录 C：需要人工确认的两个判断

1. **17 条不可解析工具的归属**：它们在 `registry.py` 里标 `implemented`，但 `fn` 不可执行。
   这部分到底是"CLI 子命令的别名"还是"待补的 adapter"，**需要产品侧确认**（§7 S6）。
   本决策不预设答案，只要求"不得注册必然失败的 Tool"。
2. **`--legacy` 开关的保留期限**：S3 引入的一次性回退手段应有明确移除时点，否则会长期存在第二条路径。
