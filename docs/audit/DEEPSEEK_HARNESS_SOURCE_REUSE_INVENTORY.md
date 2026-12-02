# DeepSeek Harness 源码复用价值与技术实现盘点

> 日期：2026-11-29
> 性质：**只读研究**。未修改 AI Factory OS 任何代码、配置、数据库或生产数据；未提交任何代码。
> 被审计对象：https://github.com/DeepSeek-AI/deepseek-harness
> 审计对象源码根：`/home/shenl/.hermes/cache/scratch/dsh`（codeload tarball 解包，非 git 工作区）
> 本仓库被测基线：`/home/shenl/projects/AI_factory_OS/ai-software-factory`

---

## 结论摘要

**ACCEPTED（研究完成）**，但复用结论分四档，**不是"整体引入"，也不是"全无价值"**：

| 档位 | 数量 | 代表项 |
|---|---|---|
| A. 可直接复用（语言中立、零依赖、有测试） | 3 | JSON Schema 强制子集、工具输出契约/错误分类、执行结果无损快照规则 |
| B. 需适配移植（TypeScript 语义需 Py 重写，机制可完整照搬） | 5 | 工具执行管线五阶段、批调度器、审批-沙箱-预设三层权限、流式 attempt 记录、MCP 工具命名空间桥 |
| C. 仅参考设计（架构范式值得学，代码不可搬） | 4 | Cordis Fiber 生命周期、Profile/Bundle/Patch 组合、subagent 深度计数、事件词表 fail-closed |
| D. 不建议引入 | 6 | Cordis 框架本体、TS monorepo 构建体系、桌面/Web 客户端、双沙箱原生桥、ACP 全套、vendored IM 栈 |

**最重要的三条判断**（均有源码与 AI Factory OS 实码佐证）：

1. DeepSeek Harness（下称 DSH）全部源码 **155 万行 TypeScript**，AI Factory OS 是 **Python**。
   因此"直接复用"在字节层面几乎不存在；真正可搬的是**契约、状态机与失败分类**，
   且其中相当一部分是**语言中立的数据结构规则**，可逐条翻译而无需引入运行时。
2. AI Factory OS 的真实缺口**不是"没有工具系统"**（本报告初稿曾误判为如此，已勘误）：
   它**已有**两套执行器 —— `plugins/tools/executor.py:63 execute_tool()`（Registry→Permission→Schema→Execute）
   与 `plugins/tools/tool.py:335 ToolExecutor.execute()`（Lookup→Enabled→Permission→Schema→Handler，
   带 `ToolPermissionPolicy` 与 `ToolResult`）。
   **真实缺口是这些执行器缺少 DSH 管线所具备的四类安全属性**：
   参数无损快照、定义快照复核（防 TOCTOU 换实现）、取消态二分（已启动 / 未启动）、
   输出 schema 强制与呈现域/执行域分离。
   DSH 的 `packages/core/tools/src/pipeline.ts` 正好是这四类属性的完整形状。
3. 许可证侧：**主仓 MIT，17 个 vendor 包全部 MIT（上游 Shigma 署名已保留在各自 LICENSE 文件）**，
   但 5 个原生桥为 **BSD-3-Clause**，且存在 **MPL-2.0（libreoffice-kit）**、**未见标准许可证
   （Anthropic Claude Agent SDK）**、**BlueOak-1.0.0（tar）** 三类需单独处理的项。
   **直接移植 vendor/cordis 到 AI Factory OS 必须保留 `Copyright (c) 2021-present Shigma`，
   不能只保留 DeepSeek 署名** —— 这是最容易踩的合规坑。

---

## 1. 项目版本、Commit、许可证事实

### 1.1 版本与提交

| 项 | 值 | 取证方式 |
|---|---|---|
| 仓库 | `deepseek-ai/deepseek-harness` | GitHub API `repos/...` → `full_name` |
| 默认分支 | `master` | API `default_branch` |
| HEAD 提交 | `841f76d3c51966375ebed9b25512ebce4ac02079` | API `commits?per_page=1` |
| HEAD 提交时间 | `2026-11-28T11:40:37Z` | 同上 |
| HEAD 提交信息 | `Merge pull request #9462 from deepseek-harness/worktree-release-dsh-0.2.3-alpha.` | 同上 |
| 最新 release | `dsh-v0.2.3-alpha.3`（2026-11-28T12:36:49Z） | API `releases` |
| 前两个 release | `dsh-v0.2.3-alpha.2`（11-22）、`dsh-v0.2.3-alpha.1`（11-22） | 同上 |
| 根 `package.json` version | `0.2.3-alpha.3` | `package.json:3` |
| 仓库创建时间 | `2026-08-13T11:56:32Z` | API `created_at` |
| 星标 / 复刻 | 288,349 / 36,025 | API |
| `archived` | `false` | API |
| 本报告源码根 | codeload `tar.gz/refs/heads/master`，48 MB | 本地解包 |

⚠️ **注意版本性质**：三个 release 全是 `-alpha.N`。这不是稳定版，
`vendor/README.md` 记录的 18 处本地补丁中，P2（fiber 生命周期加固）、P7（配置访问）、P8（volatile 配置）
都是**为绕开上游缺陷而打的补丁**，说明插件框架层上游仍在快速变动。移植时不能假设契约稳定。

### 1.2 规模（实测，排除 `node_modules`/`tests`/`lib`）

```
总 .ts/.tsx 文件            8486
packages/*/*  子包数         419   （另有 apps/vendor/native 等，合计 437 个 package.json）
packages/ 源码行           650,916（不含 tests）
packages/ 含测试全量行    1,541,311
apps/                     166,021
vendor/                    46,828（Cordis 生态快照）
scripts/                   95,582（构建/校验脚本，非产品代码）
```

模块体量排序（前 8）：

```
client        80 包  197,055 行   ← 前端，不建议引入
experimental  79 包  169,817 行   ← 实验区，不作为复用来源
extensions     6 包   31,532 行
api            9 包   25,064 行
session       23 包   23,478 行   ← 复用核心之一
llm            9 包   16,336 行   ← 复用核心之一
core          10 包   15,801 行   ← 复用核心之一（tools / agent-loop）
boot           6 包   14,384 行
```

### 1.3 许可证事实（**以文件为准，非 notices 概述**）

**(a) 主许可证**

`LICENSE` 全文为 MIT，`Copyright (c) 2026 DeepSeek`。根 `package.json` 声明 `"license": "MIT"`。

**(b) 全仓 package.json license 字段统计（脚本遍历 437 个清单，实测）**

```
MIT              442
BSD-3-Clause       5
```

5 个 BSD-3-Clause 全部是原生桥包：
```
native/system/packages/entry/package.json           @deepseek-ai/node-addon-system
native/system/packages/linux-x64/package.json       @deepseek-ai/node-addon-system-linux-x64
native/system/packages/linux-arm64/package.json     @deepseek-ai/node-addon-system-linux-arm64
native/system/packages/darwin-x64/package.json      @deepseek-ai/node-addon-system-darwin-x64
native/system/packages/darwin-arm64/package.json    @deepseek-ai/node-addon-system-darwin-arm64
```

**(c) vendored 源码及其上游许可证（逐个读 `LICENSE` 文件头，非读 notices 表）**

| 目录 | 发布名 | 上游 | 上游 commit（`vendor/README.md`） | LICENSE 文件首行 |
|---|---|---|---|---|
| `vendor/cordis/` | `@deepseek-ai/cordis` | `cordis` | `01b396240ce...` | `MIT` / `Copyright (c) 2021-present Shigma` |
| `vendor/cosmokit/` | `@deepseek-ai/cosmokit` | `cosmokit` | `02e691c5aa...` | `MIT` / Shigma |
| `vendor/schemastery/` | `@deepseek-ai/schemastery` | `schemastery` | `cf0b7e5481...` | `MIT` / Shigma |
| `vendor/loader/` | `@deepseek-ai/cordis-plugin-loader` | `@cordisjs/plugin-loader` | `01b396...` | `MIT` / Shigma |
| `vendor/include/` | `@deepseek-ai/cordis-plugin-include` | `@cordisjs/plugin-include` | `01b396...` | `MIT` / Shigma |
| `vendor/group/` | `@deepseek-ai/cordis-plugin-group` | `@cordisjs/plugin-group` | `01b396...` | `MIT` / Shigma |
| `vendor/timer/` | `@deepseek-ai/cordis-plugin-timer` | `@cordisjs/plugin-timer` | `01b396...` | `MIT` / Shigma |
| `vendor/hmr/` | `@deepseek-ai/cordis-plugin-hmr` | `@cordisjs/plugin-hmr` | `ed8a7755c2...` | `MIT` / Shigma |
| `vendor/logger-console/` | `@deepseek-ai/cordis-plugin-logger-console` | `@cordisjs/plugin-logger-console` | `01b396...` | `MIT` / Shigma |
| `vendor/element/` | `@deepseek-ai/cordis-element` | `@cordisjs/element` | `14acf617dc...` | `MIT` / Shigma |
| `vendor/fetch-file/` | `@deepseek-ai/cordis-fetch-file` | `@cordisjs/fetch-file` | `d8c5985df2...` | `MIT` / Shigma |
| `vendor/http/` | `@deepseek-ai/cordis-plugin-http` | `@cordisjs/http` | `bc9fae7a92...` | `MIT` / `Copyright (c) 2020-present Shigma` |
| `vendor/im/core/` | `@deepseek-ai/cordis-plugin-im-core` | `@satorijs/core` | 见 `im/README.md` | MIT |
| `vendor/im/adapter-lark/` | `...im-adapter-lark` | `@satorijs/adapter-lark` | 同上 | MIT |
| `vendor/im/adapter-qq/` | `...im-adapter-qq` | `@satorijs/adapter-qq` | 同上 | MIT |
| `vendor/im/element/` | `@deepseek-ai/satori-element` | `@satorijs/element` | 同上 | MIT |
| `vendor/im/markdown/` | `...im-markdown` | `@satorijs/markdown` | 同上 | MIT |

**(d) 第三方源码是否被修改 / 内嵌 —— 实测结论**

- **被修改：是，且有完整修改日志**。`vendor/README.md` 的 "Local modifications" 节列出
  `B1–B8`（构建集成）、`U1–U2`（上游 backport）、`P1–P18`（本仓库自有补丁）。
  这不是注释性描述，实测可验证：`scripts/rescope-vendor.ts` 是真实可执行的 codemod，
  带 `--apply/--check/--reverse` 三种模式与精确命中数断言（`EXACT_EDITS`）。
- **是否重新署名：否，但重新划定了 npm 作用域**。`grep -rl Shigma vendor --include=*.ts` 返回 **0**，
  即源码文件内无上游署名头（上游本身也未加 SPDX 头），署名只存在于各包 `LICENSE` 与
  `vendor/README.md` 清单表。**这是一个真实的合规传播风险点**：如果有人只 copy `vendor/cordis/src/*.ts`
  而不 copy 同目录 `LICENSE`，就会丢失 `Copyright (c) 2021-present Shigma`，违反 MIT 的
  "The above copyright notice … shall be included in all copies"。
- **内嵌他方编译产物：是**。`THIRD_PARTY_NOTICES.md:200-202` 记录：
  experimental Inspector 分发本地编译的 `chrome-devtools-frontend 1.0.1638082`（Chromium BSD-3-Clause），
  许可证文件在 `packages/experimental/inspector/assets/devtools/LICENSE`。

**(e) 特殊商业/受限组件（需逐条看待）**

| 组件 | 声明许可证 | 风险性质 |
|---|---|---|
| `@anthropic-ai/claude-agent-sdk`（及 8 个平台 payload 包） | `SEE LICENSE IN README.md` / `SEE LICENSE IN LICENSE.md` | **非标准 OSS**。`THIRD_PARTY_NOTICES.md:205-221` 明写这是"项目方授权的分发"，且"不将其声明条款归类为宽松许可证"。**AI Factory OS 不得移植 `packages/subagent/subagent-claude-code`** |
| `@deepseek-ai/libreoffice-kit`(+8 平台包) | `MPL-2.0` | **文件级 copyleft**。若移植，被修改的 MPL 文件必须以 MPL 发布其修改；且 notices 要求"接收方须能获得对应源码与 NOTICE" |
| `tar` | `BlueOak-1.0.0` | 非 OSSI 标准，但允许商业使用；法务确认即可 |
| `dompurify` | `(MPL-2.0 OR Apache-2.0)` | 双许可，选 Apache-2.0 即无 copyleft 义务 |
| `@xlsx`/`xlsx` | `Apache-2.0` | 注意 SheetJS 系有历史社区/商业分歧，版本需锁定 |
| `@earendil-works/pi-ai` | `MIT` | 但仓库对其打了**本地 patch**（`patches/@earendil-works__pi-ai@1.3.0.patch`），移植等于继承一个未上游化的私有补丁 |
| `@botiverse/oar` | `Apache-2.0` | 同样带本地 patch |

**(f) 传递依赖**

`pnpm-lock.yaml` 38,690 行，约 2,931 个包实例、3,379 个 snapshot 条目。
**锁文件本身不含 license 字段**（`grep '^\s+license:'` 命中 0），因此传递闭包的许可证
**无法从仓库静态确定**，必须 `pnpm install && pnpm licenses list` 才能得到。
本审计环境已验证 `node v24.22.1 / pnpm / npm` 均存在，具备复现条件，
但**安装 2,931 个包并解析许可证未在本轮执行**（见 §11 PoC-0，属未完成项，不臆测结果）。

**(g) 结论：移植时必须保留的声明**

| 被移植来源 | 必须携带 |
|---|---|
| `vendor/*`（Cordis 生态） | MIT 全文 + **`Copyright (c) 2021-present Shigma`**（http 包为 2020-present）+ 修改说明（B/U/P 日志） |
| `packages/*`（DSH 自有） | MIT 全文 + `Copyright (c) 2026 DeepSeek` |
| `native/system`（Landlock 启动器） | **BSD-3-Clause** 全文（MIT 不存在，勿写错） |
| 任何 MPL 相关 | MPL-2.0 文件级义务 + 上游源码获取路径 |

---

## 2. 技术架构和模块划分

### 2.1 一句话架构

**"一切都是插件"**（`README.md` 标题即此）。DSH 没有特权内核：模型适配器、工具注册表、
会话日志、Agent 循环**本身都是插件**，都由配置（YAML）挂载，卸载时其注册自动回卷。

取证：`docs/architecture.md:5-11`
> "Cordis is the framework under dsh: plugins contribute services, typed events, and reversible
> effects to a shared context. Every part of the product is a plugin, including the model adapter,
> the tool registry, the session log, and the agent loop itself… There is no privileged core to patch."

### 2.2 分层（实测目录 → 职责）

```
vendor/            Cordis 框架层（插件上下文/服务/事件/Fiber 生命周期）— 17 包，46,828 行
packages/core/     产品内核（10 包，15,801 行）
  core/tools           工具定义/注册表/执行管线/批调度/JSON Schema
  core/agent-loop      ReactLoopAgent：turn/step 驱动，每个请求从 session log 派生
  core/agent           Agent 抽象、模型选择、派发
  core/session         追加式 SessionEvent 日志 + surface 投影
  core/system-prompt   提示词分段装配（section + order + guidance）
  core/scope           作用域（注册隔离边界）
packages/llm/      LLM 适配层（9 包，16,336 行）
  llm                  LlmRuntime + 适配器注册 + 流式契约 + retry-policy
  llm-deepseek        DeepSeek 原生适配器
  llm-pi-ai           多供应商适配器（经 @earendil-works/pi-ai）
packages/session/  会话持久化与投影（23 包，23,478 行）
  session-format[-v0-to-v1…v3-to-v4]  事件格式 5 代迁移器
  session-persistence-jsonl           JSONL 持久化（含 lease、zstd）
  session-persistence-sqlite          SQLite 持久化（含 cold/derive）
  session-projection[-cache]          会话投影与写后缓存
packages/sandbox/  沙箱（4 包，4,007 行）bwrap / Landlock / Seatbelt / Windows ACL
packages/subprocess/ 进程管理（3 包，6,941 行）systemd user scope / Windows Job Object / PTY
packages/mcp/      MCP（4 包，5,285 行）client / manager / resources / account
packages/acp/      ACP（1 包，1,786 行）JSON-RPC stdio 自动化服务端
packages/subagent/ 子代理（9 包，10,475 行）spawn/fork/acp/claude-code/codex/dsh-sdk
packages/team/     Agent 团队（2 包，1,388 行）
packages/bundle/   产品装配（6 包）base/headless/web-app/sdk-app/sdk-minimal/acp-app
packages/boot/     启动与插件管理（6 包，14,384 行）
apps/cli/          唯一命令行入口（`dsh` bin）
apps/desktop/      Electron 桌面壳（不建议引入）
packages/client/   前端 React 客户端（80 包，197,055 行，不建议引入）
native/system/     Node 原生插件（Landlock 启动器，BSD-3-Clause）
python/            Python SDK + 单 exe 运行时部署清单
```

### 2.3 与 AI Factory OS 的结构性差异（必须先认清，否则复用判断会错）

| 维度 | DeepSeek Harness | AI Factory OS（实测） |
|---|---|---|
| 语言/运行时 | TypeScript / Node ≥24，pnpm workspace | Python 3 / `.venv`，398 个 .py 文件 |
| 架构范式 | 插件树 + 服务注入 + 事件瀑布，无内核 | 分层模块（core/contracts/services/infrastructure/plugins） |
| 事实源 | SessionEvent 追加日志（**无哈希链**） | `core/events/append.py` **SHA-256 链式哈希**事实源 |
| 工具注册 | 动态注册 + 服务/作用域隔离 + `ToolStep` 步内快照 | `plugins/tools/registry.py` 39 条静态元数据（`TOOL_DEFS`）**+** `tool.py` 的 `ToolRegistry`/`Tool`/`ToolPermissionPolicy` 类体系 |
| 工具执行 | 五阶段管线（policy→approval→guard→execute→post），带取消二分/输出来校验 | **已有两套**：`executor.py:63 execute_tool()`（Registry→Permission→Schema→Execute）与 `tool.py:335 ToolExecutor.execute()`（Lookup→Enabled→Permission→Schema→Handler）。**无**参数快照/定义复核/取消态/输出 schema 强制 |
| Agent 执行 | ReactLoopAgent（真实 reason-act 循环） | `execution_loop.py` Reason-Act-Observe，但 **Action 是 `MockActionExecutor`** |
| 沙箱 | 内核级（bwrap/Landlock/Seatbelt） | `kernel/sandbox.py` git 副本 + patch 导出（**非隔离执行**） |
| 插件加载 | Loader 动态加载/卸载/HMR | 无 `importlib`/`entry_points` 动态装载（仅 `executor.py` 内按 `module.func` 名 import） |
| LLM 流式 | 一等公民（`AsyncIterable<StreamChunk>`），含 attempt 无损压缩与回放 | **已有真流式**：`infrastructure/llm/providers/streaming.py`（SSE 直连，注释明言解决 hermes 适配器的"假流式"）；**缺**流式 attempt 的压缩落盘与回放 |
| MCP | 完整 client+manager+OAuth+resources | `plugins/mcp/client.py` 仅 stdio 手写 + mock，http/sse 明确拒绝 |

**这张表决定了复用方向**：动态插件加载、内核级沙箱是 AI Factory OS 的**真实空白**；
工具执行已有实现但**缺安全属性**；流式**已有基础**（SSE 直连），缺的是**耐久化与回放**；
而链式哈希事实源是 AI Factory OS **已有且更强**的，不要用 DSH 的事件日志去替换它。

---

## 3. 重点功能的真实源码位置

| # | 功能 | 源码路径（相对 DSH 根） | 行数 | 一句话职责 |
|---|---|---|---|---|
| 1 | 插件上下文/生命周期 | `vendor/cordis/src/fiber.ts` | 842 | Fiber 状态机 + effect 收集 + 依赖计数卸载 |
| 2 | 事件派发 7 模式 | `vendor/cordis/src/events.ts` | 375 | emit/parallel/serial/bail/waterfall/dispatch + 过滤 |
| 3 | 服务注册/隔离 | `vendor/cordis/src/registry.ts`、`reflect.ts`、`service.ts` | 337/458/125 | 服务热插拔与 `ctx.get()` 代理 |
| 4 | 配置 schema | `vendor/schemastery/src/*` | — | 插件 Config 声明式校验 |
| 5 | 插件树加载 | `vendor/loader/src/{index,config/entry,config/tree,config/group,config/isolate,resolve}.ts` | 240/277/288/127/176/105 | cordis.yml → EntryTree，按 id 增删改 |
| 6 | 配置叠加/patch | `vendor/include/src/index.ts` | — | `!!js` YAML 方言 + `applyPatches` 叠加 |
| 7 | HMR | `vendor/hmr/src/index.ts` | — | 模块级热替换 |
| 8 | **工具执行管线** | `packages/core/tools/src/pipeline.ts` | **876** | prepare/dispatch/complete 五阶段 + 取消语义 |
| 9 | **批调度器** | `packages/core/tools/src/batch.ts` | **285** | 独占屏障 + 滚动并行池 + 模型序提交 |
| 10 | 工具契约 | `packages/core/tools/src/contracts.ts` | **434** | ToolDefinition/前置后置决策/守卫 |
| 11 | **JSON Schema 子集** | `packages/core/tools/src/json-schema.ts` | **656** | fail-closed 校验器（零第三方依赖） |
| 12 | 工具注册表服务 | `packages/core/tools/src/index.ts`、`registry.ts`、`entries.ts` | 568/111/266 | `ctx.tools` 服务与作用域过滤 |
| 13 | 工具展示投影 | `packages/core/tools/src/presentation.ts` | 389 | 调用/结果的纯函数 UI 视图 |
| 14 | PTC（程序化调用） | `packages/core/tool-registry-ptc/src/*` | 10 文件 | 模型写代码调工具（`run_code`） |
| 15 | **Agent 循环** | `packages/core/agent-loop/src/agent.ts` | **726** | turn→step→请求→工具批→收敛 |
| 16 | 流式 attempt | `packages/core/agent-loop/src/assistant-stream.ts` | 141 | 一次流式尝试的耐久结算 |
| 17 | 步边界输入 | `packages/core/agent-loop/src/inbox.ts` | 318 | steer/inject/followup 队列 |
| 18 | 会话日志 | `packages/core/session/src/index.ts` | **1,221** | `append()` + 快照 + 冻结 |
| 19 | 表面投影 | `packages/core/session/src/surface.ts` | **777** | 事件 → 模型可见消息序列 |
| 20 | 事件词表 | `packages/core/session/src/known-event-types.ts` | 93 | **65 个事件类型** + fail-closed 读语义 |
| 21 | 事件修复 | `packages/core/session/src/repair.ts` | 211 | 中断 turn 的工具结果补记 |
| 22 | LLM 运行时 | `packages/llm/llm/src/index.ts` | **1,217** | `registerAdapter` / `prepareCall` / `stream` |
| 23 | 流式压缩记录 | `packages/llm/llm/src/assistant-stream.ts` | 533 | delta 打包 + 回放 |
| 24 | 块装配 | `packages/llm/llm/src/assembler.ts` | 208 | chunk → content block |
| 25 | 重试策略 | `packages/llm/llm/src/retry-policy.ts` | 202 | 可插拔重试 |
| 26 | **沙箱策略** | `packages/sandbox/sandbox/src/{index,escalation,roots}.ts` | 230/264/106 | 策略模型 + 升级路径 |
| 27 | 沙箱实现 | `packages/sandbox/sandbox-local/src/profiles.ts` | — | bwrap/Landlock/SBPL 参数构造 |
| 28 | 沙箱模式 | `packages/sandbox/sandbox-policy/src/{index,session-mode}.ts` | 281/55 | 模式折叠与切换 |
| 29 | **审批服务** | `packages/interaction/user-approval/src/index.ts` | ~330 | `allowed-once/rejected/cancelled/unavailable` |
| 30 | 权限预设 | `packages/interaction/permission-presets/src/index.ts` | — | read-only / workspace-write / danger-full-access |
| 31 | 超时策略 | `packages/guard/timeout-policy/src/index.ts` | — | `tools/execute` 包装器，`TOOL_TIMEOUT` |
| 32 | 重复调用检测 | `packages/guard/repeat-tool-reminder/src/index.ts` | — | 阈值 [3,5,8] 提醒 |
| 33 | **子代理管理** | `packages/subagent/subagent/src/manager.ts` | **1,589** | spawn/fork/恢复/深度控制 |
| 34 | 深度计数 | `packages/subagent/subagent/src/depth.ts` | 52 | 深度单调不可降低 |
| 35 | Agent 团队 | `packages/team/agent-team/src/*` | 3,012 | 多成员任务板 |
| 36 | **MCP 桥** | `packages/mcp/mcp-client/src/tools.ts`、`connection.ts`、`oauth.ts` | 725/556/337 | 工具命名空间 `mcp__<server>__<tool>` |
| 37 | ACP 服务端 | `packages/acp/acp/src/{index,session,content}.ts` | 529/536/237 | JSON-RPC stdio |
| 38 | 进程管理 | `packages/subprocess/subprocess-local/src/{linux-scope,spawn,managed-owner}.ts` | — | systemd user scope / 崩溃回收 |
| 39 | 组合装配 | `packages/bundle/base/cordis.patch.yml` | 长 | **完整产品装配清单** |
| 40 | 产品启动 | `packages/boot/app-boot/src/*` | — | profile 解析与分层 patch |

---

## 4. 核心实现机制及调用链

### 4.1 工具执行管线（最高价值项）

**调用链（实测）：**

```
ReactLoopAgent.step()                          core/agent-loop/src/agent.ts:571
  └─ ctx.tools.execute({calls, signal, agent, log, maxParallelToolCalls, toolStep})
       └─ executeToolBatch(input, pipeline)     core/tools/src/batch.ts:54
            ├─ planned = calls.map(parseArguments)              batch.ts:62-72
            ├─ pipeline.executionMode(exec) → parallel|exclusive  pipeline.ts:169
            ├─ runGroup(...)                                    batch.ts:117
            │    ├─ settlement.start(block)  → session.append('tool/call')  batch.ts:243
            │    ├─ pipeline.prepare(exec)                      pipeline.ts:261
            │    │    ├─ createExecution: snapshot+deepFreeze(arguments)  pipeline.ts:181
            │    │    ├─ ctx.waterfall('tools/pre-execute') → allow|deny|cancel|ask  :270
            │    │    ├─ ask → ApprovalService.request()        :522 serviceAsk
            │    │    ├─ ctx.tools.checkGuards(exec)            :284
            │    │    └─ → dispatch
            │    ├─ pipeline.dispatch(exec)                     pipeline.ts:375
            │    │    ├─ ctx.waterfall('tools/execute') → 包装器链  :379
            │    │    ├─ fuseToolSignals(caller, wrapper)       :815
            │    │    ├─ tool.execute(args, exec)               :349
            │    │    └─ createSuccessResult → 校验 output.schema → render  :625
            │    └─ pipeline.complete(exec, outcome)            pipeline.ts:425
            │         ├─ projectContent → normalized             :437
            │         ├─ ctx.waterfall('tools/post-execute') → accept|block  :576
            │         └─ finish → materialize + emit('tools/result')  :463
            └─ settlement.commit(block, result, callSeq) → session.append('tool/result')  batch.ts:252
```

**关键设计点（都值得移植，且都是语言中立的规则）：**

1. **参数在策略之前一次无损快照并冻结**（`pipeline.ts:228-232`）。
   工具拿到的 `arguments` 是 `deepFreeze(snapshotJsonValue(...))`；不可无损 JSON 化即拒绝执行
   （`'tool execution arguments must be losslessly JSON-serializable'`）。
   → 杜绝"审计日志里记的参数"与"工具实际收到的参数"不一致。
2. **定义快照 + dispatch 时复核**（`pipeline.ts:129-133`）：prepare 时抓到 `ToolDefinition`，
   dispatch 时若注册表已解析到**另一个**定义，则报 `UNKNOWN_TOOL`。
   → 防止"检查时是 A 工具，执行时被换成 B"的竞态绕过。
3. **取消语义区分"体已启动"与"未启动"**（`contracts.ts:279-282`）：
   `ABORTED` 与 `ABORTED_BEFORE_DISPATCH` 是两个不同 code。取消**不放弃已启动的 promise**，
   要等其到达静默再翻成 `ABORTED`（`pipeline.ts:326-328` 注释 + `:351-353`）。
4. **信号融合而非嵌套**（`pipeline.ts:815-842`）：包装器可替换 `exec.signal`，
   但执行器把调用方原始信号与包装器信号 `fuse` 成新 controller，并在 finally 里 `dispose()`
   移除监听器。→ 防止长生命周期 signal 上监听器泄漏（注释明写这是设计动机）。
5. **失败分类三档**：`ToolNotFoundError`(UNKNOWN_TOOL) / `ToolCompositionError`(INVALID_TOOL_COMPOSITION) /
   `ToolOutputError`(INVALID_TOOL_OUTPUT)，全部 `extends HarnessError`，
   带 `{name, code}` 结构化信息，使重试/沙箱/回放**可路由**而不是靠字符串匹配。
6. **策略拒绝与审批降级**（`pipeline.ts:510-563`）：`ask` 决策在没有审批服务时
   **降级为 deny 而不是 allow**；无 agent 也降级 deny。四种 outcome 一一映射，
   让模型能区分"人拒绝"与"没有审批通道"。
7. **守卫只可拒绝不可授权**（`contracts.ts:418-426`）：
   `ToolGuard` 只返回拒绝原因或 `undefined`，**没有 allow 返回类型**，
   因此监听器顺序**无法**把拒绝翻回许可。这是很巧的 fail-closed 设计。

**批调度器**（`batch.ts`）：
- 独占调用构成**屏障**；并行调用进入**有界滚动池**（默认 `DEFAULT_MAX_PARALLEL_TOOL_CALLS = 10`，`batch.ts:24`）。
- **分发可重叠，但策略、结果、结果上下文按模型序提交**（`commitReady` 只推进连续槽位，`batch.ts:139-150`）。
- 后续调用在启动**前重新分类**（`batch.ts:191-192`），因为前面的提交可能改变注册表产生新屏障。
- **中止时对未启动调用合成错误结果**（`skip`），保证回放日志仍然完整（`batch.ts:271-280`）。
- 内部调度失败会**先 drain 再拒绝**，并携带 `partial` 结果（`ToolBatchExecutionError`，`batch.ts:94`）。

### 4.2 Cordis 插件生命周期

**状态机**：`PENDING → LOADING → ACTIVE → UNLOADING → DISPOSED` / `FAILED`（`fiber.ts:214-244`）。

**核心机制 = epoch 失效**（`fiber.ts:640-668`）：
```
epoch = `${this._revision}` + 每个注入服务的 `:${impl.uid}`
epoch 变化 → 若旧 epoch 为 INACTIVE → _reload()（LOADING）
            否则（新 epoch 为 INACTIVE）→ _unload()（UNLOADING）
```
→ 任一依赖服务实例**换人**，依赖方自动重载。这是"服务热插拔"的全部秘密，约 20 行。

**卸载顺序**（`fiber.ts:734-768`）：先 `while (依赖者尚未卸载) await`，
**依赖者全部卸载完**才销毁本 fiber 的 disposables。→ 避免依赖者在 teardown 中访问已释放服务。

**effect 收集**（`fiber.ts:384-428`）：插件回调可返回
`void | Disposable | Promise<Disposable> | Iterable | AsyncIterable`，框架统一收集并在卸载时**逆序**执行。
→ 这就是"注册即 effect、卸载自动回卷"的实现；`ctx.on()` / `ctx.plugin()` 都走这条路。

**事件七模式**（`events.ts:130-238`）：
`emit`(同步广播) / `parallel`(并发等待) / `serial`(顺序 await，可 bail) /
`bail`(同步短路) / `waterfall`(洋葱式包住内置行为) / `dispatch`(返回绑定回调列表) / `on/once`。
其中 `waterfall` 是插件介入**内置行为**的唯一手段（`pipeline.ts` 用它包住工具执行）。

### 4.3 Agent 循环（"日志即真相"）

`core/agent-loop/src/agent.ts`：

```
wakeDriver → kick → while(await turn())
  turn():  session.append('turn/start')
    while:  preStep(target, {turn, step})
              inbox.claim()                        (:289)
              ToolStep.capture(ctx.tools, this)    (:294) ← 本步可调工具集合被固定
              ctx.systemPrompt.assemble(...)       (:295)
              ctx.waterfall('agent/pre-step')      (:297)
            session.append('step/start')
            step(decision)                         (:422)
              prepareRequest → ctx.llm.prepareCall → config
              ctx.waterfall('agent/request') → config  (:611)
              buildRequest → session.deriveMessages()  (:709) ← 请求从日志派生
              ctx.llm.stream(request) → for await chunk  (:471-478)
              session.append('assistant/message')
              ctx.tools.execute({calls,...})        (:571)
            session.append('step/end')
  turn/end { reason: completed|max-tokens|blocked|error|aborted }
```

**最值得学的三条**：
1. **每个请求都从 session log 派生**（`buildRequest` → `session.deriveMessages()`），
   Agent 无独立可变状态可漂移。这是"可回放"的根本。
2. **`ToolStep.capture()` 在步开始时固定工具集合**（`agent.ts:294`），
   本步的工具批与嵌套调用**只能**用这些声明，`agent.ts:71-72` 注释明确。
3. **max-tokens 是粘性的**（`agent.ts:354-359`）：一旦某步触顶，后续正常步不得把它降级为 completed。

### 4.4 会话日志与失败关闭

- `session.append(type, data, opts)` 返回 `{seq}`；事件 `deepFreeze` 后入日志（`session/src/index.ts:291`）。
- **65 个事件类型**在 `known-event-types.ts` 中**生成式**枚举（由 `scripts/gen-persistence-catalog.ts` 生成）。
- **fail-closed 读语义**：读到一个不在词表内的类型，**除非**事件带 `ignorable` 标记，否则拒绝解释整条日志
  （`known-event-types.ts:8-20`）。理由写得很清楚："静默跳过必需事件会重建出错误的会话"。
- 对比 AI Factory OS：`core/events/append.py` 用 SHA-256 链式哈希（`_digest` 绑定 `prev_hash`），
  **防篡改能力更强**；但**没有** DSH 这套"未知事件类型拒绝降级"的读侧策略。
  → 这是可互补借鉴、而非替代。

### 4.5 LLM 流式与可回放

- 适配器契约：`LlmRuntime.registerAdapter(providers, adapter)`（`llm/src/index.ts:383`），
  返回 disposer（卸载自动注销）。
- 流接口：`stream(options): AsyncIterable<StreamChunk>`（`llm/src/index.ts:173`）。
- **无损压缩记录**（`llm/src/assistant-stream.ts:18-52`）：`text-delta` / `reasoning-delta` /
  `tool-call-delta` 被打包成 `{time0, dt[], texts[]}` 行程，其余 chunk 原样记为 `chunk`。
  一次"尝试"可**完全回放**，且体积远小于 raw chunk 列表。
- 失败处理：步内 `finish.kind === 'error'` 时先落 `assistant/attempt`，
  再走 `agent/request-error` 瀑布决定是否 retry（`agent.ts:524-544`）。

### 4.6 沙箱与进程管理

- 策略 `SandboxPolicy.mode`：`read-only` / `workspace-write` / `danger-full-access`。
- 三个平台实现（`sandbox-local/src/profiles.ts`）：
  - Linux bwrap：`--ro-bind / / --unshare-pid --proc /proc --die-with-parent`，
    workspace-write 时 `--bind <root> <root>` + `--tmpfs /tmp`（`:18-28`）。
  - Linux Landlock：`landlockGrantArgs({readOnly:['/'], readWrite:['/dev/null','/tmp',...roots]})`（`:37-44`）。
  - macOS Seatbelt：SBPL `(deny file-write*)` + 白名单 `(allow file-write* (subpath ...))`（`:60-66`）。
- **同一 `writableRoots()` helper 同时供内核级 grant 与进程内 fs 围栏**（`:52-58` 注释），
  防止两者漂移。这是个很好的"单一事实源"设计。
- 进程管理的硬骨头：`subprocess-local/src/{linux-scope,linux-execve,managed-owner,process-inspector}.ts`
  —— systemd user scope 承载、execve 切换、owner 崩溃后回收孤儿。**这部分与 Linux 强绑定，移植成本高**。

### 4.7 组合：Profile / Bundle / Patch

- **Profile** = 一层命名组合（`web`/`headless`/`sdk`/`sdk-minimal`/`acp`），存于 Harness home，
  列出所叠 bundle + 自有 `cordis.patch.yml`（`docs/architecture.md:13-21`）。
- **Bundle** = 分发格式，本质是一个 `cordis.patch.yml`；其 `package.json` 的 `dsh.bundle` 指向补丁文件。
- **Patch 语义**（`packages/bundle/base/cordis.patch.yml` 头注释，实测原文）：
  - `insert:` 插入行；按 `id` 定位；
  - **"A patch replaces the targeted row's whole `config` rather than merging into it"** —— 整块替换，不深合并；
  - 层序：profile 的 bundle 顺序 → profile patch → home patch → `--patch` 覆盖；**后者胜**。
- `!!js` 才是表达式（如 `disabled: !!js "!ctx.get('profileContext')"`），
  由 `vendor/include` 的 YAML 方言解析，`applyPatches` 与运行时挂载**用同一实现**（`vendor/README.md` P5）。
- 一个真实产品就是这样装的：`packages/bundle/base/cordis.patch.yml` 单文件定义了整个 `dsh-base`
  层（llm / session / sandbox / approval / tools / subagent / mcp / web / compaction / todo …），
  每个 mode 再叠自己的 bundle。**产品装配无需改一行代码。**

---

## 5. 【A 档】可以直接复用的源码清单

判据：**语言中立规则 + 零第三方运行时依赖 + 有可对照测试** → 可用 Python 等价实现，逻辑逐条照搬。

### A-1. 强制 JSON Schema 子集

| 项 | 内容 |
|---|---|
| 源码路径 | `packages/core/tools/src/json-schema.ts`（656 行） |
| 具体实现 | 只接受 `type/oneOf/properties/required/additionalProperties/items/enum/const` 8 个约束关键字 + 4 个注解关键字；**任何不支持或放错位置的关键字一律拒绝**（`JsonSchemaError`，`:65-74`）；逐路径收集 `violations` 而非首错即停；跨 realm 的 `isPlainJsonRecord` 用内建构造器指纹判定（`:91-124`） |
| 第三方依赖 | **0**（只 import 同仓 `HarnessError` 与 `isJsonValue`，两者都是本地工具函数） |
| 复用方式 | 重写为 `ai_factory_os/contracts/tool_schema.py`，保留"不支持即拒绝"语义与 violations 列表结构。Python 侧不需 realm 判定，可删去 `:89-130` 整段 |
| 许可证 | MIT（DSH 自有），保留 `Copyright (c) 2026 DeepSeek` |
| 技术依赖 | 无（不依赖 core.tools 其他模块） |
| 风险 | 若 AI Factory OS 未来要支持完整 JSON Schema（`$ref`/`anyOf`/`pattern`），该子集会挡住。需明确取舍：**这恰是它"可强制"的原因**，不是缺陷 |
| 验证方法 | PoC：把同一批 schema（合法/非法各 20 例）分别喂 Python 移植版与 DSH 原版（Node 直接跑），逐例比对 `violations` 文本；再跑一遍"未支持关键字"用例集，确认 100% 拒绝 |

### A-2. 工具输出契约与错误分类词表

| 项 | 内容 |
|---|---|
| 源码路径 | `packages/core/tools/src/contracts.ts`（434 行） |
| 具体实现 | `ToolOutputDefinition{schema, render, presentationMeta}`（`:18-25`）；三个错误类 `ToolNotFoundError`(UNKNOWN_TOOL) / `ToolCompositionError`(INVALID_TOOL_COMPOSITION) / `ToolOutputError`(INVALID_TOOL_OUTPUT)（`:145-352`）；`TOOL_ABORTED` / `TOOL_ABORTED_BEFORE_DISPATCH` 两个取消 code（`:279-282`）；`ToolFailure{message, info?}`（`:293-298`） |
| 复用方式 | 抽成 Python 的 `ToolDefinition` dataclass + `ToolError` 层级；错误 code 作为字符串常量入 `contracts`，供重试/审计路由 |
| 许可证 | MIT（DSH 自有） |
| 技术依赖 | 无 |
| 风险 | DSH 的 `ToolDefinition extends ToolSchema` 带 `guidance`/`presentCall`（UI 投影），AI Factory OS 无前端，这部分应先裁剪，避免带入无用契约 |
| 验证方法 | PoC：构造 6 种错误场景（未知工具/组合冲突/输出违约/取消前/取消后/审批不可用），断言每种得到**不同的** code 且能被路由表命中 |

### A-3. 结果无损快照与冻结规则

| 项 | 内容 |
|---|---|
| 源码路径 | `packages/core/tools/src/pipeline.ts` 中 `snapshotToolValue`(:715)、`snapshotProjection`(:701)、`materializePresentation`(:759)、`materializeFinalResult`(:677) |
| 具体实现 | 结果必须能**无损** JSON 往返：`snapshotJsonValue(candidate)` 返回 `undefined` 即判为"非无损"，抛 `ToolOutputError(['value is not lossless JSON'])`；通过后 `deepFreeze`。区分 **`value`（执行域，**不入**持久事件）** 与 **`content`/`meta`（呈现域，入事件）**（`contracts.ts:357` 注释 "value is deliberately omitted from durable events"） |
| 复用方式 | Python 侧用 `json.dumps(obj, allow_nan=False)` 往返比对实现等价判定；用 `types.MappingProxyType`/`frozenset` 或不可变 dataclass 表达冻结 |
| 许可证 | MIT（DSH 自有） |
| 技术依赖 | 无 |
| 风险 | Python 无真正冻结；需在**写入边界**（而非对象级）保证不可变，否则形同虚设。若实现不到位，会导致"审计记录与执行不一致"，比不实现更危险 |
| 验证方法 | PoC：喂含 `NaN`/`Decimal`/`datetime`/自定义对象/循环引用 的返回值，断言全部被拒且错误信息含路径；再喂正常 dict，断言事件载荷不含 `value` 字段 |

---

## 6. 【B 档】需要适配移植的源码清单

判据：机制完整、有明显价值，但**依赖 TS 运行时语义或容器类型**，须按 Python 重写。

### B-1. 工具执行管线五阶段 ★ 最高优先

| 项 | 内容 |
|---|---|
| 源码路径 | `packages/core/tools/src/pipeline.ts`（876 行） |
| 具体实现 | `prepare → (policy waterfall) → (approval) → (guards) → dispatch → (execute wrappers) → complete → (post-execute) → finish`；取消 code 二分；定义快照复核；信号 fuse/dispose；错误归一化 `toolErrorMessage`（含 hostile thrown value 兜底，`:734-748`） |
| 复用方式 | **不是从零实现，而是加固现有执行器**：AI Factory OS 已有 `executor.py:63` 与 `tool.py:335` 两条链。选定一条（建议 `tool.py` 的 `ToolExecutor`，它有 `ToolPermissionPolicy`/`ToolResult`/`output_schema`），在其 `Lookup→Enabled→Permission→Schema→Execute` 之上**增补四个阶段**：① 参数无损快照+冻结（前置）；② 定义快照 + dispatch 前复核；③ 取消态二分；④ 输出 schema 强制 + value/content 分离。事件用 Python 版 waterfall（见 C-2）。**保留顺序，不要简化**——顺序本身是安全属性（被拒调用不跑任何回调，已启动的体不放弃） |
| 许可证 | MIT（DSH 自有） |
| 技术依赖 | 需要一个 waterfall 风格的事件派发器（可由回调链自造）；`abort` 需映射到 `threading.Event` / `asyncio.CancelledError` / `contextvars` |
| 风险 | ① **双执行器并存是首要风险**：`executor.py`（按 `module.func` 字符串解析）与 `tool.py`（按 `Tool` 对象）语义不同，若两条都加固会分叉。必须**先决定收敛到哪一条**，这是设计决策而非编码问题。② DSH 的"取消不放弃 promise"在 Python `asyncio` 下语义不同（`CancelledError` 会真的中止 await），需决定"协作式取消 + 等静默"还是"硬取消"，选错会造成结果与审计不一致。③ `pipeline.ts` 大量用 `WeakMap` 做执行态关联，Python 需改用显式 execution 对象字段 |
| 验证方法 | PoC：把 DSH 的 `pipeline.spec` 场景**逐条搬运**为 pytest，**跑在 AI Factory OS 现有的 `ToolExecutor` 上**（不是在新写的类上），要求每种产出的 code 与原版一致：策略 deny / ask→allowed-once / ask→rejected / ask→无服务 / 守卫拒绝 / 取消前 / 取消后 / 输出违约 / 参数非无损 / 定义被替换 |

### B-2. 批调度器（独占屏障 + 滚动并行池）

| 项 | 内容 |
|---|---|
| 源码路径 | `packages/core/tools/src/batch.ts`（285 行） |
| 具体实现 | 独占调用成屏障；并行池上限默认 10；**启动前重新分类**；**模型序提交**（`committed` 只推进连续槽位）；中止时给未启动调用合成 `ABORTED_BEFORE_DISPATCH` 结果；内部失败先 drain 再抛带 `partial` 的 `ToolBatchExecutionError` |
| 复用方式 | 移植为 `tool_batch.py`。关键约束：**分发可重叠、提交必须按模型序** |
| 许可证 | MIT（DSH 自有） |
| 技术依赖 | 线程池或 asyncio；需要"有序提交"的槽位结构 |
| 风险 | AI Factory OS 现有并发是 `ThreadPoolExecutor`（`bootstrap/scheduler_pump.py:875`、`plugins/agents/architect.py:692`）；若混用两种并发模型会出现顺序错乱。必须先统一到一个模型 |
| 验证方法 | PoC：构造 [并行, 独占, 并行×3] 的混合批，用一个慢工具卡住第 1 个，断言第 2 个（独占）**不启动**、第 3-5 个在其后；再断言结果提交顺序恒为模型序，与完成顺序无关 |

### B-3. 审批-沙箱-预设三层权限模型

| 项 | 内容 |
|---|---|
| 源码路径 | `packages/interaction/user-approval/src/index.ts`、`packages/interaction/permission-presets/src/index.ts`、`packages/sandbox/sandbox/src/{index,escalation}.ts`、`packages/sandbox/sandbox-policy/src/*` |
| 具体实现 | **两个独立旋钮**：`sandboxMode`（read-only/workspace-write/danger-full-access）× `approvalPolicy`（never/ask）。预设是两者的命名组合（`packages/bundle/base/cordis.patch.yml` 的 `permission` 行实测三组：read-only→(read-only, ask)、workspace-write→(workspace-write, ask)、danger-full-access→(danger-full-access, never)）。审批 outcome 四值 `allowed-once/rejected/cancelled/unavailable` |
| 复用方式 | 在 AI Factory OS 已有 `command_guard.py` 与 `approval` 契约之上，补"**旋钮分离 + 预设组合**"这层。AI Factory OS 已有审批状态契约（见 `docs/audit/AI_FACTORY_OS_APPROVAL_STATUS_CONTRACT_REPAIR.md`），**不要重造审批服务**，只吸收旋钮分离与四值语义 |
| 许可证 | MIT（DSH 自有） |
| 技术依赖 | 无（纯策略层） |
| 风险 | AI Factory OS 已有审批实现，直接移植 DSH 的 `ApprovalService` 会造成**双审批事实源**，违反 INV-001（任一事实只能有一个 Domain SSOT）。**只取模型，不取服务** |
| 验证方法 | PoC：对三组预设 × 四种审批 outcome 全矩阵（12 格），断言执行/拒绝/降级行为；重点验"无审批通道时 ask 必须降级为 deny" |

### B-4. 流式 attempt 的无损压缩记录与回放

| 项 | 内容 |
|---|---|
| 源码路径 | `packages/llm/llm/src/assistant-stream.ts`（533 行）、`packages/core/agent-loop/src/assistant-stream.ts`（141 行） |
| 具体实现 | delta 类型打包为 `{time0, dt[], texts[]}` 行程；不可打包类型原样记录；`expandAssistantStream` 是唯一的校验式展开路径；中断时把已收到的块落成 `assistant/message{interrupted:true}`，否则落 `assistant/attempt` |
| 复用方式 | **补的是耐久化与回放，不是流式本身**：AI Factory OS 已有真流式（`providers/streaming.py`，SSE 直连）与 `ProviderInterface.stream()` 契约（`provider.py:64`）。缺的是：流式过程**不落盘**、中断后**不可回放**。移植 DSH 的"一个 attempt = 一段可回放的压缩记录"模型 |
| 许可证 | MIT（DSH 自有） |
| 技术依赖 | Python 同步 `Iterator` 已具备；若要异步需另建 |
| 风险 | ① AI Factory OS 当前流式是**同步生成器**（`Iterator`），DSH 是 `AsyncIterable`，模型不同，需决定是否引入 asyncio（会牵动整个 Provider 层）。② `hermes.py` 适配器的 stream 被源码注释明确标为**"假流式"**（先整段拿回再按行切），移植时若误以它为基准会得出错误结论。③ 价值中等，不要与 A/B-1 抢优先级 |
| 验证方法 | PoC：对同一回复分别以 (a) 直连非流式、(b) 流式收集后回放 两条路径产出，断言最终 message 字节相同；再模拟中途断流，断言落盘的是 `interrupted` 态且可被回放识别 |

### B-5. MCP 工具命名空间桥

| 项 | 内容 |
|---|---|
| 源码路径 | `packages/mcp/mcp-client/src/{index,tools,connection,status,tool-loading}.ts`（合计约 1,700 行核心） |
| 具体实现 | 工具以 `mcp__<serverName>__<rawName>` 注册（`mcp-client/src/index.ts:3-5`）；**每个插件实例连一台 server**；生命周期 effect-scoped：dispose 时断开连接、注销全部工具、**释放 serverName 命名空间预约**；HMR 热替换时相同 serverName 还原相同的公开工具名 |
| 复用方式 | AI Factory OS 的 `plugins/mcp/client.py`（673 行）已能 stdio 连通并暴露工具，但缺**命名空间约定**与**卸载时反向注销**。移植这两点即可，不必搬整个 MCP 栈 |
| 许可证 | MIT（DSH 自有）；注意它依赖 `@modelcontextprotocol/sdk`（MIT） |
| 技术依赖 | 现有 stdio 客户端即可；若要做 http/sse 需补传输 |
| 风险 | AI Factory OS 的 MCP 明确"http/sse 仍响亮拒绝"，若过早引入命名空间而不补传输，收益有限。另：AI Factory OS 可能有既有的 MCP 工具命名约定（`plugins/mcp/client.py:628` 工厂），需先核对，避免冲突 |
| 验证方法 | PoC：挂载两个同 rawName 不同 server 的 MCP server，断言两个工具都能调用且名字不冲突；卸载其一后断言其工具名全部消失、另一个不受影响 |

---

## 7. 【C 档】仅值得参考的设计清单

### C-1. Cordis Fiber 生命周期（epoch 失效 + 依赖计数卸载）

- 源码：`vendor/cordis/src/fiber.ts`（842 行）
- **值得学**：`epoch = revision + 每个注入服务的 uid`，epoch 变即重载（`:640-668`）；
  卸载时先等依赖者离场（`:734-740`）；effect 逆序回卷（`:452-460`）。
- **为什么不可直接搬**：它是 TS 类体系 + `Proxy` 的 `ctx.xxx` 动态服务解析（`reflect.ts:196-258`），
  Python 需要一个完全不同的注入实现。**建议只借"依赖计数 + 逆序回卷"两条规则**，
  不要试图复刻 `ctx` 的属性代理魔法。
- 许可证 MIT（上游 Shigma）。

### C-2. 事件派发七模式（尤其 waterfall）

- 源码：`vendor/cordis/src/events.ts:130-238`
- **值得学**：`waterfall` 是插件介入内置行为的唯一手段；`bail` 让"第一个否决者胜"成为显式语义；
  `serial` 用于"必须有序且可短路"的场景（如 agent 钩子）。
- AI Factory OS 现状：有事件事实源（哈希链）但**无"包装内置行为"的机制**。
  若要给执行内核做可插拔拦截，这是最值得照抄的**语义**（代码不必照抄）。
- 许可证 MIT（上游 Shigma）。

### C-3. Profile / Bundle / Patch 组合（"整块替换不深合并"）

- 源码：`docs/architecture.md:13-47`、`packages/bundle/base/cordis.patch.yml`、`vendor/include/src/index.ts`
- **值得学**：① patch 按 `id` 定位、**整块替换 config**（明确写在不合并，避免"深合并半更新"这类经典事故）；
  ② 层序固定且后者胜；③ `!!js` 才是表达式，避免 YAML 里意外求值；
  ④ **patch 的解析实现与运行时挂载共用同一份**（`applyPatches`），杜绝"dump 出来的配置与实际加载不符"。
- **为什么不可直接搬**：AI Factory OS 无 Cordis 插件树，`cordis.patch.yml` 无处落脚。
  但"**整块替换 + 层序 + 解析与挂载同源**"这三条可以直接用在 AI Factory OS 的
  `~/.factory` 配置分层上（若未来做配置分层）。
- 许可证 MIT（DSH 自有）。

### C-4. 子代理深度计数（单调不可降低）

- 源码：`packages/subagent/subagent/src/depth.ts`（52 行）
- **值得学**：深度来源是**持久化的 session header（权威）**，运行时 options **只能加深不能降低**。
  理由原文："a resumed child arrives with fresh options, and counting it from zero would let it
  delegate as if it were top-level."（`:14-18`）
- **为什么不可直接搬**：AI Factory OS 无子代理概念（`grep subagent src` = 0 命中）。
  这条规则适合**将来**做委派时直接采用。
- 许可证 MIT（DSH 自有）。

### C-5. 事件词表 fail-closed 读语义

- 源码：`packages/core/session/src/known-event-types.ts:1-93`
- **值得学**：未知事件类型**不带 `ignorable` 标记就拒绝解释整条日志**，理由是"静默跳过必需事件会重建出错误的会话"。
  DSH 还明确**拒绝**了"事件名注册机制"，因为它"不分类遗漏安全性、且使读路径依赖组合"（`:17-20`）。
- **与 AI Factory OS 的关系**：AI Factory OS 有哈希链（更强），
  但**缺少**"升级后读到新版本事件时该怎么办"的策略。建议**增补**（而非替换）一条读侧策略。
- 许可证 MIT（DSH 自有）。

### C-6. 工具调用的独立"守卫"层

- 源码：`packages/guard/timeout-policy/src/index.ts`、`packages/guard/repeat-tool-reminder/src/index.ts`
- **值得学**：超时不是工具内的 `timeout=`，而是 `tools/execute` **包装器**，且用
  `timeoutOf(code)` **作用域化**，避免与外层 deadline 混淆（实测注释原文：
  "Scoping `timeoutOf` to it keeps a nested outer deadline … from being misread as this plugin's own timeout"）。
  重复调用检测也是**建议式**（只在 post-execute 附加上下文，不否决）。
- 许可证 MIT（DSH 自有）。

---

## 8. 【D 档】不建议引入的内容及原因

| # | 内容 | 路径 | 不建议引入的原因（实测依据） |
|---|---|---|---|
| D-1 | **Cordis 框架本体** | `vendor/cordis/` 842+375+337+458+125 行 | 需 Node + TS 装饰器/Proxy 语义；AI Factory OS 已有分层架构与依赖注入惯例。整包移植 = 引入一个**平行架构范式**，会与现有 `contracts/services` 结构冲突。**借规则（C-1/C-2）不搬代码** |
| D-2 | **TS monorepo 构建体系** | `pnpm-workspace.yaml`、`scripts/`（95,582 行）、`tsconfig*.json`、`vitest*.config.ts` | 需 `pnpm@11.28.5` + `node ^24.22.3 || >=26.13.1`（`package.json:9`）。AI Factory OS 是 Python + pytest（`.venv/bin/python -m pytest`）。**引入等于引入第二套工具链与 CI**，收益为零 |
| D-3 | **80 个前端 client 包** | `packages/client/`（197,055 行）+ `apps/desktop/` | React 19 + Electron 44 + Vite 8。AI Factory OS 按 **ADR-0038 已退役 Web/API 层，CLI 是唯一入口面**。引入前端直接违反该 ADR |
| D-4 | **原生沙箱桥** | `native/system/`（BSD-3-Clause）、`packages/sandbox/sandbox-windows-acl/src/ffi.ts`+`koffi.ts` | ① 许可证是 **BSD-3-Clause**（不是 MIT），移植时容易误写 MIT 头；② 需预编译原生二进制 + `koffi` FFI；③ AI Factory OS 运行在 WSL，Windows ACL 部分完全无用，Linux 部分需独立编译发行 — 维护成本远超收益。**只用其策略模型（B-3），不用其执行器** |
| D-5 | **ACP 全套** | `packages/acp/`（1,786 行）+ `packages/bundle/acp-app/` | ACP = "Automation-only Agent Client Protocol server"，面向**受信程序化客户端**的 JSON-RPC stdio。AI Factory OS 的 CLI 已是唯一入口（ADR-0038 精神），再加一个协议服务端是**新增攻击面而非能力**。且依赖 `@agentclientprotocol/sdk`(Apache-2.0) 与 `@anthropic-ai/claude-agent-sdk`(**非标准许可**) |
| D-6 | **vendored IM 栈（Satori）** | `vendor/im/`（core/adapter-lark/adapter-qq/markdown/element） | 飞书/QQ 机器人适配器，与 AI Factory OS 交付物无关；且 `vendor/im/README.md` 有独立的 `I` 系列修改日志，同步机制与主 vendor 不同（`vendor/README.md` 末段："The IM packages under `im/` have no copy-over sync"），维护负担双倍 |
| D-7 | **experimental 区** | `packages/experimental/`（79 包，169,817 行） | 命名即"实验"；`docs/architecture.md` 未将其列入产品层；多个包带 `cordis.source.patch.yml`（如 inspector），稳定性无保证 |
| D-8 | **PTC 程序化工具调用** | `packages/core/tool-registry-ptc/`（10 文件）+ `packages/ptc-runtime/`（4,528 行） | 让模型**写 TypeScript 代码**调工具（`RUN_CODE_NAME = 'run_code'`，`contracts.ts:14`），需一个 JS 运行时沙箱 + TS 类型生成（`ts-types.ts`）。AI Factory OS 无 JS 运行时，移植等于引入 Node 依赖链 —— 与 D-2 同罪 |
| D-9 | **`@anthropic-ai/claude-agent-sdk` 子代理** | `packages/subagent/subagent-claude-code/`（3,805 行） | 许可证 `SEE LICENSE IN README.md`，notices 明确"不归类为宽松许可证"。**商业分发风险最高项，明确不碰** |
| D-10 | **`@deepseek-ai/libreoffice-kit` 链路** | `packages/document/`、`packages/deliverables/` | MPL-2.0，文件级 copyleft；且是二进制分发 + 平台矩阵（8 个平台包）。AI Factory OS 无关此能力 |

---

## 9. 第三方许可证和商业分发风险

### 9.1 分层风险表

| 层级 | 许可证 | 风险等级 | 处理要求 |
|---|---|---|---|
| DSH 主仓 `packages/`、`apps/` | MIT | 低 | 保留 `Copyright (c) 2026 DeepSeek` + MIT 全文 |
| `vendor/*` Cordis 生态 | MIT（**上游署名 Shigma**） | 中 | 必须保留 `Copyright (c) 2021-present Shigma`（http 为 2020-present）；**并需说明本地修改**（DSH 已列 B/U/P 共 28 条，移植者若只取部分须自行记录） |
| `native/system` | **BSD-3-Clause** | 中 | 不可写 MIT；BSD-3 有"禁止用作者名背书"条款，宣传语需注意 |
| `@deepseek-ai/libreoffice-kit` | **MPL-2.0** | **高** | 修改的 MPL 文件须以 MPL 公开；须提供对应源码获取路径与 NOTICE。**不建议引入** |
| `@anthropic-ai/claude-agent-sdk` 及 8 平台包 | **`SEE LICENSE IN ...`** | **最高** | 非 OSS 条款。notices 原文只说"项目方授权分发"，**未声明可再分发**。AI Factory OS 不得内嵌 |
| `@openai/codex` | Apache-2.0 | 中 | 需保留 NOTICE；且其二进制经 `patches/`？— 实测**未**被 patch，仅版本 pin `0.153.4` |
| `tar` | **BlueOak-1.0.0** | 中 | 非 OSSI 标准但允许商用；建议法务确认 |
| `dompurify` | MPL-2.0 OR **Apache-2.0** | 低 | **优先选 Apache-2.0 分支**，规避 copyleft |
| `@earendil-works/pi-ai`、`@botiverse/oar` | MIT / Apache-2.0 | 中 | 但仓库带**本地 patch**（`patches/*.patch`）。移植即继承未上游化的私有改动，需逐 patch 审查 |
| `@modelcontextprotocol/sdk` | MIT | 低 | 可安全使用 |
| `@agentclientprotocol/sdk` | Apache-2.0 | 低 | 保留 NOTICE |
| `chrome-devtools-frontend`（Inspector 内嵌） | BSD-3-Clause（Chromium） | 中 | 仅 experimental 用；若引入须整包携带其 LICENSE 与第三方 notices（`:202`） |
| `xlsx`（SheetJS） | Apache-2.0 | 中 | SheetJS 有社区版/商业版历史分歧，须锁版本并核对该版本来源 |
| 传递依赖（约 2,931 包） | **未知**（锁文件无 license 字段） | **未评估** | 见 §9.3，**本轮未完成，不臆测** |

### 9.2 文件级义务（MPL 类）的具体含义

MPL-2.0 是**文件级**而非项目级 copyleft：
- 只要你**不修改** MPL 文件，分发时提供原文件即可；
- 一旦**修改**某个 MPL 文件，该文件必须以 MPL-2.0 公开（源码形式）；
- 新增的独立文件不受传染（这是 MPL 与 GPL 的关键区别）。

对本项目的实际意义：**若 AI Factory OS 只是想"读 LibreOffice 转文档"，应直接依赖发行版而非 fork**；
若必须 fork 修改，则那些被改的文件必须开源 —— 与"AI Factory OS 闭源分发"可能冲突。

### 9.3 未完成的项（诚实标注）

- **传递依赖许可证闭包未解析**。`pnpm-lock.yaml`（38,690 行，约 2,931 包）不含 license 字段。
  要得到真实结论必须执行 `pnpm install --frozen-lockfile && pnpm licenses list`。
  **本轮未执行**（安装数千包需较长时间且会写 `node_modules`）。
  环境已验证具备条件：`node v24.22.1`、`pnpm`、`npm` 均可用。
  → 列为 PoC-0，**在任何移植决策前必须先跑完**。
- **未验证 `pnpm-lock.yaml` 与实际 npm registry 的许可证一致性**（`THIRD_PARTY_NOTICES.md`
  自称由 `scripts/gen-third-party-notices.ts` 生成且 CI 校验字节一致，`package.json:xxx` 的
  `verify-third-party-notices` 确实存在 —— 但这只能证明"notices 与其输入一致"，
  **不能证明"输入与 registry 真实许可证一致"**）。

---

## 10. 对 AI Factory OS 的潜在价值排序

排序依据：**缺口真实性（有实码佐证）× 移植成本 × 风险**。

| 排名 | 复用项 | AI Factory OS 缺口证据 | 价值 | 成本 | 风险 |
|---|---|---|---|---|---|
| **1** | **工具执行管线（B-1）+ 批调度（B-2）** | 已有 `executor.py:63` / `tool.py:335` 两条执行链，但**无**参数快照、定义复核、取消二分、输出 schema 强制（`tool.py:187` 的 `validate_against_schema` 仅校验 object/required/property 类型，**无** `items`/`enum`/`additionalProperties`/`oneOf`） | **最高**：给已有执行器补上四类安全属性，而非新建 | 中（约 400-700 行增量） | 中：**双执行器需先收敛到一条**，否则分叉 |
| **2** | **权限三层模型（B-3）** | `tool.py:70` 已有 `ToolPermissionPolicy`（按 agent 默认拒绝），但**无**沙箱模式旋钮；`tool_registry.py` 的 `security_compliance` 仍 `planned`；`kernel/sandbox.py` 只有 git 副本无执行隔离 | **高**：在既有 policy 之上补"沙箱模式 ×审批策略"两旋钮 | 低（纯策略层，约 200 行） | 中：易与既有审批契约形成双事实源，须严格"只取模型" |
| **3** | **A 档三项（JSON Schema / 错误分类 / 无损快照）** | `tool.py` 有 `output_schema` 字段但**执行后未校验**（`execute()` 只校验输入）；无无损快照 | **高**：工具输出可校验是前提，缺此前两项收益打折 | 低（约 400 行，可独立做） | 低 |
| **4** | **MCP 命名空间桥（B-5）** | `plugins/mcp/client.py` 已有 stdio，但无命名空间与卸载注销（`:628` 工厂函数） | 中高：多 server 场景必然遇到名字冲突 | 低（约 100 行） | 低 |
| **5** | **事件词表 fail-closed（C-5）** | `core/events/append.py` 有哈希链，但**无读侧兼容策略** | 中：升级后读旧/新数据的安全网 | 低 | 低：**增补**而非替换 |
| **6** | **waterfall 拦截语义（C-2）** | 执行内核无"包装内置行为"的机制 | 中：为内核可插拔化铺路 | 中 | 中：易演化为过度抽象 |
| **7** | **流式 attempt 耐久化（B-4）** | `providers/streaming.py` 已有 SSE 真流式，但流式过程不落盘、中断不可回放 | 中：CLI 交互与审计 | 中（增量，非新建） | 中：同步 `Iterator` 与 `AsyncIterable` 模型差异 |
| **8** | **Bundle/Patch 组合（C-3）** | `~/.factory` 配置无分层 patch | 低-中：若未来做多环境配置 | 中 | 中 |
| **9** | **子代理深度（C-4）** | 无子代理 | 低（未来项） | 低 | 低 |
| **10** | **沙箱执行器（部分 D-4）** | `kernel/sandbox.py` 是 git 副本 | 低：WSL 下 bwrap/Landlock 可用性需另验 | **极高** | 高：BSD-3 + 原生构建 |

**一句话结论**：**真正该拿的是"工具执行管线的四类安全属性 + 权限模型 + 输出契约"这一组**
（排名 1、2、3）。它们不是让 AI Factory OS "从无到有"，而是给它**已有的两条执行链补上
参数快照 / 定义复核 / 取消态 / 输出校验**这四件它确实没有的东西；
流式耐久化属于中等增量，沙箱执行器属于新功能建设 —— **两者都不应混进"源码复用"的预算**。

⚠️ 排名 1 有一个**前置设计决策**：必须先在 `executor.py`（字符串 `module.func` 解析）
与 `tool.py` 的 `ToolExecutor`（`Tool` 对象 + `ToolResult`）之间定了收敛方向，
否则加固工作会分叉成第三套实现。

---

## 11. 建议下一阶段验证的技术 PoC

按依赖顺序排列，**每项都必须有可执行验收**。

### PoC-0（前置，必须最先做）：传递依赖许可证闭包

- **目的**：消除 §9.3 的未知项。
- **做法**：在隔离目录 `cp -r dsh dsh-license && cd dsh-license && pnpm install --frozen-lockfile && pnpm licenses list --json > licenses.json`。
- **验收**：产出 `licenses.json`；统计 GPL/AGPL/SSPL 命中数（期望 0）；确认 MPL 项仅有 libreoffice-kit 系列。
- **风险**：安装约 2,931 包，耗时长；需注意 `pnpm-workspace.yaml` 的 `allowBuilds`（`esbuild`/`node-pty`/`koffi` 需编译）。
- **未做则不得进入任何移植决策。**

### PoC-1：JSON Schema 子集对齐（最小、可独立交付）

- **输入**：`packages/core/tools/src/json-schema.ts`（656 行）。
- **做法**：Python 重写；用 Node 直接跑原版做**对照 oracle**。
- **验收**：合法/非法 schema 各 20 例，`violations` 文本逐例一致；"未支持关键字"用例 100% 拒绝。
- **产出**：`poc/schema_parity_report.md`（不提交代码，仅报告）。

### PoC-2：工具执行管线行为对齐

- **输入**：`pipeline.ts` 的 prepare/dispatch/complete 顺序。
- **做法**：Python 实现，把 DSH 的 10 类场景逐个搬运为 pytest。
- **验收**：10 类场景全部产出**相同 error code**；重点验证三条安全属性：
  ① 被拒调用不跑任何回调；② 执行中定义被换 → `UNKNOWN_TOOL`；③ 取消后已启动体到达静默才翻 `ABORTED`。

### PoC-3：批调度的顺序不变量

- **输入**：`batch.ts`。
- **验收**：构造 `[par, excl, par, par]`，用可注入延迟的假工具；
  断言结果提交序恒等于模型序、独占调用期间无并发、中止时未启动调用有合成结果。

### PoC-4：权限矩阵

- **输入**：`permission-presets` + `user-approval` 的四值。
- **验收**：3 预设 × 4 outcome = 12 格全矩阵；断言"无审批通道 → deny"、"取消 → 优先于拒绝"。

### PoC-5（可选，成本最高）：流式与回放

- **输入**：`assistant-stream.ts` 的打包格式。
- **验收**：同一回复"直连"与"流式+回放"产出字节相同；中断场景落 `interrupted` 态。

---

## 附录 A：本报告的取证方法（可复现）

1. **网络**：`git clone` 对本机不可达（`curl 28 ... github.com port 443`，135 秒超时），
   `codeload.github.com` 与 `api.github.com` 可达。
   → 用 `curl -sSL https://codeload.github.com/DeepSeek-AI/deepseek-harness/tar.gz/refs/heads/master`
   取 48 MB tarball 解包（**非 git 工作区，无 .git 目录，因此无逐文件 git blame**）。
   版本靠 GitHub API `commits?per_page=1` 与 `releases` 双重确认。
2. **规模统计**：Python 遍历 `packages/*/*/package.json` 共 437 个清单，
   逐包 walk 统计 `.ts` 行数（排除 `node_modules`/`tests`/`lib`）。
3. **许可证**：**逐目录读 `LICENSE` 文件头**（而非只读 `THIRD_PARTY_NOTICES.md`）；
   全仓遍历 `package.json` 的 `license` 字段做分布统计（442 MIT / 5 BSD-3-Clause）。
4. **源码阅读**：直接读文件，引用均标注 `path:line`。
   未通读 `packages/client`、`packages/experimental`、`scripts/`（合计 46 万行，且已判为 D 档）。

## 附录 C：勘误记录（初稿误判及纠正）

初稿有两处**基于错误取证范围**的断言，在交付前自检时发现并已修正。记录在此，供后续复核者不重犯：

| 初稿错误断言 | 实际事实（源码） | 成因 |
|---|---|---|
| "AI Factory OS 工具从未经过统一执行管线；`registry.py` 无 `execute` 入口" | 存在**两套**执行器：`plugins/tools/executor.py:63 execute_tool()` 与 `plugins/tools/tool.py:335 ToolExecutor.execute()` | 只跑了 `grep -rn 'def execute' src/ai_factory_os/plugins/tools/`，输出被 `__pycache__` 噪声淹没后未逐条读取；**未列目录**就下了结论 |
| "AI Factory OS 的 LLM 层完全无流式" | `infrastructure/llm/providers/streaming.py` 是 SSE 直连真流式；`provider.py:64` 定义 `stream()` 契约；`adapters/hermes.py:86` 的 stream 被源码注释标为"假流式" | 只在 `infrastructure/llm/*.py`（顶层）grep `stream`，**未递归到 `providers/` 子目录** |

**方法教训**（对后续同类审计通用）：
1. **判断"某能力是否存在"前，先 `ls` 完整目录树再用 `find ... | wc -l` 定量**，不要只靠一次 grep。
2. grep 必须 `--include=*.py` 并排除 `__pycache__`，否则二进制 `.pyc` 命中会掩盖真实结果。
3. 任何"XX 缺失"的断言，都必须配上**否定证据**（如"grep 了 A/B/C 三个位置均为 0 命中"），
   而不是凭一次搜索的沉默。

这三条已直接改变本报告的结论强度：排名 1 从"从零建执行管线"降级为"给已有执行器补四类安全属性"，
排名 7 从"新功能（高成本高不确定）"降级为"中等增量"。
**结论方向未变（工具执行管线仍是第一顺位），但工作量与风险评价被修正。**

---

## 附录 B：本次审计明确未做的事

- 未在 AI Factory OS 中创建除本文件外的任何文件；未修改代码/配置/数据库/生产数据；未 commit。
- 未执行 `pnpm install`（故传递依赖许可证未解析，见 §9.3）。
- 未运行 DSH 自身的测试套件（其 CI 需 `pnpm run build:native-system` 等原生编译步骤）。
- 未评估 `packages/client`（197,055 行）与 `packages/experimental`（169,817 行）的内部实现。
- 未对 AI Factory OS 侧做"能否支撑"的可行性编码验证 —— 本报告只到"候选清单 + PoC 设计"，
  PoC 结果出来前，**不应把任何一项当作已确认可落地**。
