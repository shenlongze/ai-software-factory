# AI Factory OS × DeepSeek Harness 源码复用分析

> 日期：2026-11-29
> 性质：**研究 / 审计任务**。未修改业务代码、配置、数据库；未访问 `~/.factory`；未提交 Git；未做架构迁移。
> AI Factory OS 基线：`main` @ `955b2384`（2026-11-25），版本 **1.4.0**
> DeepSeek Harness 基线：`master` @ `841f76d3c51966375ebed9b25512ebce4ac02079`（2026-11-28），release `dsh-v0.2.3-alpha.3`
> 前置报告：`docs/audit/DEEPSEEK_HARNESS_SOURCE_REUSE_INVENTORY.md`（同一 DSH commit 的源码盘点，本报告在其基础上补 AI Factory OS 侧基线与双向映射）

---

## 0. 结论摘要

**核心判断：值得引入的是"四类执行安全属性"，不是任何一整个子系统。**

DSH 与 AI Factory OS 的语言、运行时、架构范式三重不同（TypeScript/Node 插件树 ↔ Python 分层模块），
**字节级复用 ≈ 0**。可迁移的是**契约、状态机、失败分类、顺序不变量**——这些是语言中立的。

**最值得引入的前五项**（详见 §11、§12）：

| # | 能力 | DSH 源码 | AI Factory OS 现状 | 价值 |
|---|---|---|---|---|
| 1 | 强制 JSON Schema 子集（fail-closed） | `packages/core/tools/src/json-schema.ts:385,654` | `tool.py:187` 仅校验 object/required/property 类型，**无** items/enum/oneOf/additionalProperties | 最高，成本最低 |
| 2 | 工具执行管线四属性（快照/复核/取消二分/输出校验） | `pipeline.ts:87,261,375,425` | `tool.py:335` 有链但**缺四样** | 最高 |
| 3 | 工具调用守卫（只可拒绝，不可授权） | `contracts.ts:426` | `executor.py:77` 仅 `confirm` 布尔 | 高 |
| 4 | 审批四值语义（含 unavailable 降级 deny） | `user-approval/src/types.ts:32` | `context.confirm=True/False` 二值 | 高 |
| 5 | 批调度顺序不变量（并行体/模型序提交） | `batch.ts:54,117` | 无批调度概念 | 中高 |

**暂不建议引入**：Cordis 框架本体、原生沙箱桥（BSD-3 + 原生构建）、前端/桌面、PTC（需 JS 运行时）、
ACP 全套、Claude Agent SDK 子代理（非标准许可）、MCP 全套栈（AI Factory OS 已有更完整实现）。

**许可证结论**：DSH 主仓 MIT（420+ 明细包全部 MIT），但 `native/system` 5 包为 **BSD-3-Clause**、
`libreoffice-kit` 为 **MPL-2.0**、`@anthropic-ai/claude-agent-sdk` 为**非标准许可**。
本报告推荐的 5 项**全部落在 `packages/core/` 与 `packages/interaction/`（纯 MIT，DSH 自有）**，
不触碰 BSD/MPL/非标准许可组件。**推荐范围内无商业分发阻塞项。**

---

## 1. 双方版本、Commit 和许可证事实

### 1.1 AI Factory OS 侧（实测）

| 项 | 值 | 取证 |
|---|---|---|
| 分支 | `main` | `git branch --show-current` |
| HEAD | `955b238420c81bce46d36e9561f4c5e5e4957845` | `git rev-parse HEAD` |
| HEAD 时间/信息 | 2026-11-25 03:33:07 +0800 · `fix(foundation): F-3 卸载进程误判修复与测试环境安全保护` | `git log -1` |
| 版本 | `1.4.0`（`CHANGELOG` 最新 `[v1.4.0] — 2026-11-22`） | `pyproject.toml` / `CHANGELOG.md` |
| 工作区 | **252 modified + 97 untracked，0 staged** | `git status --porcelain` |
| 语言/规模 | Python，约 **94,700 行**（`services` 71,927 / `infrastructure` 20,422 / `plugins` 7,588 / `contracts` 2,229 / `bootstrap` 2,194 / `core` 389） | 逐目录 `cat | wc -l` |
| 主许可证 | MIT | `LICENSE` |

**关于工作区状态（依任务 §八 要求"只读记录并绕开"）**：

- 未提交修改集中在 `services/execution/kernel/*`、`plugins/tools/{tool,discovery}.py`、
  `infrastructure/process/*`。抽样 `git diff src/ai_factory_os/plugins/tools/tool.py` 确认为
  **lint 重构性质**（`typing.Callable` → `collections.abc.Callable`、去掉冗余字符串化注解、
  `__all__` 补 `ToolExecutor`），**不改变本次分析涉及的任何能力语义**。
- 未跟踪新文件（他人进行中工作）：`contracts/{actions,envfacts,release}/`、
  `infrastructure/llm/providers/{adapters/direct.py,capability_contract.py,capability_verification.py,discovery.py,management.py}`、
  `services/execution/agent_selector.py`、`services/foundation/release_manifest.py`、
  `services/organization/project_detail.py`、`services/validation/markdown_links.py`。
- **本报告对以上文件只读；所有结论均基于已存在且已跟踪的代码，不依赖上述未跟踪实现。**
  本报告**不新增任何业务代码**，因此不存在覆盖风险。

### 1.2 DeepSeek Harness 侧（实测）

| 项 | 值 |
|---|---|
| 仓库 | `deepseek-ai/deepseek-harness`，默认分支 `master` |
| HEAD | `841f76d3c51966375ebed9b25512ebce4ac02079`（2026-11-28T11:40:37Z） |
| 最新 release | `dsh-v0.2.3-alpha.3`（2026-11-28）；前两个均为 `-alpha.N` |
| 规模 | 8,486 个 `.ts/.tsx`；419 个 `packages/*/*` 子包；`packages/` 源码 **650,916 行**（不含测试） |
| 主许可 | MIT（`Copyright (c) 2026 DeepSeek`） |
| 源码获取 | codeload tarball（`git clone` 在本机 443 超时不可达；**解包无 `.git`，无逐文件 blame**） |

⚠️ **契约稳定性**：三个 release 全为 `-alpha`，且 `vendor/README.md` 记录 18 处本地补丁
（P2 fiber 生命周期加固、P7 配置访问、P8 volatile 配置均为"绕开上游缺陷"）。
**引用其 API 时必须标为快照，不可当作冻结契约。**

### 1.3 许可证分层事实（逐文件核对，非读 notices 概述）

| 层级 | 许可证 | 是否在本次推荐范围 |
|---|---|---|
| `packages/core/**`、`packages/interaction/**`（**本报告全部推荐项的来源**） | MIT（DSH 自有） | ✅ 是 |
| `vendor/*` Cordis 生态 17 包 | MIT，**上游署名 `Copyright (c) 2021-present Shigma`**（`http` 为 2020-present） | ❌ 未推荐任何 vendor 代码 |
| `native/system` 5 包 | **BSD-3-Clause** | ❌ 明确排除 |
| `@deepseek-ai/libreoffice-kit` | **MPL-2.0**（文件级 copyleft） | ❌ 明确排除 |
| `@anthropic-ai/claude-agent-sdk` + 8 平台包 | **`SEE LICENSE IN README.md`**（非 OSS） | ❌ 明确排除 |
| `tar`（BlueOak-1.0.0）、`dompurify`（MPL-2.0 OR Apache-2.0）等传递依赖 | 见前置报告 §9 | 不在推荐范围 |

**关键提醒**：`vendor/*` 源码文件内**无上游署名**（`grep -rl Shigma vendor --include=*.ts` = 0 命中），
署名仅存于各包 `LICENSE`。**若将来移植任何 vendor 代码，必须连同该 `LICENSE` 一起带走**，
否则违反 MIT 的 "shall be included in all copies" 条款。

### 1.4 传递依赖闭包（诚实标注：未完成）

`pnpm-lock.yaml`（38,690 行，约 2,931 包实例）**不含 license 字段**，因此传递闭包许可证
**无法从仓库静态确定**。本报告推荐项**不依赖任何第三方 npm 运行时**（见 §6 每行"技术依赖"），
故**推荐范围不因该未知项而阻塞**；但若将来扩展到引入 npm 依赖，必须先跑
`pnpm install --frozen-lockfile && pnpm licenses list`。此状态标注为 **UNRESOLVED**，不当作"干净"。

---

## 2. AI Factory OS 现有能力基线

**方法**：先 `find`/`ls` 做目录普查，再按后缀过滤 grep（`--include=*.py`，排除 `__pycache__`），
缺失类结论均附**负证据**（列明搜索位置与命中数）。

### 2.1 总体结构

```
src/ai_factory_os/
  core/            389 行   events（SHA-256 链式哈希事实源）/ scheduler
  contracts/     2,229 行   17 个域契约（identity/scheduling/work/execution/governance/...）
  infrastructure/20,422 行  config/context/events/git/llm/locking/messaging/plugins/process/retrieval/sandbox/storage
  plugins/       7,588 行   agents(4,490)/tools(1,250)/mcp(673)/skills(630)/factories(529)
  services/     71,927 行   execution(24,436)/organization(13,716)/work(12,533)/conversation/learning/
                            foundation/governance/validation/metrics/operations/delivery/resource
  bootstrap/     2,194 行
```

### 2.2 Core 九大职责落地情况（实测）

| 职责 | 命中文件数 | 主要落点 |
|---|---|---|
| Identity | 21 | `contracts/identity`、`services/organization` |
| Intent | 10 | `contracts/work`、`services/work/product` |
| Resolution | 15 | `infrastructure/plugins/kernel.py`（PluginResolver） |
| Scheduling | 8 | `contracts/scheduling`、`core/scheduler`、`bootstrap/scheduler_pump.py` |
| Execution | 160 | `services/execution/**`（最大子系统 24,436 行） |
| Verification | 29 | `services/validation/{verification,verification_service,verification_store}.py` |
| Evidence | 69 | `services/validation/evidence_store.py`、`services/organization/artifact_lifecycle.py` |
| Governance | 39 | `services/governance/{audit,gates,rules,service,store}.py`（审计事件 `EVENT_TYPES` **实测 37 条**；源码注释写作"33 个"，与实测不符，以代码为准） |
| Observation | 11 | `services/metrics/{collectors,control_tower,store}.py` |

### 2.3 任务点名的各子系统（逐项实测）

| 子系统 | 实现状况 | 证据 |
|---|---|---|
| **Plugin Kernel** | ✅ 存在，**注册表 + 状态机形态**（非进程内装载） | `infrastructure/plugins/kernel.py`（820 行）：`register_plugin:489`、`unregister_plugin:531`、`plugin_status:621`、`plugin_health:662`、`execute_plugin:762`、`resolve_plugin:790`；状态 `DISCOVERED→REGISTERED→ENABLED→DISABLED→RETIRED`（`:37`）+ 审计 |
| **动态加载** | ⚠️ **弱**：无 `entry_points` 加载、无 `spec_from_file_location`（0 命中）；`importlib.import_module` 为**按字符串名导入模块内函数** | `plugins/tools/executor.py:_resolve_fn:26`；负证据：`spec_from_file_location` 0 文件、`importlib.metadata.entry_points` 加载器 0 处 |
| **Agent** | ✅ 存在 | `services/execution/kernel/execution_loop.py:259 class AgentExecutionLoop`；`plugins/agents/`（4,490 行） |
| **Agent 循环形态** | ⚠️ Reason-Act-Observe 存在，但**Action 为 Mock** | `execution_loop.py:5` 明写 `MockActionExecutor — 动作边界, 为 Tool/MCP 预留` |
| **Skill** | ✅ 存在 | `services/organization/capabilities.py:199 class Skill`；`plugins/skills/loader.py`（SkillRegistry → AgentExecutionLoop） |
| **MCP** | ✅ 存在且较完整（stdio 真实 + session manager） | `plugins/mcp/client.py:118 class MCPClient(Protocol)`；`infrastructure/plugins/mcp_session_manager.py`（549 行，`invoke_tool:383`、真实 `tools/list`） |
| **Service** | ✅ 存在 | `services/*` 12 个子系统 |
| **Tool Registry** | ✅ **两套**：静态元数据 + 类体系 | `plugins/tools/registry.py`（39 条 `TOOL_DEFS`）；`plugins/tools/tool.py:225 class ToolRegistry` |
| **Tool 执行链** | ✅ **两套** | ① `executor.py:63 execute_tool()`（Registry→Permission→Schema→Execute）② `tool.py:335 ToolExecutor.execute()`（Lookup→Enabled→Permission→Schema→Handler） |
| **Provider / Model Adapter** | ✅ 存在 | `infrastructure/llm/gateway.py`、`providers/{provider.py,streaming.py,control_plane.py,adapters/}` |
| **流式输出** | ✅ **有真流式** | `providers/streaming.py:1` 注释明写"真·流式 SSE 直连"；`provider.py:64 def stream()`；`adapters/hermes.py:86` 为"假流式"（源码自述） |
| **API Gateway** | ⚠️ 有但语义不是"网关" | `services/execution/external/gateway.py`（外部执行网关）、`infrastructure/llm/gateway.py`（LLM 网关）。**注意**：按 ADR-0038，Web/API 层已退役，CLI 是唯一入口面 |
| **Security** | ⚠️ 分散，无独立 Security 层 | `infrastructure/process/command_guard.py`（命令级黑名单）、`services/governance/`（审计 + 门禁）、`services/validation/check_policy.py`；**无** `security` 目录（`find -iname '*security*'` = 0 命中） |
| **Session** | ✅ 存在 | `services/execution/kernel/runtime_session.py` |
| **TaskNode** | ✅ 契约层 | `contracts/work/__init__.py:74 class TaskNode` |
| **NodeRun** | ✅ 执行事实层，**与 TaskNode 分离** | `services/execution/node_runtime.py:3,6,13`（`NODERUN_STATES:30`、`NODERUN_TRANSITIONS:34`、`get_node_run`、`node_run_id`）；`services/organization/artifact_lifecycle.py:171` 挂 `node_run_id` |
| **Execution** | ✅ 最大子系统 | `services/execution/` 24,436 行 |
| **Verification** | ✅ 存在 | `services/validation/{verification,verification_service,verification_store,acceptance}.py` |
| **Evidence** | ✅ 存在 | `services/validation/evidence_store.py`（69 文件命中 Evidence） |
| **Governance** | ✅ 存在，含 37 类审计事件 + 哈希链 | `services/governance/audit/audit_event.py:28 EVENT_TYPES`、`audit_chain.py`、`audit_integrity.py` |
| **Sandbox** | ⚠️ **两套但都不是内核级隔离** | ① `kernel/sandbox.py`（248 行）＝**git 副本工作区**（在哪跑）② `process/command_guard.py`（116 行）＝**命令级黑名单**（能不能跑），源码自述"不是操作系统级隔离（seatbelt/docker 为后续工程）" |
| **进程管理** | ✅ 存在（1,631 行） | `infrastructure/process/{manager:577,cli:246,watchdog:127,health:159,state:100,command_guard:116}.py` |
| **插件生命周期** | ⚠️ 状态机 + 审计，**非进程内 effect 回卷** | `kernel.py:43-47` 状态转换表；卸载 = `unregister_plugin`（落 RETIRED） |

**隔离技术负证据**（`grep -rl --include=*.py`）：
`landlock`=0、`unshare`=0、`nsenter`=0、`chroot`=0、`setuid`=0；
`bwrap` 仅 1 处（`foundation/uninstall.py:692` 注释里识别 argv[0]）；`seatbelt` 仅 1 处（`command_guard.py:15` 注释"为后续工程"）。
→ **内核级隔离确实不存在，且源码自己承认。**

### 2.4 基线小结

AI Factory OS 的**强项**在治理侧：哈希链事件事实源、37 类审计事件、TaskNode/NodeRun 分离、
Verification/Evidence 双域、状态机化 Plugin Kernel。
**弱项**在"执行安全属性"侧：工具 schema 强制力弱、审批是二值布尔、无批调度、
无内核级沙箱、插件无法进程内动态装载。

---

## 3. DeepSeek Harness 技术架构

### 3.1 范式（源码依据）

**"一切都是插件"**，无特权内核。`docs/architecture.md:5-11`：
> "plugins contribute services, typed events, and reversible effects to a shared context.
> Every part of the product is a plugin, including the model adapter, the tool registry,
> the session log, and the agent loop itself… There is no privileged core to patch."

### 3.2 分层

```
vendor/            Cordis 框架层（17 包，46,828 行）— 上下文/服务/事件/Fiber 生命周期
packages/core/     内核（10 包，15,801 行）
                    tools/（14 文件：pipeline 876 / json-schema 656 / contracts 434 / batch 285 / index 568）
                    agent-loop/（agent 726 / inbox 318 / assistant-stream 141）
                    session/（index 1,221 / surface 777 / known-event-types 93 / repair 211）
                    agent/ system-prompt/ scope/ tool-registry-{native,ptc}/
packages/llm/      适配层（9 包，16,336 行）llm/index 1,217、assistant-stream 533、retry-policy 202
packages/session/  持久化与投影（23 包，23,478 行）格式 v0→v4 迁移器、jsonl/sqlite 双后端
packages/sandbox/  沙箱（4 包，4,007 行）bwrap / Landlock / Seatbelt / Windows ACL
packages/subprocess/ 进程（3 包，6,941 行）systemd user scope / Windows Job / PTY
packages/mcp/      MCP（4 包，5,285 行）client 10,715 行 + manager + resources + account
packages/acp/      ACP（1,786 行）JSON-RPC stdio
packages/subagent/ 子代理（9 包，10,475 行）spawn/fork/acp/claude-code/codex/dsh-sdk
packages/bundle/   产品装配（6 包）base/headless/web-app/sdk-app/sdk-minimal/acp-app
packages/client/   前端（80 包，197,055 行，不引入）
```

### 3.3 与 AI Factory OS 的结构性差异

| 维度 | DSH | AI Factory OS |
|---|---|---|
| 语言/运行时 | TypeScript / Node ≥24 + pnpm | Python 3 |
| 架构范式 | 插件树 + 服务注入 + 事件瀑布，**无内核** | 分层模块 + Kernel 治理核心 |
| 事实源 | SessionEvent 追加日志（**无哈希链**） | **SHA-256 链式哈希**（`core/events/append.py`） |
| 插件加载 | Loader 动态装载 / HMR / effect 回卷 | 注册表 + 状态机 + 审计（无进程内装载） |
| 工具执行 | 五阶段管线 + 批调度 | 两套链，无批调度 |
| 沙箱 | 内核级（bwrap/Landlock/Seatbelt） | git 副本 + 命令黑名单 |
| 流式 | `AsyncIterable<StreamChunk>` + 无损压缩回放 | 同步 `Iterator` SSE（无回放） |

---

## 4. 重点模块源码位置和调用链

### 4.1 工具执行管线（DSH）

```
ReactLoopAgent.step()                                packages/core/agent-loop/src/agent.ts:571
  └─ ctx.tools.execute({calls, signal, agent, log, ...})
       └─ executeToolBatch(input, pipeline)          packages/core/tools/src/batch.ts:54
            ├─ planned = calls.map(parseArguments)                    batch.ts:62-72
            ├─ pipeline.executionMode(exec) → parallel|exclusive      pipeline.ts:169
            ├─ runGroup(...)                                          batch.ts:117
            │    ├─ settlement.start() → session.append('tool/call')  batch.ts:243
            │    ├─ pipeline.prepare(exec)                            pipeline.ts:261
            │    │    ├─ createExecution: snapshot + deepFreeze(args) pipeline.ts:181-232
            │    │    ├─ ctx.waterfall('tools/pre-execute')           pipeline.ts:270
            │    │    ├─ ask → ApprovalService.request()              pipeline.ts:522
            │    │    └─ ctx.tools.checkGuards(exec)                  pipeline.ts:284
            │    ├─ pipeline.dispatch(exec)                           pipeline.ts:375
            │    │    ├─ ctx.waterfall('tools/execute') → 包装器链     pipeline.ts:379
            │    │    ├─ fuseToolSignals(caller, wrapper)             pipeline.ts:815
            │    │    ├─ tool.execute(args, exec)                     pipeline.ts:349
            │    │    └─ createSuccessResult → 校验 output.schema     pipeline.ts:625
            │    └─ pipeline.complete(exec, outcome)                  pipeline.ts:425
            │         ├─ ctx.waterfall('tools/post-execute')          pipeline.ts:576
            │         └─ finish → materialize + emit('tools/result')  pipeline.ts:463
            └─ settlement.commit() → session.append('tool/result')    batch.ts:252
```

**七个关键机制**（均有行号）：

1. **参数策略前一次无损快照并冻结**（`pipeline.ts:228-232`）：`snapshotJsonValue` 返回 `undefined` 即拒绝；
   杜绝"审计记录的参数"与"工具实际收到的参数"不一致。
2. **定义快照 + dispatch 前复核**（`pipeline.ts:129-133`）：prepare 抓到 `ToolDefinition`，
   dispatch 时若解析到**另一个**定义 → `UNKNOWN_TOOL`。**防 TOCTOU 换实现**。
3. **取消态二分**（`contracts.ts:279-282`）：`ABORTED`（体已启动）与 `ABORTED_BEFORE_DISPATCH`（未启动）
   是两个 code；取消**不放弃**已启动 promise，等其静默再翻态（`pipeline.ts:326-328,351-353`）。
4. **信号 fuse 而非嵌套**（`pipeline.ts:815-842`）：包装器可换 `exec.signal`，执行器与原始信号 fuse
   成新 controller，`finally` 中 `dispose()` 摘监听器，**防长生命周期 signal 监听器泄漏**。
5. **失败三分类**：`ToolNotFoundError`(UNKNOWN_TOOL) / `ToolCompositionError`(INVALID_TOOL_COMPOSITION) /
   `ToolOutputError`(INVALID_TOOL_OUTPUT)，全部 `extends HarnessError` 带 `{name, code}`，
   使**重试/沙箱/回放可路由**而非字符串匹配。
6. **审批降级为 deny**（`pipeline.ts:510-563`）：`ask` 在**无审批服务**时→deny；**无 agent** 时→deny。
7. **守卫只可拒绝不可授权**（`contracts.ts:426`）：`ToolGuard` 返回类型**没有 allow**，
   故监听器顺序无法把拒绝翻回许可。

### 4.2 批调度（DSH `batch.ts`）

- 独占调用构成**屏障**；并行调用进**有界滚动池**（默认 10，`batch.ts:24`）。
- **分发可重叠，策略/结果/上下文按模型序提交**（`commitReady` 只推进连续槽位，`batch.ts:139-150`）。
- 后续调用**启动前重新分类**（`batch.ts:191-192`）。
- 中止时对未启动调用**合成错误结果**（`skip`，`batch.ts:271-280`），保证回放日志完整。
- 内部失败**先 drain 再抛**带 `partial` 的 `ToolBatchExecutionError`（`batch.ts:94`）。

### 4.3 Cordis 生命周期（仅参考）

- 状态机 `PENDING→LOADING→ACTIVE→UNLOADING→DISPOSED/FAILED`（`fiber.ts:214-244`）。
- **epoch 失效**：`epoch = revision + 每个注入服务的 uid`，变化即重载（`fiber.ts:640-668`），约 20 行。
- **卸载先等依赖者离场**（`fiber.ts:734-740`）。
- **effect 逆序回卷**（`fiber.ts:452-460`）：插件回调返回的 disposer 统一收集、卸载时逆序执行。

### 4.4 审批与预设（DSH）

- `ApprovalOutcome = 'allowed-once' | 'rejected' | 'cancelled' | 'unavailable'`（`user-approval/src/types.ts:32`），
  注释明确 "Callers fail closed on `unavailable`"（`:30`）。
- `ApprovalService.request()`：`user-approval/src/index.ts:243`；内部 `decide()`：`:294`。
- 权限预设把 **`sandboxMode` 与 `approvalPolicy` 两个独立旋钮**命名组合
  （`packages/bundle/base/cordis.patch.yml` 的 `permission` 行：read-only→(read-only,ask)、
  workspace-write→(workspace-write,ask)、danger-full-access→(danger-full-access,never)）。

### 4.5 超时与重复调用守卫（DSH）

- 超时不是工具内参数，而是 `tools/execute` **包装器**：`ctx.on('tools/execute', async (exec, next) => ...)`
  （`guard/timeout-policy/src/index.ts:56`），用 `deadline(exec.signal, timeoutMs, TOOL_TIMEOUT)`（`:61`），
  并以 `timeoutOf(d.signal, TOOL_TIMEOUT)` **作用域化判定**（`:73`），
  避免把外层 deadline 误判为自己超时。
- 重复调用检测为**建议式**（只在 post-execute 附加上下文，不否决）：`guard/repeat-tool-reminder/src/index.ts`。

---

## 5. 双方能力映射表

分类：**AI**=ALREADY_IMPLEMENTED · **PI**=PARTIALLY_IMPLEMENTED · **MI**=MISSING ·
**DI**=DIFFERENT_IMPLEMENTATION · **NA**=NOT_APPLICABLE

| # | 能力 | DSH 实现（证据） | AI Factory OS 现状（证据） | 分类 | 判断 |
|---|---|---|---|---|---|
| 1 | 事实源 / 事件日志 | SessionEvent 追加日志，**无哈希链**（`core/session/src/index.ts:291`） | **SHA-256 链式哈希**（`core/events/append.py`） | **DI** | **AIF 更强**，不引入 |
| 2 | 事件词表 fail-closed | 65 类，未知类型拒绝解释（`known-event-types.ts:8-20`） | 37 类审计事件登记式（`audit_event.py:28`），无读侧未知类型策略 | **PI** | DSH 的**读侧策略**值得借鉴（仅设计） |
| 3 | Plugin Kernel | Cordis 插件树 + Fiber（`fiber.ts`） | 注册表 + 状态机 + 审计（`kernel.py:37,489,531`） | **DI** | 形态不同，语义等价；**AIF 的审计更贴合治理**，不替换 |
| 4 | 插件动态加载/卸载 | Loader 动态装载 + HMR + effect 回卷 | 无进程内装载（`spec_from_file_location`=0） | **MI** | 真实缺口，但引入 Cordis 会破坏分层 → **只参考 effect 回卷思想** |
| 5 | 服务注入 / 依赖隔离 | `ctx.xxx` Proxy 注入（`reflect.ts:196-258`） | 显式参数/工厂注入 | **DI** | 等价能力，**不引入** |
| 6 | 事件派发模式 | 7 种（emit/parallel/serial/bail/**waterfall**/dispatch，`events.ts:130-238`） | 事件事实源 + 审计，无"包装内置行为" | **PI** | `waterfall` 语义值得借鉴 |
| 7 | Agent 循环 | ReactLoopAgent，每请求从日志派生（`agent.ts:709`） | `AgentExecutionLoop` Reason-Act-Observe，**Action 为 Mock**（`execution_loop.py:5`） | **PI** | DSH 循环更完整；但 AIF 的 Action 边界是刻意的，**不照搬** |
| 8 | 工具注册 | 动态 register + 作用域 + `ToolStep` 快照 | 静态 39 条 + `ToolRegistry` 类体系 | **PI** | 两套并存是 AIF 内部问题，非 DSH 能解 |
| 9 | **工具执行管线** | 五阶段 + 四安全属性（`pipeline.ts:87`） | 两套链，**无**快照/复核/取消二分/输出校验 | **PI** | **本次首要引入目标** |
| 10 | **脚手架参数校验** | 强制 JSON Schema 子集（`json-schema.ts:385,654`） | `validate_against_schema` 仅 object/required/property 类型（`tool.py:187-219`） | **PI** | **AI F 校验力显著弱于 DSH** |
| 11 | **输出校验** | 每成功值强制 `output.schema`（`pipeline.ts:625-628`） | 有 `output_schema` 字段但 `execute()` **只校验输入**（`tool.py:363`） | **MI** | 字段存在但未执行校验 |
| 12 | **审批语义** | 四值含 `unavailable` fail-closed（`types.ts:30-32`） | `context.confirm=True/False` 二值（`executor.py:77-78`） | **PI** | DSH 四值更可路由 |
| 13 | **守卫层** | `ToolGuard` 只可拒绝（`contracts.ts:426`） | `SENSITIVE_TOOLS` 集合 + confirm 布尔（`executor.py:23`） | **PI** | DSH 的"无 allow 返回类型"是更强的 fail-closed |
| 14 | **批调度** | 独占屏障 + 滚动池 + 模型序提交（`batch.ts`） | 无批调度（并发在 `scheduler_pump.py:875` 的任务级） | **MI** | 工具级并发缺失 |
| 15 | 超时策略 | `tools/execute` 包装器 + 作用域化 code | `command_guard.py` 有 `_DEFAULT_TIMEOUT`，非工具级 | **PI** | 可借鉴"包装器 + 作用域 code" |
| 16 | 沙箱 | 内核级 bwrap/Landlock/Seatbelt（`sandbox-local/src/profiles.ts`） | git 副本 + 命令黑名单（`kernel/sandbox.py`、`command_guard.py:15` 自承非 OS 级） | **MI** | 真实缺口，但**移植需 BSD-3 + 原生构建** → 不建议 |
| 17 | 进程管理 | systemd user scope / Windows Job / PTY | `process/{manager,watchdog,cli}`（1,631 行） | **DI** | 能力等价，**不引入** |
| 18 | 流式输出 | `AsyncIterable` + 无损压缩回放 | 同步 `Iterator` SSE（`streaming.py`） | **PI** | AIF 有真流式，缺**回放** |
| 19 | MCP | client+manager+OAuth+resources（5,285 行） | stdio 真实 + session manager（673+549 行） | **DI** | AIF 已够用，**不引入**（除命名空间桥，见 §7） |
| 20 | ACP | `packages/acp/`（1,786 行）+ `@agentclientprotocol/sdk` | 无 | **NA** | CLI 是唯一入口（ADR-0038），不需要 |
| 21 | Subagent | `subagent/`（10,475 行）+ 深度单调（`depth.ts`） | 无（`subagent` grep = 0） | **MI** | 未来项；深度规则可直接借鉴 |
| 22 | Profile/Bundle/Patch | patch 整块替换 + 层序 + 解析挂载同源 | `~/.factory` 无分层 patch | **NA** | 无插件树，无处落脚 |
| 23 | Skill | 无对应（skill 是工具侧概念） | `capabilities.py:199 class Skill` + `skills/loader.py` | **DI** | **AIF 独有专业语义，必须保留** |
| 24 | Verification / Evidence | 无独立域 | `services/validation/*` + `evidence_store.py` | **DI** | **AIF 独有，必须保留** |
| 25 | Governance 审计 | 无独立审计域 | `governance/audit/`（37 类 + 哈希链 + 完整性校验） | **DI** | **AIF 独有且更强，必须保留** |
| 26 | TaskNode / NodeRun 分离 | 无对应 | `contracts/work:74` + `node_runtime.py:6` | **DI** | **AIF 独有，不得混同** |

### 5.1 任务 §四 六个问题的直接回答

1. **DSH 哪些优于 AI Factory OS？**
   ① 工具 schema 强制力（§5-10/11）；② 审批语义可路由性（§5-12）；③ 守卫的 fail-closed 强度（§5-13）；
   ④ 工具级并发与顺序不变量（§5-14）；⑤ 沙箱隔离强度（§5-16）；⑥ 插件 effect 回卷（§5-4）。
2. **哪些源码可直接提取？** 见 §6（3 项，全部语言中立）。
3. **哪些需适配现有 Contract？** 见 §7（5 项）。
4. **哪些只能参考设计思想？** 见 §8（5 项）。
5. **哪些引入会破坏现有架构？** Cordis 框架本体（引入第二架构范式）、原生沙箱桥（Native 依赖 + BSD-3）、
   PTC（需 JS 运行时）、前端/桌面（违反 ADR-0038）、ACP（新增攻击面）、
   以及**任何替换哈希链事实源的方案**。
6. **哪些应保持 AI Factory OS 自己的实现？** 事实源（哈希链）、Plugin Kernel（注册表+审计）、
   Governance/Verification/Evidence、TaskNode/NodeRun、Skill 语义、MCP 栈、进程管理。

---

## 6. 可直接复用源码清单（A 档）

判据：**语言中立 + 零第三方运行时依赖 + 有可作 oracle 的测试**。

### A-1 强制 JSON Schema 子集

| 字段 | 内容 |
|---|---|
| DSH 源码路径 | `packages/core/tools/src/json-schema.ts`：`assertSupportedJsonSchema:385`、`validateJsonSchemaValue:654`、`JsonSchemaError:65` |
| AI Factory OS 对应 | `src/ai_factory_os/plugins/tools/tool.py:187 validate_against_schema`（被 `ToolExecutor.execute():363` 调用） |
| 当前实现状况 | **PARTIALLY_IMPLEMENTED**：仅支持 `type: object` 根、`required`、`properties` 的标量类型检查；无 `items`/`enum`/`const`/`oneOf`/`additionalProperties`；未知关键字**静默忽略**（`tool.py:211-212` "无类型约束 → 宽容"） |
| 增强价值 | 从"宽容放行"变为"fail-closed 拒绝"：非法的 schema 定义会被拒绝而非默默不校验；支持的约束面扩大 |
| 复用方式 | Python 重写为 `contracts/tool_schema.py`。保留：①仅 8 个约束关键字、②不支持即抛 `JsonSchemaError` 并收集全部 violations、③逐路径 `path` 上报。**删除** `:89-130` 的跨 realm 判定（Python 无此问题） |
| 许可证 | MIT · `Copyright (c) 2026 DeepSeek`（随文件携带） |
| 依赖/兼容 | 零第三方依赖。与现有 `input_schema`/`output_schema` 字段兼容（都是 dict） |
| 潜在风险 | 收紧后，**现有 39 条工具中若有模糊 schema 会被拒**——上线前须全量扫一遍既有 schema |
| 验收标准 | ① 合法/非法 schema 各 20 例，与 Node 版输出 violations 逐例一致；② 未支持关键字用例 100% 拒绝；③ 现有全部已注册工具的 `input_schema`/`output_schema` 通过新校验（或给出清晰的拒绝清单） |

### A-2 工具输出契约与错误分类表

| 字段 | 内容 |
|---|---|
| DSH 源码路径 | `packages/core/tools/src/contracts.ts`：`ToolOutputDefinition:18`、`ToolNotFoundError:306`、`ToolCompositionError:145`、`ToolOutputError:343`、`TOOL_ABORTED:279`、`TOOL_ABORTED_BEFORE_DISPATCH:282`、`ToolFailure:293` |
| AI Factory OS 对应 | `src/ai_factory_os/plugins/tools/tool.py:120 class ToolResult`（`success/error/output/metadata`）；`executor.py` 的 `{"ok":False,"error":str}` |
| 当前实现状况 | **PARTIALLY_IMPLEMENTED**：错误是**自由文本字符串**，无结构化 code，调用方只能靠字符串前缀匹配 |
| 增强价值 | 失败可**被程序路由**（重试策略/沙箱升级/回放）而非靠 `startswith` 猜 |
| 复用方式 | 在 `ToolResult` 增加可选 `error_info: {name, code}`；定义 code 常量表。**不替换**现有 `success/error` 字段（向后兼容） |
| 许可证 | MIT · DSH 自有 |
| 依赖/兼容 | 无。注意 `executor.py` 与 `tool.py` 两套返回体不同，需分别适配 |
| 潜在风险 | 引入第二套错误表示法，若迁移不彻底会长期双轨。**建议先只加字段、不改调用点** |
| 验收标准 | 6 种场景（未知工具/组合冲突/输出违约/取消前/取消后/审批不可用）产出 6 个不同 code，且路由表可命中 |

### A-3 结果无损快照与执行域/呈现域分离

| 字段 | 内容 |
|---|---|
| DSH 源码路径 | `pipeline.ts`：`snapshotToolValue:715`、`materializePresentation:759`、`materializeFinalResult:677`；域分离见 `contracts.ts:357` 注释 "value is deliberately omitted from durable events" |
| AI Factory OS 对应 | `tool.py:120 ToolResult`（`output` 直接落库，无快照无域分离） |
| 当前实现状态 | **MISSING** |
| 增强价值 | 保证"审计记录"与"实际执行结果"一致；避免 `NaN`/自定义对象导致落库后失真 |
| 复用方式 | Python 用 `json.dumps(obj, allow_nan=False)` 往返比对实现无损判定；不可无损即拒 |
| 许可证 | MIT · DSH 自有 |
| 依赖/兼容 | 无 |
| 潜在风险 | Python 无真冻结；若只在对象级"假装不可变"而写入边界不防，**比不做更危险**（假保证） |
| 验收标准 | 喂 `NaN`/`Decimal`/`datetime`/自定义对象/循环引用 全部被拒且错误含路径；正常 dict 落库后与执行时逐字段相等 |

---

## 7. 需要适配后移植的源码清单（B 档）

### B-1 工具执行管线四属性（**最高优先**）

| 字段 | 内容 |
|---|---|
| DSH 源码路径 | `packages/core/tools/src/pipeline.ts:87`（`prepare:261` / `dispatch:375` / `complete:425` / `executionMode:169` / `fuseToolSignals:815`） |
| AI Factory OS 对应 | `plugins/tools/tool.py:295 ToolExecutor`（`execute:335`）；`plugins/tools/executor.py:63 execute_tool` |
| 当前实现状况 | **PARTIALLY_IMPLEMENTED**：有 `Lookup→Enabled→Permission→Schema→Execute` 链，**缺**参数快照、定义复核、取消态二分、post-execute 钩子 |
| 增强价值 | 补上四类安全属性；使工具执行可被治理层观测与阻断 |
| 复用方式 | **加固现有 `ToolExecutor`，不新建**。在现有链上增补：① 参数无损快照+冻结（前置）；② 定义快照 + dispatch 前复核；③ 取消态二分 code；④ post-execute 决策（accept/block）；⑤ 输出 schema 强制（依赖 A-1） |
| 许可证 | MIT · DSH 自有 |
| 依赖/兼容 | 需先定"收敛到 `executor.py` 还是 `tool.py`"（见风险） |
| 潜在风险 | ① **双执行器并存是首要风险**：两条链语义不同，都加固会分叉成第三套。**必须先做收敛决策**；② DSH"取消不放弃 promise"在 Python `asyncio` 下语义不同（`CancelledError` 会真中止），需明确"协作式取消+等静默"还是"硬取消"；③ `WeakMap` 执行态关联需改为显式 execution 对象 |
| 验收标准 | 把 DSH `pipeline.spec` 的 10 类场景逐条搬为 pytest，**跑在既有 `ToolExecutor` 上**：策略 deny / ask→allowed-once / ask→rejected / ask→无服务 / 守卫拒绝 / 取消前 / 取消后 / 输出违约 / 参数非无损 / 定义被替换 —— 全部产出与原版一致的 code |

### B-2 守卫层（fail-closed，无 allow 返回类型）

| 字段 | 内容 |
|---|---|
| DSH 源码路径 | `contracts.ts:426 ToolGuard`、`:429 ToolGuardDenial`；调用点 `pipeline.ts:284 checkGuards` |
| AI Factory OS 对应 | `executor.py:23 SENSITIVE_TOOLS` + `:77 if tool_id in SENSITIVE_TOOLS and not ctx.get("confirm")` |
| 当前实现状况 | **PARTIALLY_IMPLEMENTED**：硬编码 4 个敏感工具 + 布尔 confirm |
| 增强价值 | 守卫可注册、可组合、**顺序不能翻案**（无 allow 类型） |
| 复用方式 | 定义 `ToolGuard = Callable[[ToolExecution], str | None]`，返回 `None` 表示不干涉、返回字符串即拒绝。**刻意不提供 allow 返回值** |
| 许可证 | MIT · DSH 自有 |
| 依赖/兼容 | 依赖 B-1 的 execution 对象 |
| 潜在风险 | 若做成"守卫可返回 allow"，就退化成可被顺序利用的授权点，**必须保持只拒绝** |
| 验收标准 | 注册两个守卫，第一个拒绝 + 第二个返回 allow → 结果必须仍是拒绝 |

### B-3 审批四值语义

| 字段 | 内容 |
|---|---|
| DSH 源码路径 | `interaction/user-approval/src/types.ts:30-32`（四值 + fail-closed 注释）、`index.ts:243 request()` |
| AI Factory OS 对应 | `executor.py:77 context.confirm`；`tool.py:70 ToolPermissionPolicy.allows(agent_id)` |
| 当前实现状况 | **PARTIALLY_IMPLEMENTED**：二值布尔 + 按 agent 的允许列表 |
| 增强价值 | 能区分"人拒绝"与"没有审批通道"，模型可据此改变行为而非盲重试 |
| 复用方式 | **只取模型不取服务**：在现有审批契约上增加 outcome 枚举 `allowed-once|rejected|cancelled|unavailable`，`unavailable` 一律视为拒绝 |
| 许可证 | MIT · DSH 自有 |
| 依赖/兼容 | AI Factory OS 已有审批契约（`docs/audit/AI_FACTORY_OS_APPROVAL_STATUS_CONTRACT_REPAIR.md`），须在其上扩展而非另建 |
| 潜在风险 | **双审批事实源**会违反 INV-001（单一 SSOT）。必须扩展现有契约，不得新建 `ApprovalService` |
| 验收标准 | 4 种 outcome × 3 种权限预设矩阵；重点验 `unavailable` → 拒绝、`cancelled` → 优先于 deny |

### B-4 批调度顺序不变量

| 字段 | 内容 |
|---|---|
| DSH 源码路径 | `packages/core/tools/src/batch.ts:54 executeToolBatch`、`:117 runGroup`、`:24 DEFAULT_MAX_PARALLEL_TOOL_CALLS=10` |
| AI Factory OS 对应 | 无工具级批调度；任务级并发在 `bootstrap/scheduler_pump.py:875` |
| 当前实现状况 | **MISSING** |
| 增强价值 | 一次模型响应中的多工具调用可并行且结果有序；独占工具（写文件）自然形成屏障 |
| 复用方式 | 移植调度骨架：独占屏障 + 有界滚动池 + **模型序提交** + 中止时合成未启动调用的错误结果 |
| 许可证 | MIT · DSH 自有 |
| 依赖/兼容 | 依赖 B-1 的 execution/pipeline 抽象 |
| 潜在风险 | 与现有 `ThreadPoolExecutor`（`scheduler_pump.py:875`、`architect.py:692`）混用会导致两套并发模型。**须先统一并发模型** |
| 验收标准 | 构造 `[par, excl, par, par]` + 可注入延迟假工具：独占期间无并发；结果提交序恒等于模型序；中止时未启动调用有合成结果 |

### B-5 MCP 工具命名空间桥

| 字段 | 内容 |
|---|---|
| DSH 源码路径 | `packages/mcp/mcp-client/src/index.ts:3-5`（`mcp__<server>__<raw>` 约定）、生命周期"dispose 时注销全部工具并释放命名空间预约" |
| AI Factory OS 对应 | `plugins/mcp/client.py:118 MCPClient`、`infrastructure/plugins/mcp_session_manager.py:383 invoke_tool` |
| 当前实现状况 | **DIFFERENT_IMPLEMENTATION**：已有 stdio 真实连接与 session manager，但无服务名前缀与卸载时反向注销 |
| 增强价值 | 多 MCP server 时工具名不冲突；卸载后工具从注册表消失 |
| 复用方式 | 只移植命名约定与注销契约（约 100 行），**不搬整个 MCP 栈** |
| 许可证 | MIT · DSH 自有 |
| 依赖/兼容 | 现有 stdio 客户端 |
| 潜在风险 | AI Factory OS 可能已有既定命名约定，需先核对避免破坏现有调用 |
| 验收标准 | 两个同 rawName 不同 server 的工具并存可调用；卸载其一后其工具全消失、另一个不受影响 |

---

## 8. 仅参考设计思想的清单（C 档）

| # | 设计 | DSH 依据 | 采纳形式 |
|---|---|---|---|
| C-1 | **effect 逆序回卷 + 依赖计数卸载** | `fiber.ts:452-460`（disposer 收集）、`:734-740`（先等依赖者离场） | 仅规则。若未来给 Plugin Kernel 加"激活"概念，卸载须先等依赖者；**不引入 Cordis** |
| C-2 | **waterfall（洋葱式包装内置行为）** | `events.ts:130-238` | 仅语义。给执行内核做可插拔拦截时，"最外层先跑、不调 next 即否决"是清晰的否决模型 |
| C-3 | **事件词表 fail-closed 读语义** | `known-event-types.ts:8-20`（未知类型除非 `ignorable` 否则拒绝解释整条日志） | 仅策略。**增补**到 AI Factory OS 读路径，**不替换**哈希链 |
| C-4 | **子代理深度单调不可降** | `subagent/depth.ts:14-18`（持久化 header 权威，运行时只能加深） | 仅规则。未来做委派时直接采用 |
| C-5 | **超时用包装器 + 作用域化 code** | `guard/timeout-policy/src/index.ts:56,61,73` | 仅模式。避免嵌套 deadline 被误判为自身超时 |

---

## 9. 不建议引入的功能及理由（D 档）

| # | 内容 | 理由（实测依据） |
|---|---|---|
| D-1 | **Cordis 框架本体**（`vendor/cordis/` 等 17 包，46,828 行） | TS 类体系 + `Proxy` 的 `ctx.xxx` 动态服务解析（`reflect.ts:196-258`），Python 无对应。整包移植 = 引入**第二套架构范式**，与"Kernel 统一治理核心"约束直接冲突。**借规则（C-1/C-2）不搬代码** |
| D-2 | **原生沙箱桥**（`native/system/`） | ① 许可证是 **BSD-3-Clause**（非 MIT），易误写许可头；② 需预编译二进制 + 原生工具链；③ AI Factory OS 运行在 WSL，Windows ACL 部分无用。**维护成本远超收益**。若要沙箱，应基于 Python 生态自建而非移植 |
| D-3 | **前端 / 桌面**（`packages/client/` 197,055 行、`apps/desktop/`） | React 19 + Electron 44。**违反 ADR-0038**（Web/API 层退役，CLI 唯一入口） |
| D-4 | **PTC 程序化工具调用**（`tool-registry-ptc/` + `ptc-runtime/` 4,528 行） | 让模型写 **TypeScript 代码**调工具（`RUN_CODE_NAME='run_code'`，`contracts.ts:14`），需 JS 运行时 + TS 类型生成。等于引入 Node 依赖链 |
| D-5 | **ACP 全套**（`packages/acp/` 1,786 行） | "Automation-only Agent Client Protocol server"。AI Factory OS CLI 已是唯一入口，再加协议服务端是**新增攻击面而非能力**；且依赖 `@anthropic-ai/claude-agent-sdk`（非标准许可） |
| D-6 | **Claude Agent SDK 子代理**（`subagent-claude-code/` 3,805 行） | 许可证 `SEE LICENSE IN README.md`，notices 明确"不归类为宽松许可证"。**商业分发风险最高，明确不碰** |
| D-7 | **MCP 全栈**（`packages/mcp/` 5,285 行） | AI Factory OS 已有 stdio 真实实现 + session manager。整栈移植是**重复建设**。只取命名空间桥（B-5） |
| D-8 | **TS monorepo 构建体系**（`scripts/` 95,582 行 + pnpm/vitest 配置） | 需 `pnpm@11.28.5` + `node ^24.22.3`。AI Factory OS 是 Python + pytest，引入第二套工具链收益为零 |
| D-9 | **experimental 区**（79 包 169,817 行） | 命名即实验，未列入 `docs/architecture.md` 产品层，稳定性无保证 |
| D-10 | **替换哈希链事实源** | AI Factory OS 的 `core/events/append.py` 用 SHA-256 绑定 `prev_hash`，**防篡改能力优于 DSH 的纯追加日志**。任何"改用 DSH 事件日志"的提案都应拒绝 |

---

## 10. 第三方许可证及商业分发风险

### 10.1 本报告推荐范围（§6+§7）的许可结论

**全部 8 项推荐（A-1~A-3、B-1~B-5）来源均为 `packages/core/` 与 `packages/interaction/`，
许可证统一为 MIT，著作权人 DeepSeek。**

| 动作 | 义务 | 结论 |
|---|---|---|
| 直接复制源码（A 档） | 保留 MIT 全文 + `Copyright (c) 2026 DeepSeek` | ✅ 可闭源分发 |
| 修改后移植（B 档） | 同上；建议在文件头注明"derived from deepseek-harness@841f76d3"以便追溯 | ✅ 可闭源分发 |
| 打包进商业发行物 | MIT 允许，需在发行物附第三方声明 | ✅ 无阻塞 |
| 作为依赖安装 | 不适用（跨语言，不安装） | — |

**推荐范围内不存在 MPL / BSD / 非标准许可组件**，因此**无文件级 copyleft 义务、无授权范围外分发**。

### 10.2 全仓风险分级（供将来扩展参考）

| 组件 | 许可证 | 风险 | 处理 |
|---|---|---|---|
| `packages/core/**`、`interaction/**` | MIT | 低 | ✅ 本报告范围 |
| `vendor/*` 17 包 | MIT（**署名 Shigma**） | 中 | 必须连同各包 `LICENSE` 携带；否则丢上游署名 |
| `native/system` 5 包 | **BSD-3-Clause** | 中 | 不可写 MIT；含禁止背书条款 |
| `libreoffice-kit` | **MPL-2.0** | **高** | 修改的 MPL 文件须以 MPL 公开 |
| `@anthropic-ai/claude-agent-sdk` + 8 包 | **`SEE LICENSE IN …`** | **最高** | 非 OSS 授权，**不得内嵌** |
| `tar` | BlueOak-1.0.0 | 中 | 非 OSSI 标准但允许商用，法务确认即可 |
| `dompurify` | MPL-2.0 OR Apache-2.0 | 低 | 取 Apache-2.0 分支 |
| `@earendil-works/pi-ai`、`@botiverse/oar` | MIT / Apache-2.0 | 中 | 带**本地 patch**（`patches/*.patch`），若引入须逐个审查 |
| 传递依赖（约 2,931 包） | **UNRESOLVED** | 未知 | 需 `pnpm licenses list`；**本报告推荐范围不依赖它** |

### 10.3 结论

> **主项目 MIT ≠ 所有第三方可无条件商用。** 但本报告的推荐范围**经过逐项核对，全部落在纯 MIT 的
> DSH 自有代码内**，且**不引入任何 npm 运行时依赖**，因此**不受 vendor/native/MPL/非标准许可的影响**。
> 唯一需要执行的动作是：移植时在文件头保留 `Copyright (c) 2026 DeepSeek` 与 MIT 全文。

---

## 11. 候选功能价值、复杂度、风险排序

排序依据：**真实缺口 × 复杂度 × 风险**（非"看起来多厉害"）。

| 排名 | 能力 | 缺口真实性 | 复杂度 | 风险 | 综合 |
|---|---|---|---|---|---|
| **1** | **A-1 强制 JSON Schema 子集** | 高（`tool.py:187` 校验力弱，未知关键字静默忽略） | **低**（约 400 行，零依赖） | **低** | **最优先** |
| **2** | **A-3 无损快照 + 域分离** | 高（MISSING） | 低（约 150 行） | 低（仅"假冻结"陷阱） | **次优先** |
| **3** | **B-2 守卫层（只拒绝）** | 高（硬编码 4 工具 + 布尔） | 低（约 100 行） | 低 | 高性价比 |
| **4** | **B-3 审批四值** | 中高（二值不可路由） | 低（约 150 行，扩展现有契约） | 中（双 SSOT 风险） | 高 |
| **5** | **A-2 错误分类表** | 中（自由文本） | 低（约 100 行，加字段） | 低（双轨风险） | 中高 |
| 6 | B-1 执行管线四属性 | 高 | **中高**（约 400-700 行增量） | 中（**双执行器需先收敛**） | 中高，但**依赖决策** |
| 7 | B-4 批调度 | 中（工具级并发缺失） | 中（约 300 行） | 中（并发模型冲突） | 中 |
| 8 | B-5 MCP 命名空间 | 中低（已有 stdio） | 低（约 100 行） | 低 | 中 |
| 9 | C-3 事件词表 fail-closed | 中（有哈希链无读侧策略） | 低 | 低 | 中低 |
| 10 | C-2 waterfall 语义 | 中 | 中 | 中（易过度抽象） | 低 |
| 11 | C-1 effect 回卷 | 中（无动态装载） | **高**（需先有激活概念） | 高 | 低（未来） |
| 12 | C-4 子代理深度 | 低（无子代理） | 低 | 低 | 低（未来） |
| 13 | 沙箱内核级隔离 | 高 | **极高**（BSD-3 + 原生构建 + 平台矩阵） | 高 | **不建议**（见 D-2） |

**排序要点**：**A-1 排第一不是因为它"先进"，而是因为它缺口真实、成本最低、风险最低、且是 B-1 的前置**
（没有可靠的 schema 校验，输出校验就无从谈起）。B-1 虽然价值高，但排在第 6 是因为它有一个
**前置设计决策**（收敛哪条执行链）——决策未定就动手会分叉。

---

## 12. 推荐实施顺序

```
阶段 0（决策，0 代码）
  └─ 决定工具执行链收敛方向：executor.py 还是 tool.py ToolExecutor
     依据：tool.py 有 ToolPermissionPolicy/ToolResult/output_schema，executor.py 按字符串解析
     产出：一页 ADR 草稿（不实施）

阶段 1（无依赖，可立即做）
  ├─ A-1 强制 JSON Schema 子集      ← 独立，先做
  └─ A-3 无损快照 + 域分离          ← 独立，可与 A-1 并行

阶段 2（建立在阶段 1 之上）
  └─ A-2 错误分类表（先只加字段，不改调用点）

阶段 3（需要阶段 0 的决策结论）
  ├─ B-1 执行管线四属性（含输出 schema 强制 ← 依赖 A-1）
  └─ B-2 守卫层（依赖 B-1 的 execution 对象）

阶段 4（治理对齐）
  └─ B-3 审批四值（扩展现有审批契约，不新建服务）

阶段 5（可选，独立）
  ├─ B-5 MCP 命名空间桥
  ├─ B-4 批调度（须先统一并发模型）
  └─ C-3 事件词表 fail-closed（增补读路径）

未来（无当前触发条件，不做）
  └─ C-1 / C-2 / C-4
```

**顺序理由**：先做**零依赖、零决策**的 A 档三项建立信心与校验基础；
B-1 必须等阶段 0 的决策，否则会造出第三套执行链；
B-3 必须等治理侧确认扩展点，否则违反 INV-001；
沙箱**不排入**，因为移植路径不通（见 §9 D-2）。

---

## 13. 后续 PoC 验证方案

**全部为差分式 PoC**：以 DSH 原实现为 oracle，比对移植版行为，而非自证"应该如此"。

| PoC | 目标 | 输入 | 做法 | 通过条件 |
|---|---|---|---|---|
| **PoC-0**（前置） | 消除传递依赖未知项 | `pnpm-lock.yaml` | 隔离目录 `pnpm install --frozen-lockfile && pnpm licenses list --json` | GPL/AGPL/SSPL 命中 = 0；MPL 仅 libreoffice-kit 系列。**不通过则不得扩展到引入 npm 依赖** |
| **PoC-1** A-1 | schema 校验一致性 | `json-schema.ts:385,654` | Python 移植 + Node 直跑原版做对照 | 合法/非法各 20 例 violations 逐例一致；未知关键字 100% 拒绝；现有 39 工具 schema 全量通过或给出拒绝清单 |
| **PoC-2** A-3 | 无损判定 | `pipeline.ts:715,759` | 喂 6 类边界值 | `NaN`/`Decimal`/`datetime`/自定义对象/循环引用 全拒且含路径；正常 dict 落库前后逐字段相等；事件载荷不含执行域 `value` |
| **PoC-3** B-1 | 管线行为对齐 | `pipeline.spec` 场景 | 把 10 类场景搬为 pytest，**跑在既有 `ToolExecutor` 上** | 10 类全产出与原版一致的 code；三条安全属性成立：①被拒调用不跑任何回调 ②定义被换→UNKNOWN_TOOL ③取消后体到静默才翻 ABORTED |
| **PoC-4** B-2 | 守卫不可翻案 | `contracts.ts:426` | 注册两守卫：先 deny 后 allow | 最终仍为 deny |
| **PoC-5** B-3 | 审批矩阵 | `types.ts:30-32` | 4 outcome × 3 预设 | `unavailable`→拒绝；`cancelled` 优先于 deny |
| **PoC-6** B-4 | 顺序不变量 | `batch.ts` | `[par,excl,par,par]` + 延迟假工具 | 独占期间无并发；提交序 = 模型序；中止时未启动调用有合成结果 |

**验收纪律**：PoC 未通过前，**不得把任何一项当作"已验证可落地"**；PoC 结论同样需要落盘为本仓文档。

---

## 14. 最终架构融合建议

### 14.1 融合原则

1. **DSH 是"规则来源"，不是"依赖来源"。** 所有采纳项都以**契约 + 状态机 + 失败分类**形式进入，
   不引入 Node 运行时、不引入 npm 包、不引入 Cordis。
2. **Kernel 仍是统一治理核心。** DSH 的"无特权内核"范式与 AI Factory OS 冲突，**不采纳该范式**，
   只采纳其**具体机制的失败语义**。
3. **一切皆插件 ≠ 抹平专业契约。** DSH 把 session/tool/agent-loop 都做成可替换插件；
   AI Factory OS 应保持 Skill、MCP、Service、Verification、Evidence 的**专业语义与 SSOT**。
4. **不绕过 API / Contract / Security / Governance。** B-3 审批扩展必须走既有审批契约；
   B-1 的输出校验必须经 Governance 可观测。
5. **TaskNode 与 NodeRun 不混同。** DSH 无此区分，其"node"概念不可映射到 AI Factory OS 的任一者；
   **不要把 DSH 的 step/turn 语义塞进 TaskNode**。

### 14.2 落地位置建议（仅为建议，实施需另行授权）

| 能力 | 建议落点 | 理由 |
|---|---|---|
| A-1 schema 子集 | `src/ai_factory_os/contracts/tool_schema.py` | 契约层，供 tools 与 MCP 共用 |
| A-2 错误分类 | `contracts/execution/`（扩展） | 执行域契约 |
| A-3 无损快照 | `infrastructure/` 下的通用工具函数 | 跨子系统复用 |
| B-1 管线 | `plugins/tools/tool.py`（在 `ToolExecutor` 上增量） | **不新建模块**，避免第三套链 |
| B-2 守卫 | `plugins/tools/`（注册式守卫表） | 与执行链同层 |
| B-3 审批四值 | `contracts/governance/` 或既有审批契约 | 不得新建审批服务 |
| B-4 批调度 | `plugins/tools/`（复用 B-1 抽象） | 与执行链同层 |
| B-5 MCP 命名空间 | `infrastructure/plugins/mcp_*.py` | 现有 MCP 栈 |

### 14.3 明确不做的事

- 不引入 Cordis 或任何 DSH 运行时。
- 不替换 `core/events` 的哈希链事实源。
- 不改动 Plugin Kernel 的注册表+审计形态。
- 不引入内核级沙箱（移植路径受 BSD-3 与原生构建阻塞）。
- 不在本轮修改任何代码（依任务 §八）。

### 14.4 一句话结论

> **把 DSH 当作一份"工具执行安全属性的规格说明书"来读，而不是当作一个可安装的运行时。**
> 值得带走的是：**schema 强制力、参数与输出的无损性、取消的二分语义、守卫的不可翻案性、
> 审批的可路由性、并发的顺序不变量**——这六件都是语言中立的规则，**约 1,700–2,000 行 Python**
> （按 §11 各分项估算合计）可完成，全部来自纯 MIT 代码，且都不触碰 AI Factory OS 已有的治理强项。

---

## 附录 A：取证方法与负证据清单

**方法**：先目录普查（`find`/`ls`），再按后缀过滤 grep（`--include=*.py`，排除 `__pycache__`），
最后直接读文件并标行号。缺失类结论附负证据。

**主要负证据**：

```
landlock / unshare / nsenter / chroot / setuid   → 各 0 文件
spec_from_file_location                          → 0 文件
subagent / Subagent                              → 0 文件
find src -iname '*security*'                     → 0 命中
bwrap   → 1 处（foundation/uninstall.py:692，注释中识别 argv[0]）
seatbelt → 1 处（command_guard.py:15，注释"为后续工程"）
docker  → 7 文件（均为规则/检测文本，非隔离实现）
```

**DSH 侧**：`git clone` 在本机 443 超时不可达，改用 codeload tarball（无 `.git`，无逐文件 blame）；
版本经 GitHub API `commits?per_page=1` 与 `releases` 双重确认。

**未通读**：DSH `packages/client`（197,055 行）、`packages/experimental`（169,817 行）、`scripts/`（95,582 行）
—— 均已判定为 D 档，不影响推荐结论。

## 附录 B：本轮明确未做的事

- 未修改任何业务代码、配置、数据库；未访问 `~/.factory`；未提交 Git。
- 未新增重复功能；未做任何架构迁移。
- 未运行 DSH 自身测试套件（需原生编译步骤）。
- 未解析 DSH 传递依赖闭包（**UNRESOLVED**，见 §1.4）。
- 未对 AI Factory OS 侧做编码可行性验证 —— 本报告止于"候选清单 + PoC 设计"，
  **PoC 结果出来前不得视为已确认可落地**。

## 附录 C：与前置报告的关系

本报告与 `docs/audit/DEEPSEEK_HARNESS_SOURCE_REUSE_INVENTORY.md` 基于**同一 DSH commit**
（`841f76d3`），但两者定位不同：

| | 前置报告 | 本报告 |
|---|---|---|
| 重点 | DSH 源码自身盘点（四档分类） | **双向映射** + AI Factory OS 基线 + 融合建议 |
| AI Factory OS 侧 | 少量对照 | **逐子系统实测基线**（§2） |
| 许可证 | 全仓分级 | 聚焦"推荐范围内是否阻塞"（§10.1） |
| 交付 | 复用候选清单 | **实施顺序 + PoC + 融合建议** |

前置报告的两处误判已在其中附录 C 记录并修正（曾误称"工具无执行入口""LLM 无流式"）；
本报告全部结论基于重新取证的 AI Factory OS 基线，**不继承任何未复核的旧断言**。
