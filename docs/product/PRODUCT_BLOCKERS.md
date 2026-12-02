# PRODUCT BLOCKERS — 产品级阻塞清单

> 建立：2026-11-21 · 基线 `1b436056`
> **保留原编号，不重复创建**。新发现用 B-序 追加，并与已有编号交叉引用。
> 状态口径：`OPEN` / `IN PROGRESS` / `MITIGATED` / `FIXED (待验收)` / `CLOSED (需用户 confirm)`

---

## 0. 当前阻断主链的只有 3 个

```
B1 需求→任务树拆不出来  →  TSK-04
   ↓（解开后）
B2 无 Runtime 可执行     →  EXE-03
   ↓（解开后）
B3 生产交付数据为空壳     →  PRJ-01 / ART-01
```

其余阻塞不在这条主链上，可并行或延后。

---

## 1. 主线阻塞

### B1 — Chain 第⑤步结构化生成失败 `FIXED（隔离环境已跑通全链）`

**原判断**：模型能力不足。
**本轮实测推翻**：**不是模型能力问题**，是**四处代码缺陷叠加**：

| 子缺陷 | 位置 | 实际表现 | 状态 |
|---|---|---|---|
| **D1** 装配契约不暴露超时 | `control_plane.py:resolve_runtime_config` | 返回值无 `timeout` 字段 | ✅ 已修 |
| **D2** 装配点不传超时 | `kernel/cli.py:_provider_registry` | `OpenAIProvider(...)` 恒用 `120.0s` | ✅ 已修 |
| **D3** 兜底只认"截断" | `plugins/agents/uxui.py:_is_truncated` | `timed out` 不触发逐节 ⇒ 兜底永不跑 | ✅ 已修（`_is_timeout`） |
| **D4** 架构 7 节串行 | `architect._gen_sections_individually` | 15–25 次 × 65s ≈ 1000–1600s | ✅ 已修（分节并发，实测 3.0×） |
| **D5** 出处门误杀 | `decomposition.traced_ok` | 8 个种子 7 个被判"编的" ⇒ 树里只剩 1 叶 | ✅ 已修 |

**量化证据**（隔离环境）：
- 单次简单生成：**89.5 s / 63 字**；单节架构 JSON：**64.6 s**
- 修复前整链：**292 / 355 / 555 / 615 s ⇒ 第⑤步必超时**
- **修复后实测：`✔ ⑤ 分析产物（产品定义/交互设计/架构设计）` → `✔ ⑥ 拆解 PLAN-a68487dfcd`，ELAPSED=865.72 s**

**测试**：`test_b1_chain_step5_timeout.py`(9) + `test_root_isolation_provider.py`(5) + `test_b1_architect_concurrency.py`(7) + `test_b1_traces_gate.py`(13) = **34 项全绿**；官方守卫 `test_task_traces_to` 也转绿。

**剩余**：第⑦步细拆 `0 个模块已展开 · 1 个失败`；任务树叶数受出处门影响（修复后需重测叶数）。

**B7 关联**：`⚠ 需求→PRD 门: 拿不到需求原文` —— 独立缺陷，未修。

---

### B2 — 缺少可用 Runtime `FIXED（生产已注册）`

- 解除条件：`factory runtime add --id hermes-runtime --type agent`（会写生产数据，需授权）
- **2026-11-21 已执行**（获项目所有者授权）：
  - **生产 `~/.factory/runtimes/runtimes.json` 已注册** `hermes-runtime`（唯一新增项）
  - 正式 CLI 验证三段全过：
    - **发现**：`factory runtime list` → 1 runtimes
    - **选择**：`RuntimeRegistry.resolve_runtime_id()` → `hermes-runtime`
    - **启动**：`factory runtime test hermes-runtime` → **smoke SUCCESS**（真实模型回复 `OK`）
  - 数据变化**严格限定**：仅新增 `runtimes/` 目录 + 1 条 Runtime 记录；
    `executions`/`results` 均为空（smoke 不落库）；Provider 三项 SHA 未变
- ⚠ 边界：**生产 Runtime 已注册 ≠ 生产任务已执行**。
  本轮未获授权执行任何生产任务，隔离环境的 EXR-001 属隔离事实，两者不可混为一谈。

### B3 — 生产项目/交付数据为空壳 `PARTIALLY FIXED（承载能力齐备, 数据仍空）`

**2026-11-21 第四轮调查结论**（沿正式 CLI 逐项核实，只读）：

| # | 检查项 | 结论 |
|---|---|---|
| 1 | Company 有真实生产记录 | ⚠ 有 1 条 `C-d7994c32`，但 **name 为空**（`template=solo`, 无部门） |
| 2 | Organization 能归属 Company | ✅ `factory project org <P> --company <C>` 可用（隔离 root 实测写成功） |
| 3 | Project 能创建/查询/管理 | ✅ `project adopt` / `list` / `show` / `org` / `docs` 全部可用 |
| 4 | Project↔Company↔Org 关系 | ⚠ 机制存在，但**生产 2 个项目 `company_id` 均为空**（未归属） |
| 5 | Repository 能绑定真实项目 | ✅ `project adopt <path>` 实测成功，正确识别语言（python） |
| 6 | Repository 路径真实存在/可访问 | ❌ **`/home/shenl/demo_repo` 是空目录且不是 git 仓库** —— 这是 B3 的实质断点 |
| 7 | 项目元数据唯一权威 | ✅ `org/projects.json`（`project list` 与 `status` 同源，已自述） |
| 8 | 文件/Git 状态/分支可读 | ✅ `factory git status --repo <path>` 实测：真实仓库返回 branch+commit+变更清单；非 git 目录明确报 `not a git repository` |
| 9 | Project↔Plan↔TaskTree 关联 | ✅ 机制成立：`tasktree decompose --project <P>`；当前生产树 0 棵（未拆解） |
| 10 | 隔离/生产 root 边界 | ✅ 清晰：`--root` 隔离（隔离 root 1 项目 vs 生产 2 项目），互不污染 |

**结论：承载能力（机制）齐备，缺的是数据与仓库实体。**
- 断点 1（唯一实质阻断）：`demo_repo` 空目录、非 git 仓库 ⇒ 无法产出/读取真实交付。
- 断点 2：项目未归属 Company；Company 无名称。
- 断点 3：无任务树、无 agent 注册（与 B1/B3 同源）。

**为什么本轮没自动修**：填充生产项目/仓库/归属属**写生产数据**，且本轮授权明确为
"只调查并补齐承载能力，不执行生产项目任务"、不得"为填充数据而伪造"。
修复路径已确认可行（`project adopt <真实仓库>` + `project org`），需项目所有者授权后执行。

---

## 2. 测试与门禁

### B4 — 测试门禁失败 `部分修复 (5 → 3)`

本轮起始实测 `pytest`：**5 failed / 125 passed**（历史报告记 `3 failed/84 passed`，冲突并存）

**本轮已修 2 项**（`test_all_views_authority`、`test_dashboard_authority`）：
- 根因：`cmd_status` 的项目来源只有 `tasks ∪ 任务树`，**完全不读 org 项目库**；而 `dashboard`/`project list` 读 org ⇒ 同一事实两个数（`status=0` vs `dashboard=2`）。
- 修复：`apps/cli/commands.py:cmd_status` 并入 `ProjectStore(root/"org").list_projects()`。
- 验证：隔离根真跑 `status` → 1 个项目，`project list` → 1 个项目，**口径已归一**。

**剩余 3 项（不是产品缺陷，是测试依赖数据丢失）**：

| 失败 | 真实原因（本轮核实） |
|---|---|
| `test_project_detail` | 测试硬跑 `factory project show gym-coach` → **该项目在生产中不存在**。真实项目上四段视图**完整存在**（已实测 `── 项目情况 ──/任务情况/文档情况/团队与能力`） |
| `test_kanban_board` | 断言"三个项目各一屏"，但生产仅 2 个项目（原 4 个，丢失原因未定位） |
| `test_theme` | 断言真彩 ANSI，依赖终端色彩环境；非 TTY 下必然失败 |

> 三者需要**改测试使其自建夹具数据**，而不是改产品。列入路线图 4.5。

---

## 3. 已裁决未实施

| 编号 | 问题 | 状态 |
|---|---|---|
| **P-060** | 密钥解析两套（`resolve_api_key` vs `streaming.load_env`） | OPEN |
| **P-070** | `save_default`/`get_default` 遗留 API（零生产调用者） | OPEN（本轮不动） |
| **P-071** | `enabled=False` 未被默认链尊重 | OPEN（设计已 READY，`usability.py` 未建） |
| **P-072** | catalog DISABLED 静默降级 | OPEN（同上） |
| **P-054** | 默认 Provider 单一权威 | **源码已实施**（17 passed）；**正式安装验证未完成** |
| **E1** | 编排环冷启动未落地 | OPEN |
| **E26** | 工作目录重开即丢 | OPEN |
| **E30** | 产物 ref 悬空（实测 `file:///docs/ux_ui.json`） | OPEN |
| **E31/E32/E33** | 假完成无入口 / 不按缺口拆 / 无端到端验收 | OPEN |

---

## 4. 非主线阻塞

| 编号 | 问题 | 状态 |
|---|---|---|
| **B5** | P-071/P-072 未修（同 §3） | OPEN |
| **B6** | Desktop：`apps/desktop/ui` → `../factory-console/web/frontend/dist` **悬空** | OPEN |
| **B7** | 需求原文缺失时 PRD 门降级放行 | OPEN |

---

## 5. 本轮新登记的观察（不构成阻塞）

| 编号 | 观察 | 影响 |
|---|---|---|
| **N-01** | `factory` 只读命令**也写审计事件**（ADR-0002 规定），本轮调查事件 288→346 | 调查须用 `--root` 隔离 |
| **N-02** | `--root` 能完整隔离 DB/会话/事件/catalog（实测），`HOME=/tmp` 不足 | 隔离方法已确认 |
| **N-03** | `REL-01` 发布服务有代码、**无 CLI 入口**（`factory release` → 没有这个命令） | 发布能力 L1 |
| **N-04** | `provider list` 的 `default` 标记与 `status` 计数口径不一致 | **本轮已修**（并入 org 项目库） |

---

## 6. 本轮新发现并修复的缺陷

### N-05 — `--root` 是假隔离（已修复）

**发现过程**（这是本轮的教训）：在 `/tmp/b1-verify` 配 `timeout_s=900`，`chain` 仍在 355s 报超时。查证发现：
```
隔离根 timeout: 900.0   ← 配置读到了
adapter 实际:   120.0   ← 但没生效
```
**根因**：`kernel/cli._provider_registry()` 用 `LLMControlPlane()` **无参构造** ⇒ 永远读 `~/.factory/providers.json`，**完全无视 `--root`**。

**影响（严重）**：此前所有"隔离环境实测"结论**实际都在读写生产 provider 配置**，隔离是假的。

**修复**：`_provider_registry(root)` 接受 root；9 个调用点全部传导（`kernel/cli` · `chat` · `welcome` · `chain` · `main` 的 `_arch_provider`/`_prod_provider`）。
**测试**：`scripts/test_root_isolation_provider.py` **5 passed**（隔离根 777s vs 生产 120s 分离）。

**遗留教训**：第一次修复只改了 5 个调用点，漏了 `_dispatch_arch` 等 4 处 ⇒ 第二次 E2E 仍失败。**教训：改装配点必须 grep 全部调用者**。

### N-06 — 逐节兜底不认超时（已修复）

`uxui._is_truncated` 只匹配 `truncated`/`finish_reason=length`；`openai request failed: timed out` 不触发逐节 ⇒ 慢模型必然整环失败。
**修复**：新增 `_is_timeout()` 并接入两条失败路径。测试 9 项覆盖。

### N-07 — 执行体在错目录里干活（已修复）

**现象**：`run --plan` 报 SUCCESS，执行体自述"建好后端骨架、npm install 通过、已提交"，
而**项目仓库里一个文件都没变**（产物落到调度器当前目录 / 数据根附近）。

**根因**：`HermesRuntimeAdapter.execute()` 调 `subprocess.run(argv, ...)` **不传 `cwd`**
⇒ 子进程继承调度器进程的当前目录。仓库路径只写在 instruction **文本**里，
适配器只读 `request.input` 键 ⇒ 拿不到。

**修复**（两处）：
- `bootstrap/scheduler_wiring.StoreExecution.create()` 把仓库路径结构化下沉为 `input["project_dir"]`
  （新增 `_project_dir()` 从 org 项目库读 `repo_path`）；同时 `StoreExecution` 构造收 `project_id`
  （原来不传 ⇒ `load_tree` 走全局搜索，可能与回写不是同一份）。
- `adapters/hermes` 新增 `_workdir(request)`，取 `project_dir`/`repo_path`/`repo` 作 cwd；
  路径不存在 ⇒ None（退回老行为，不编路径）。

**验证**：修后同一叶重新执行，仓库里出现真实工程（`.nvmrc` / `tsconfig.json` / `src/` / `dist/` /
`node_modules` 54 包 / git 提交 `a09d410`），`npm run build` exit 0，`GET /health` → 200。

### N-08 — 裁定读不到 ⇒ 停手被当成"没表态"（已修复）

**现象**：执行结果里明写 `verdict=needs_decision`（Agent 说"做不了，要人裁决"），
任务树叶却是 `pending` 且无 needs_decision 标记 ⇒ 无限重跑。

**根因**：`scheduler_pump._verdict_of()` 只认 **dict** 形态载荷。真实链路里
`ExecutionRunOutcome.result` 是 **`ExecutionResult` 对象**（裁定在它的 `.output` dict 里）
⇒ 函数永远返回 `("", "")` ⇒ 下游 `needs_decision/blocked` 分支永不成立。

**修复**：载荷是对象时取其 `.output`（新增 8 行分支）。
**测试**：`scripts/test_execution_closure_regressions.py` 覆盖对象/dict/无表态三形态。

### N-09 — Verification 只有读、没有写入口（已补齐）

**现象**：`factory verification` / `factory evd` 只有 `list`/`get`；`apps/api` 无 verification 路由。
真实产物能生成、能跑测试，却**无法留下一条可追溯的验证事实**。

**关键发现（避免了建第二套）**：`verification_store.materialize_verification()` 与
`evidence_store.materialize_evidence()` **早已是**唯一写入口（P0-F3 / P0-F4），
缺的只是公众入口 ⇒ 只补暴露层，不新建存储。

**实施**：新增 `services/validation/verification_service.py`（业务层，复用唯一 Store）:
- 校验链: Task 属树 → Execution 存在 → Execution↔Task 匹配 → Artifact↔Execution 匹配 → checks 非空
- 跑真实检查: `build` / `command` / `file_exists` / `http` / `pytest` / `syntax`
- 状态**由实际结果算出**（PASS/FAIL/BLOCKED/UNKNOWN）；签名里**没有** `status` 参数，
  CLI 无 `--status`，API 请求体无 `status` 字段 ⇒ 无法伪造 ACCEPTED
- 失败也落盘；幂等按显式 `attempt` 收敛
- CLI `factory verification create` 与 `POST /api/verifications` **调同一个函数**

**状态闭环**：新增 `factory verification trace` 只读投影，把「叶 status（Task SSOT）」与
「验证结论（Run/Record 域）」并排显示 —— 明确 `completed ≠ verified`。
**刻意不回写任务节点**：STEP10 §16 明令禁止「Task 携带第二份 Artifact/Verification 事实」。

**测试**：`scripts/test_verification_service.py` **24 passed**（含关联拒绝 5 项、状态不可伪造 4 项、
幂等/失败持久化、CLI/API 共用、隔离不污染生产）。

### N-10 — HTTP 检查被日志里的 "200" 骗过（已修复）

**现象**：`http` 检查用 `expect in stdout` 子串匹配。真实服务把请求日志打到同一路 stdout，
日志里出现 `statusCode: 200` 之类字样 ⇒ 即使 HTTP 真是 500 也判 PASS。
2026-11-21 上一轮已观察到："Fastify 日志混进 stdout，`200` 出现在末尾"。

**根因**：判定依据是**字符串出现**，不是**真实状态码**。

**修复**：新增 `_extract_http_code()` + `_http_verdict()`：
- 只认两种可信形态：① 独立成行的 3 位码（`curl -w '%{http_code}'` 的典型输出，取最后一个）
  ② `HTTP/1.1 200 OK` 状态行
- 取到码后与 `expect` **逐位比对**；取不到码 ⇒ FAIL（"读不出" ≠ "通过"）
- 命令退出码非 0（curl 连接失败 7 / 解析失败 6）⇒ 直接 FAIL
- **其他检查类型（build/command/pytest）的 `expect` 子串语义保持不变**（有回归测试守着）

**真实三例实测**（隔离 root，安装版 CLI）：
| 场景 | 结果 |
|---|---|
| 真实 Node 服务 `GET /health` → 200 | **PASS** |
| 故意 500 的服务，响应体与日志都塞 "200" | **FAIL**（`实际 HTTP 500 ≠ 期望 200`）|
| 端口无人监听（curl exit 7） | **FAIL**（`Could not connect`）|

**测试**：`scripts/test_http_check_and_policy.py` 内 10 项专测 HTTP 判定（含"日志含200但真实500"）。

### N-11 — 检查集靠人手写，无确定性策略（已补齐）

**现象**：每条 Verification 都要调用方手工写 `--checks-json`。同类任务每次写法不同 ⇒
无法保证"后端任务一定跑了构建+测试"，也没人知道"这次到底验了哪些"。

**实施**：新增 `services/validation/check_policy.py`（**v1.0.0**）：
- 分类**确定性**、不调 LLM：`framework` → `project_type` → `language` → `expected_files` 逐级判定
- 四类规则：backend / frontend / documentation / unknown
- **unknowng 不猜**：`needs_explicit_checks=True`，强制调用方显式给 checks
- **不适用**（如后端没给服务地址时的 http）⇒ 进 `skipped` 并写明原因，**不伪装 PASS**
- **做不到**（如 TS 项目缺 syntax 检查器）⇒ 进 `unsupported`，且**整体结论降级为 INCONCLUSIVE**
- 策略版本与选集结果写进 `detail.policy`（可追溯）
- 执行前可查：`factory verification plan` / `GET /api/verifications/plan`
- 显式 `checks` 优先 ⇒ 天然支持调用方覆盖
- CLI 与 API 共用 `verification_service.preview_checks / create_verification`（有测试守着 API 不得自己实现策略）

**真实实测**：
- Python 项目 auto ⇒ 选 `syntax + pytest`，实际跑 `ast` 与 `pytest`，**PASS**
- Python 项目（环境无 pytest）⇒ pytest 真跑 FAIL（如实记录，不掩盖）
- TypeScript/Fastify 项目 auto ⇒ 选 `command + build` 真实通过，但因 TS syntax 检查器缺失
  ⇒ 结论 **INCONCLUSIVE**（两项都 PASS 也不许升级为 PASS）
- unknown 元数据 ⇒ 拒绝并报"需显式提供 checks"

**仍缺**：markdown 链接检查器未实现（已登记为 unsupported，不静默跳过）。

### N-12 — Markdown 链接检查缺实现（已补齐）

**现象**：`check_policy` 的 documentation 规则把链接检查登记为 `unsupported`
（"当前检查器集里没有链接可用性检查实现"）⇒ 文档类项目永远给不出链接结论。

**实施**：新增 `services/validation/markdown_links.py`，基于既有依赖 `markdown-it-py` 4.2.0
（不手写正则 —— CommonMark 的代码块/转义/引用式链接边界手写必错）：
- 检查范围：本地相对链接、绝对路径链接、图片引用、文件引用、标题锚点
  （GitHub slug + `<a name="x">` 显式锚点 + 同文件 `#锚点`）
- **代码块（围栏/缩进）与行内代码里的链接不算链接**（markdown-it 只产出 code token，天然满足）
- 记录 `文件路径 + 行号 + 原始链接 + 结论 + 原因`
- **外部 URL 与本地分离**：默认不探测；网络不可达判 **UNKNOWN**，绝不判"链接无效"
- 四种结论严格区分：PASS / FAIL / UNKNOWN / INCONCLUSIVE
- 不支持的语法（`[[wiki]]`、属性列表、未知 scheme）→ 进 `unsupported` 且**结论降为 INCONCLUSIVE**
- 接入 `check_policy` documentation 规则（不再是 unsupported）

**修掉的实现缺陷**（都是实测抓到的）：
1. 行号全落成第 1 行 —— markdown-it 的子 token 不带 `map`，必须取父 inline 的 `map[0]+1`
2. 图片记录丢失 —— `image` token **自己也带 children**（alt 文本），
   必须先判 `link/image` 再判 `children`，否则被当容器跳过
3. `data:` URI 被误当本地路径 —— scheme 判定必须用正则匹配 `^[a-z][a-z0-9+.-]*:`，
   不能用"以 / 或 ./ 开头才算本地"

**真实 E2E**（隔离 root，安装版 CLI）：
| 场景 | 结论 |
|---|---|
| README 全对（相对链接+锚点+图片） | PASS |
| 追加坏链接 + 坏锚点 | FAIL（`README.md:11` 逐条列出 raw + 原因）|
| 外部链接（默认不探测） | UNKNOWN（不算无效）|
| 代码块里的 `[假链接](missing.md)` | 不进记录 |

**测试**：`scripts/test_markdown_links.py` **28 passed**。

### N-13 — 前端 syntax 判定过于乐观（已收紧）

**现象**：原实现对前端语言一律把 syntax 记 `skipped`（"由 build/类型检查覆盖"），
但**没验证 build 是否真的存在** ⇒ 无工具链的项目会被默认为"已覆盖"。

**本轮调查结论（实测）**：TypeScript 项目的 `build` 就是 `tsc -p tsconfig.json`，
故意写 `const x: number = "s"` 会被 build 抓成 `error TS2322` ⇒ **类型+语法确由 build 覆盖**，
不应重复实现第二套 TS 检查器。Vue/Svelte/React 同理由各自编译器承担。

**收紧**：只有当项目**确实有 build 或 test 命令**时 syntax 才记 `skipped`；
两者皆无 ⇒ 记 `unsupported`（真缺口，不假设通过）。非前端语言（如 elixir）一律 unsupported。

**测试**：`test_http_check_and_policy.py` 新增 7 项覆盖各前端框架 × 有无工具链。

### N-14 — 能力验证只覆盖三种能力，`discovered` 层仍恒 UNKNOWN

**现状**：`verified` 层已接真实调用记录（chat / streaming / tool_calling）。
但它**只回答"这三种能不能用"**，不回答"这个 provider 到底提供了哪些模型"。

**真实缺口**：`discovered` 层不主动请求 `/v1/models` ⇒ 永远 UNKNOWN。
后果：`providers.json` 里手写的模型名可能与 provider 实际提供的模型不一致，
而系统无法发现（一致性检查 `model consistency` 只比 providers.json vs models.json，
比的是两个本地文件，不是 provider 的**真实**模型清单）。

**修法**：接入 `/v1/models` 并落证。需要明确授权（会对外发起 GET 请求），本轮未做。

### N-15 — 能力验证未覆盖结构化输出（json_object / json_schema）

`chat` 验证只检查 content 非空。模型能否真的遵守 JSON Schema 未验证。
对依赖结构化输出的场景（工厂内部大量使用），这是能力盲区。

### N-16 — 生产 root 尚无任何模型能力验证记录

生产 `~/.factory` 的 ver 记录数为 **0**。原因是本轮授权明确禁止写生产数据
（"不修改生产 Provider、Model、Secret 或其他生产数据"）。
⇒ `factory model capabilities deepseek-flash` 在**生产**上仍报 verified 全 UNKNOWN。

**这是如实反映，不是缺陷伪装**：确实还没在生产上验过。
用户的下一步只需一条命令即可（`factory model verify deepseek-flash --provider deepseek --capability all`），
但会写生产 verification/evidence 记录，需明确授权。

### N-16 — 【已闭环】生产模型能力验证

生产 `~/.factory` 现已写入 6 条有效能力验证（chat/streaming/tool_calling/json_mode/
json_prompt + structured_output 的 INCONCLUSIVE），全带 ver-* 与 EVD-*。
SHA 三文件未变。

**新发现（本轮，未修）**：`deepseek-flash` 不在生产 `models.json` 里
（`providers.json.models` 有它）。后果：`factory model capabilities deepseek-flash`
在生产报「模型不存在」，尽管验证记录确实存在、能力确实验过。
根因是本轮授权禁止修改 models.json ⇒ 未修，需授权后才能补登记。

### N-17 — DeepSeek 不支持 JSON Schema constrained output

**实测**（真实调用，非推断）：

```
response_format={"type":"json_schema",...}  →  HTTP 400
"This response_format type is unavailable now"
```

`response_format={"type":"json_object"}` 可用，但**要求 prompt 含 "json" 字样**，
否则 400 "Prompt must contain the word 'json'"。

**影响**：任何依赖 Schema 强约束的场景（工厂内部大量使用结构化输出）
在 DeepSeek 上**只能靠 prompt 约束 + 事后校验**，没有服务端保证。
⇒ 这类场景要么降级到 prompt+校验，要么换用支持 json_schema 的 Provider。

**当前处理**：`structured_output` 如实记 INCONCLUSIVE + `error_category=unsupported`，
不伪装 PASS，也不冤枉成 FAIL。

### N-18 — 生产 models.json 与 providers.json 模型清单不一致

`providers.json.models` = [deepseek-flash, deepseek-v4-pro]
`models.json` 中 deepseek 名下 = [deepseek-v4-pro, deepseek-v4-flash, deepseek-chat, deepseek-reasoner]

两边不对称：主力 `deepseek-flash` 缺元数据，`deepseek-v4-flash`/`deepseek-chat`/
`deepseek-reasoner` 又不在 providers.json 里。
`model consistency` 会报 gap。修它需要写 models.json，本轮未授权。

---

### N-16 / N-18 调查结论（2026-11-21，同一根因）

**是同一根因**：Model 注册这一侧缺失，不是 Provider 配置错误。

#### 真实调用链（代码证据）

| 读取者 | 读什么 | 用途 |
|---|---|---|
| `control_plane.py:489/504/564/580` | providers.json `.models[0]` | 运行时选默认模型 |
| `integration.py:79-80` | providers.json `.models[0]` | 集成层选模型 |
| `config/provider.py:300` | providers.json `.models[0]` | 权威模型回填 |
| `config/provider.py:_warn_model_not_in_catalog` | **models.json** | L2 一致性告警 |
| `router.py:153` | **models.json** | 只给 model 时反查 provider |
| `router.py:250` | **models.json** (`suggest()`) | L4 系统推荐 |
| `management.model_capability_report` | **models.json** | 报"模型不存在" ← N-16 现场 |

**关键**：`providers.json.models` 与 `models.json` **互相没有外键**，只靠 `model_id` 字符串对应。
所以「Provider 声明了」≠「Model 已注册」。这是设计如此。

**Verification 关联方式**：`verification_store` 记录**不含** model_id 字段，
模型关联只存在于 `detail.provider_id` / `detail.model_id`（纯 JSON 内嵌，无外键校验）。
⇒ 注册 Model 后历史验证**立刻可见**，无需迁移、无需回填。

#### 本轮修掉的两个真实缺陷

**① `model register` 整条覆盖，静默销毁元数据**

实测：先注册带 `capabilities=[chat,code] context_window=1048576`，
再注册一次不带任何元数据 → `capabilities=[]`、`context_window=None`。
用户只想「确保它注册了」，结果把元数据抹了。

修复：改为**保守合并**——已存在则保留原值，只覆盖显式给出的字段。

**② CLI 未给 `--capabilities` 时传空列表**

这是 ① 的必然触发器：`str(None or "").split(",")` → `[]` → 被当成「清空能力」。
修复：未给时传 `None`（= 不动）。

**③ 一致性检查只查一个方向**

原来只报「Provider 声明了但 models.json 没元数据」，
漏掉「models.json 注册了但 providers.json 没声明」。
生产实测有 5 条：`claude-sonnet-4`、`deepseek-chat`、`deepseek-reasoner`、
`deepseek-v4-flash`、`gpt-4o`。已补 `orphans` / `orphan_count` / `consistent`。

**④ 注册时改挂 Provider 会静默破坏归属**

原来 `register("shared", provider="ollama")` 直接覆盖先前 `provider="deepseek"`
⇒ 历史验证的归属语义被悄悄改掉。现在响亮拒绝，要求先 remove。

#### 生产实测全貌（隔离 root 复制的生产数据）

```
providers.json 声明 3 个模型 · models.json 登记 6 个

⚠ 2 个模型缺少元数据:
    ollama-local   qwen3.5:9b
    deepseek       deepseek-flash        ← N-16

⚠ 5 个模型已登记但未在 providers.json.models:
    anthropic      claude-sonnet-4
    deepseek       deepseek-chat
    deepseek       deepseek-reasoner
    deepseek       deepseek-v4-flash
    openai         gpt-4o
```

#### 状态

代码已修复（464 passed）。安装版已验证。**生产未修**——本轮禁止改生产 models.json，
需要单独授权（见下方迁移步骤）。

---

### N-16 生产修复已执行（2026-11-22 02:44 CST）

**授权范围**：仅注册 `deepseek-flash`。不含 `qwen3.5:9b`，不含 5 个 orphan 的处理。

```
备份:  ~/.factory/models.json.bak-20261122-024420
修复前 SHA: 9e42058daf219dd42c4482a7c1720b7ee59d9a8aefc03b943eac750a9540e320  (6 models)
修复后 SHA: 43bf61fc879fabc5bdb3bbd0061b28dc7f51ef659eebf5a1245c614fa714937e  (7 models)
```

**JSON 差异（纯新增，唯一一处）**：新增 `deepseek-flash` 条目
（provider=deepseek, capabilities=[chat,code,reasoning,tool_use], context_window=1048576）。
无任何既有条目被修改。

**验收结果**

| 项 | 结果 |
|---|---|
| 6 条有效验证记录可查 | ✓ chat/streaming/tool_calling/json_mode/json_prompt PASS，structured_output INCONCLUSIVE |
| 不新增重复 Model | ✓ 6 → 7，只多 deepseek-flash |
| Verification/Evidence 未变 | ✓ 9 条 ver、9 个 EVD，含 3 条历史过期记录原样保留 |
| Provider 配置/默认模型未变 | ✓ providers.json SHA 未变，fallback_chain=['deepseek','ollama-local'] |
| models.json 只加目标记录 | ✓ diff 仅一处新增 |
| 5 个 orphan 保留 | ✓ 仍在，运行时行为未变 |

**N-18 现状**（修复后的真实全貌）：
```
providers.json 声明 3 · models.json 登记 7
⚠ 1 个缺元数据:  ollama-local / qwen3.5:9b      ← 待授权
⚠ 5 个 orphan:    claude-sonnet-4, deepseek-chat, deepseek-reasoner,
                  deepseek-v4-flash, gpt-4o      ← 已裁决保留、不启用
```

### 架构规则：四态必须独立（2026-11-22 项目所有者裁决）

| 状态 | 含义 | 当前实现 |
|---|---|---|
| **Registered** | 已登记模型元数据（models.json） | `model list` 可见 |
| **Provider Declared** | Provider 声明提供该模型（providers.json.models） | `capabilities.declared` |
| **Runtime Available** | 实际运行时可以调用 | 由 providers.json 决定，**与 Registered 无关** |
| **Capability Verified** | 指定能力有有效验证证据 | `capabilities.verified`（含过期判定） |

铁律：
- Registered ≠ Runtime Available（5 个 orphan 就是活例子：有元数据，运行时不会被选中）
- Provider Declared ≠ 真实调用成功（declared 只看配置文件）
- Runtime Available ≠ Capability Verified（能调 ≠ 验过）
- 历史 PASS ≠ 当前有效（套件/Schema/配置指纹变了就过期）

**这四态不是四个 flag，而是四个不同来源的事实**，代码里分别从
models.json / providers.json / 运行时选择器 / verification_store 读取，不得互相推导。

---

### N-14 Provider Model Discovery —— 已实现（2026-11-22）

**能力**：`GET <base_url 去掉 /chat/completions>/models`，解析、落观察日志、三方对照。只读。

**真实发现（生产配置，隔离 root 执行）**：
```
GET https://api.deepseek.com/v1/models  http=200  0.1s
发现 2 · 声明 2 · 登记 5   存在差异
⚠ 已登记但 Provider 未返回: deepseek-chat, deepseek-reasoner, deepseek-v4-flash
```

⇒ 这给 N-18 补上了决定性证据：那 3 个 deepseek 模型**不是**"Provider 有但我们漏配"，
而是 Provider 根本不提供。它们留在 models.json 里是纯元数据孤儿。

**另一方也确认了**：Provider 返回的正是 `deepseek-flash` + `deepseek-v4-pro`，
与 providers.json.models 完全一致 ⇒ 声明侧是准确的。

**错误分类矩阵**（全部用本地桩验证）

| 情形 | error_category | 说明 |
|---|---|---|
| 200 + 有效 | `""` (ok) | 成功 |
| 401 / 403 | `auth` | key 无效或无权限 |
| 404 | `not_found` | 接口不存在 |
| 429 | `rate_limit` | 被限流 |
| 5xx | `server` | Provider 服务端错误 |
| 连不上 | `network` | 网络故障 |
| 超时 | `timeout` | 显式区分于 network |
| 非 JSON | `bad_json` | 响应解析失败 |
| 缺 data / data 非数组 | `no_data` | 形状不符 |
| 有条目但无可用 id | `bad_format` | 结构对但读不懂 |
| 禁用/缺 base_url/缺 key | `config` | 无法发起 |
| 空列表 | **ok（不是错误）** | Provider 确实一个都不给 |

**关键行为**
- 失败**不抹掉**上一次成功（`latest_observation` 返回上次成功 + `superseded_by_failure=true`）
- 从未发现 ≠ 发现为空 ≠ 发现失败（三种状态分开）
- 重复 id 如实报 `duplicates`，不静默去重
- append-only，历史永不覆盖
- **零副作用**：有测试断言发现前后 models.json / providers.json 字节完全一致

**存储裁决**：不新建 Store 类，不复用 Verification/Evidence（它们强绑 verification_id，
发现不是验证）。复用 UsageStore 的观测文件范式 → `<root>/providers/model_discovery.json`。

**测试**：`test_model_discovery.py` 30 passed；全量 **494 passed / 0 failed**。

---

### N-14-A Discovery comparison 未持久化 —— 已修复（2026-11-22）

**根因**：`_record()` 先 `_append_log(rec)` 落盘，**之后**才算 `comparison` 并只拼进返回值。
⇒ CLI 当场有四组差异集，历史文件里没有。

**修复前调用顺序**
```python
rec = {...}
if raw: rec["raw_response"] = ...
_append_log(root, rec)                      # ← 先落盘
comparison = None
if status == "ok":
    comparison = _compare(...)              # ← 后计算
return {**rec, "comparison": comparison}    # ← 只进返回值
```

**修复后**
```python
rec = {...}
if raw: rec["raw_response"] = ...
if status == "ok":
    rec["comparison"] = _compare(root, pid, discovered, cfg["models"])
else:
    rec["comparison"] = None                # 失败明确写 None
_append_log(root, rec)                      # ← 一次性原子追加
return rec
```

计算逻辑仍只有 `_compare` 一处，未复制规则。

**旧记录兼容**：`list_discoveries` 对缺 `comparison` 键的记录标
`comparison_missing=true` + `comparison_note`，**绝不用当前 Registry 补算**。
`latest_observation` 沿用同一标记。

**生产实况**：`DSC-c94e2a5523` 保持原样（仍无 comparison 键），
SHA `6341a8e0...fb8f` 未变，查询时如实标注"该记录早于对照持久化修复"。

**测试**：`test_discovery_comparison_persistence.py` 19 passed；
全量 **513 passed / 0 failed**。安装版 wheel 1,745,980 已验证。

---

### N-20 / P-069 / P-071 —— Routing P0 修复（2026-11-22）

#### N-20：ModelCatalog 可选择 Provider 未声明的 Model

**根因**：`model_catalog.py:suggest()` 只过滤 `m.enabled` + `_provider_enabled()`，
**从不检查 model 是否在 `providers.json[provider].models` 里**。
生产实测：`models.json` 有 5 个 deepseek 模型，`providers.json` 只声明 2 个，
却选出 `deepseek-v4-flash`（Provider 不提供）⇒ 真实调用必被拒。

**业务裁决**：`providers.json.models` = 运行时可选择集合；`models.json` = 元数据目录。
**Registered ≠ Provider Available。**

**修复**（`model_catalog.py`）：
- 新增 `_is_declared(provider_id, model_id)` — 唯一判据
- `suggest()` 增加声明过滤（排序前）
- 新增公开 `provider_declares()` / `declared_models()` 供 Router 显式拒绝
- `control_plane is None`（独立构造）→ 保持旧行为，docstring 明确标注为兼容分支

**Router（`router.py` L1）**：显式给的 model 也校验归属，不属于则 `UserExplicitError`，
**不静默替换**。

**实测**：修前 `deepseek / deepseek-v4-flash`（孤儿、Provider 不提供）；
修后候选仅 `deepseek-v4-pro`、`deepseek-flash`；三个孤儿已在 suggest 中消失。

#### P-069：Exec Kernel 默认 Provider 绕过调用方 root

**根因**（`kernel/cli.py:113`）：
```python
return _import_llm_control_module().LLMControlPlane().selected_provider_id() or "anthropic"
```
① **无参构造** ⇒ 永远读 `~/.factory`，无视 `--root`
② `or "anthropic"` ⇒ 配置不可用时静默换 provider

**修复**：
```python
def _default_provider_id(root=None) -> str | None:
    plane = mod.LLMControlPlane(Path(root) / "providers.json") if root else mod.LLMControlPlane()
    return plane.selected_provider_id()     # 无隐式兜底
```
调用点 `cli.py:264` 改为 `_default_provider_id(root)`，并把 `None` 转成明确错误
（`no usable provider: …`）。

**保留**：`_provider_registry` 里 `if pid == "anthropic":` 的**适配器分支**
（显式选 anthropic 仍合法，那是用户意图，不是隐式默认）。

**顺带修复**：原来 provider 不存在/被禁用一律报 `provider not found`，
现在区分 `已禁用（factory provider enable 启用）` 与 `不存在`。

#### P-071：展示层混淆 configured default 与 selected runtime

新增 `ControlPlane.default_provider_status()`，并列返回：
```
configured_default / configured_default_enabled / configured_default_key_ok
selected_runtime / default_in_use / diverged / fallback_chain / reasons
```
`default_provider_id()` 的返回语义**不变**（仍是配置声明，不看可用性）。

#### 测试

`test_routing_p0_fixes.py` **27 passed**；全量 **540 passed / 0 failed**。
安装版 wheel 1,748,248 已验证：全禁用 → `no usable provider`；多 root 不交叉；无隐式 anthropic。

#### 本轮发现但未修（超范围，需裁决）

**R-01 路由模型与执行模型不一致**：
```
Router.route()             → deepseek / deepseek-v4-pro
resolve_runtime_config()   → deepseek / deepseek-flash   ← 固定取 models[0]
```
执行侧不采用 Router 选出的 model。属于 P-056「两条调用栈」的同一族问题，
本轮未授权，待单独处理。

**R-02 空 fallback_chain 时 selected 仍自动补全**：
`default_provider_id()` = None（正确），但 `selected_provider_id()` 返回第一个
enabled+key 的 Provider（`fallback_order()` 的历史语义：链空 = 不限制）。
P-054 测试只覆盖前者。是否收紧需产品裁决，本轮未动。

---

### R-01 路由决策与执行不一致 —— 已修复（2026-11-22）

#### 根因（重新定位）

上一轮报告说「Router 选 v4-pro、resolve_runtime_config 返回 flash」，**但前提被证伪**：
`LLMRouter` 当时**零生产调用者**，真实执行路径从不调它，一直用 `models[0]`。
所以这不是「决策在传递中丢失」，而是「**路由层从未接入任何执行路径**」。

#### 修改文件

| 文件 | 改动 |
|---|---|
| `contracts/llm/routing.py` | 扩展 `RouteDecision`：+`routing_policy` / `decision_id` / `fallback_detail`；+`to_model_choice()` / `to_dict()` / `with_decision_id()` / `new_decision_id()`。**保持纯 dataclass** |
| `router.py` | `route()` 返回 `RouteDecision`（原 `ModelChoice`）；新增 `_walk_layers` 记录逐层结果；新增 `_current_policy_id()`（策略标识由实际实现推导） |
| `control_plane.py` | `select_decision()` 改为**委托** `LLMRouter`（删除自带的第二套 L1/L5）；`resolve_runtime_config(pid, model_id=)` 支持显式 model + 归属校验 |
| `kernel/cli.py` | 新增 `_route_for_execution()`；`cmd_exec_run` 先路由再装配；`input` 传 `model_id`/`decision_id`/`routing_policy` |
| `streaming.py` | `resolve_direct_provider(root, pid, model_id=)` + 归属校验；`stream_chat` 传 `model` |
| `complete_text.py` | 改走 `LLMRouter.route()`，用决策的 model |
| `adapters/hermes.py` | 子进程注入 `--provider X -m Y`（hermes 正式 flag） |

#### 执行期 Fallback 明确不实现

`fallback_from` **只记路由层级降级**（如 L1–L3 未命中→L4 命中），
`fallback_detail` 记逐层未命中原因。**不记执行期失败**。
`fallback_order()` 只是候选顺序，**不是**已实现的自动重试。
执行期 Retry 单独立项（需 Retry Policy / 失败分类 / 尝试记录）。

#### 验证

`test_r01_routing_execution.py` **26 passed**（含 HTTP 请求体捕获）；
全量 **566 passed / 0 failed**。安装版 wheel 1,753,572 已验证。

关键证据（请求捕获，非只看返回值）：
```
构造 models[0]=m-first，但 L4 因成本选 m-second
→ route().model_id == "m-second"
→ 真实 HTTP 请求体 {"model": "m-second"}   ← R-01 已闭环
```

---

### R-01 六层统一路由 —— 实施完成（2026-11-22）

#### 修改文件

| 文件 | 改动 |
|---|---|
| `contracts/llm/routing.py` | `ROUTE_LAYERS` 五→六；`RouteLayer` +`RUNTIME_DEFAULT`；+`LEGACY_LAYER_MAP` / `parse_layer_strict()` / `is_legacy_layer()`（历史层标不重解释） |
| `router.py` | `route()` +`runtime_default` 参数；`_walk_layers` 六层（Project 提到 Agent 前）；+`_layer_runtime_default()`；+`_pick_model_for_provider()`；L2 改读 **OS 项目目录** + 双 schema；L5 明确用 `suggest()` 并记排序真相；L6 不再用 models[0]；`ROUTER_POLICY_VERSION` 1.0→2.0；+`factory_root` |
| `commands.py` | `_resolve_execution_provider` 改走统一路由；+`_route_for_task()` / `_provider_context_from_decision()`；input 注入 provider_id/model_id/decision_id/routing_policy |
| `serve.py` | `_pick_route` 全量重写走 `LLMRouter`；+`RoutingRejected` → 400；删 `list_providers()`/`mods[0]` 遍历 |

#### 六层与证据

| 层 | 来源 | 跳过条件 | 证据 |
|---|---|---|---|
| L1 Explicit | 调用方参数 | 未给 | `test_l1_*` |
| L2 Project | `<root>/projects/<pid>/project.yaml` 的 `llm.routing`（新）或 `runtime_preferences`（旧） | 无该文件/无配置 | `test_l2_*` |
| L3 Agent | `<root>/agents/<id>/agent.yaml` 的 `llm.routing` | 无策略文件 | `test_l3_*` |
| L4 Runtime | `metadata.default_provider` > 顶层 `provider` | 均未声明 | `test_l4_*`、`test_runtime_metadata_beats_toplevel` |
| L5 System | `ModelCatalog.suggest()` | 无 catalog/无候选 | `test_l5_uses_suggest_not_models_zero` |
| L6 Fallback | `selected_provider_id()` + 声明集合选 model | 无可用 provider | `test_l6_fallback` |

#### 关键证据（请求捕获）

```
构造 models[0]=a-first（贵）+ a-second（便宜）
→ L5 决策 a-second
→ 真实 HTTP 请求体 {"model":"a-second"}      ← 不是 models[0]
```
生产配置实测：L5 → `deepseek/deepseek-v4-pro`，而 `models[0]=deepseek-flash`。

#### 未做（按裁决）

执行期自动重试；R-02 空 chain 语义；`gateway.complete()` 的 extra_body 缺口（**P-055 / P-068**，不是 P-056）。

---

### F1 ProviderSelector 遗留调用者核查（2026-11-22，**只调查未修**）

#### 调用者矩阵（全部 grep 命中，逐条核实）

| 调用点 | 类型 | 走业务执行? | 有独立决策能力? | 绕过 LLMRouter? |
|---|---|---|---|---|
| `commands.py:770` `_cmd_workflow_run_auto` | **生产**（`workflow run --auto`） | **是** | **是**（选 Provider，无 Model） | **是** ✗ |
| `commands.py:1446` `provider recommend` | 生产（诊断） | 否（只输出推荐） | 是 | 不适用（诊断） |
| `commands.py:3606` `_open_product_generator` | 生产（`product generate`） | **是** | **是**（CostAwareSelector） | **是** ✗ |
| `commands.py:1798` `run --plan` | 生产 | 是 | **已改为 Router** ✓ | 否 |
| `selector.py:265` `CostAwareSelector.__init__` | 内部复用 | — | 是（复用四层链） | 是 |
| `dashboard/collector.py:695` | 生产（面板展示） | 否 | 是 | 不适用 |
| `bootstrap/demo/markpad.py:112` | demo 替身 | 否 | mock | 不适用 |
| `providers/__init__.py` 导出 | 公共 API | — | — | — |

#### 两条真实绕行路径（证据）

**① `workflow run --auto`**
```
commands.py:769  provider_context = _provider_context_from_selection(
                     _resolve_provider_selection(ctx, task=task))
commands.py:781  _provider_carrier_adapters(ctx, provider_context, logger)
```
`ProviderContext.model` 来自 `integration.py:80 selection.provider.models[0]`（`models[0]`）。

**② `product generate`**
```
commands.py:3612  selector = CostAwareSelector(...)
generation.py:512 recommendation = self._selector.recommend(requirement, explicit=explicit)
generation.py:525 return recommendation.provider_id, recommendation
generation.py:292 request = ProviderRequest(prompt=..., metadata=...)   # ← 无 model
adapters/hermes.py:144  model = request.model or DEFAULT_MODEL          # "hermes-default"
```

#### 关键发现：这两条路径的 model 根本不来自任何选择器

`ProviderCarrierAdapter.execute()`（`integration.py:153-155`）只把 `model` 写进**审计事件**：
```python
request = carry_provider_input(request, self._context.provider_id)   # 只注入 provider_id
model = self._context.model                                          # 仅用于事件
```
`carry_provider_input()` 的文档明写「**不改模型**」。

⇒ 执行体（hermes 子进程）拿到的仍是它自己的配置。**这两条路径连 `models[0]` 都没真正传到执行层** —— 比 R-01 修的 `run --plan` 更彻底地绕开。

#### 当前状态

- 未修改（本轮只核查）
- 根因与 R-01 同族（第二套决策权威 + model 不贯穿），但要修它需要另立范围

#### 建议

**不 deprecated**——它们仍在业务路径上且会真正发起执行。
下轮需单独授权：把 `workflow run --auto` 与 `product generate` 收敛到 `LLMRouter`，
并把 `model_id` 注入 `ExecutionRequest.input`（hermes adapter 已支持读）。

---

### F4 System Model Recommendation Policy v1（2026-11-22，固化记录）

**位置**：`model_catalog.py::ModelCatalog.suggest()`，由 `router.py::_layer_system_recommendation`（L5）调用。

#### 过滤条件（顺序）

1. `m.enabled is True`
2. `_provider_enabled(m.provider_id)` —— Provider 必须 enabled（有 control_plane 时）
3. **`_is_declared(provider, model)`** —— 必须在 `providers.json[provider].models`（N-20）
4. `provider_id=` 定向（可选）
5. `required_capabilities` 全部命中（`all(c in m.capabilities)`）
6. `max_cost_per_1k`：`cost is None` **放行**（视为未知而非免费）；有值则 `<=` 上限
7. `min_context_window`：`(context_window or 0) >= 下限`

#### 排序（`scored.sort`，完全确定性）

```python
key = (-能力命中数, _cost_key(model_id), model_id)
```
| 键 | 说明 |
|---|---|
| 能力命中数 ↓ | 严格过滤下**恒等**（因为 5 已要求全命中）⇒ **实际不参与排序** |
| 成本 ↑ | `_cost_key` = `cost.input_per_1k`；**缺失 → `float("inf")`（排最后）** |
| `model_id` ↑ | 字典序，唯一兜底确定性 |

#### 结论（必须如实表述）

**当前排序实质是「成本升序」，不是综合最优评分。**
- 没有质量分、没有延迟分、没有实测性能分
- `min_quality` 参数**存在但未参与过滤**（docstring 明写「v1 无模型级质量分，「Router 阶段接入」—— 至今未接入）
- `score` 字段在有 required_capabilities 时恒为 `1.0`（全命中），无要求时 `None` ⇒ 不具区分度

#### 成本缺失的处理（可能有害）

`cost.input_per_1k is None` → `+inf` → **排最后**。

**生产实测（隔离 root 复制生产数据）**：
```
deepseek / deepseek-v4-pro   cost=0.00055  key=0.00055
deepseek / deepseek-flash    cost=None     key=inf
```
⇒ `v4-pro` 排第一**正是因为它的费率已知**，而 `flash` 的费率是 `null`。

**根因**：`deepseek-flash` 是在 N-16 修复时用
`factory model register deepseek-flash --provider deepseek --capabilities ... --context-window 1048576`
注册的，**没有给 `--input-cost` / `--output-cost`** ⇒ `cost.input_per_1k = null`。
当时我在报告里写过「cost 字段被写成 null，是真实状态不是缺陷」—— 现在看，
它**确实造成了实质影响**：让 flash 在 L5 排序里被系统性排到最后。

**这不是排序算法的缺陷**（算法按文档工作：缺失成本排最后），
而是**元数据不完备**导致的排序偏移。修法有二：
① 补 `deepseek-flash` 的费率（改生产 models.json，需授权）
② 或修改算法把 `cost=None` 当作中性（改算法，本轮禁止）

**当前状态：未修，如实登记。**

#### 未参与决策的因素

- 模型质量（quality）
- 延迟 / 吞吐
- 实测成功率（usage 数据里没有按模型聚合）
- 任务类型语义（`task_type` 未传入 `suggest()`）
- 上下文长度是否够（仅当显式传 `min_context_window`）

#### 建议

不改算法（本轮禁止）。但需下轮裁决：
1. 是否把 `cost=None` 从「排最后」改为「同等对待 / 显式未知」——当前会隐性惩罚无费率模型
2. 是否接入 `min_quality`
3. L5 是否该传 `task_type` 做能力筛选

**当前状态：已固化记录为 Policy v1，未修改。**

---

### F2 编号修正（2026-11-22）

原报告把 `gateway.complete()` 的 extra_body 缺口写成了「P-056」。**编号错误**，已修正：

| 编号 | 正确含义 |
|---|---|
| **P-055 / P-068** | `gateway.complete()` 缺少 `extra_body` 参数支持 |
| **P-056** | 两条 LLM 调用栈（`stream_chat` vs `gateway.complete`）及 Request Contract 统一 |

两者相关但**不是同一问题**：P-055/P-068 是单点能力缺口，P-056 是架构双栈。

---

### F1 业务执行路由收敛 —— 已修复（2026-11-22）

#### 修改文件

| 文件 | 改动 |
|---|---|
| `integration.py` | `carry_provider_input()` 接受 `model_id`/`decision_id`/`routing_policy`；`ProviderContext` 加这三字段；`ProviderCarrierAdapter.execute` 注入完整决策 |
| `commands.py` | `workflow run --auto` 改走 `_route_for_task` + `_provider_context_from_decision`；`_open_product_generator` 接受 `explicit_provider` |
| `generation.py` | `ProductGenerator` 加 `router_decision`；`_select` 优先用路由决策；`ProviderRequest.model` 取决策 model；加 `_model_for()` |

#### 两条路径的修复前后

```
① workflow run --auto
  before: _resolve_provider_selection → ProviderContext.model=models[0]
          → carry_provider_input 只注入 provider_id（不改 model）
          → 执行体用 DEFAULT_MODEL="hermes-default"
  after : _route_for_task → RouteDecision
          → carry_provider_input 注入 provider_id+model_id+decision_id+routing_policy
          → HermesRuntimeAdapter._route_hint → argv `--provider X -m Y`

② product generate
  before: CostAwareSelector.recommend → 只有 provider_id
          → ProviderRequest 无 model → DEFAULT_MODEL="hermes-default"
  after : router_decision.model_id → ProviderRequest.model
          → metadata 带 decision_id / routing_policy
```

#### 测试

`test_f1_f4_routing_convergence.py` **23 passed**（含 HTTP 请求体捕获、decision_id 贯穿、L1 优先、非法失败关闭）。

---

### F4-① DeepSeek 费率预览（**未改生产，等授权**）

**官方来源**：https://api-docs.deepseek.com/quick_start/pricing/ （2026-11-22 抓取）

| 项 | deepseek-flash | deepseek-v4-pro |
|---|---|---|
| 输入（缓存命中）峰值 | $0.006/1M | $0.044/1M |
| 输入（缓存未命中）峰值 | **$0.30/1M** | **$1.32/1M** |
| 输出峰值 | **$1.20/1M** | **$3.96/1M** |

**单位**：`ModelCost` = USD / **1K** tokens ⇒ 每 1M 价 ÷ 1000。

**口径**：取**峰值 + 缓存未命中**（最贵情形）⇒ 成本估算偏高，保守。

**生产 JSON 变更预览**
```json
deepseek-flash:
  before: {"input_per_1k": null,   "output_per_1k": null}
  after : {"input_per_1k": 0.0003, "output_per_1k": 0.0012}

deepseek-v4-pro:
  before: {"input_per_1k": 0.00055, "output_per_1k": 0.00219}
  after : {"input_per_1k": 0.00132, "output_per_1k": 0.00396}
```

**旧值来源（已查清）**：`deepseek-v4-pro` 的 0.00055/0.00219 来自
`gateway.py:_MODEL_PRICES["deepseek-v4-pro"] = (0.55, 2.19)`，
而该值注释为「Pro 档」，实际与 `deepseek-reasoner`（R1 官方价）**完全相同**
⇒ 是**照抄 R1 旧价**，不是 v4-pro 真实费率。

**已知局限**
- `ModelCost` 只有两个标量字段，**无法表达**缓存命中/未命中差异与峰谷动态价
- 单值只能代表一种口径；本次取峰值，实际账单会低于估算
- 不把峰谷动态价格伪装成固定精确费率

**⚠ 补充费率的实际影响（隔离 root 实测）**
```
现状（flash cost=null）: v4-pro(0.00055) 优先，flash(inf) 垫底
补费率后               : flash(0.0003) 优先，v4-pro(0.00132) 第二
```
⇒ 补费率会让 L5 从 `v4-pro` 切到 `flash`（flash 本来就便宜 4.4 倍，
之前只是因 `null` 被排到最后）。**这是正确行为，但是可见的行为变更。**

**状态：未改生产，等待授权。**

---

### F4-② task_type 接入 L5 —— 已实现（2026-11-22）

**映射表**（`router.py::TASK_TYPE_CAPABILITIES`，复用 models.json 现有 capability 词表）

| task_type | 所需能力 | 依据 |
|---|---|---|
| feature / greenfield / development | `code` | kernel/budget.py 任务类型 |
| bug_fix | `code`, `reasoning` | 读改代码 + 推理 |
| refactor | `code` | 读改代码 |
| prd | `generation`, `reasoning` | GENERATION_TYPES["prd"] |
| ui | `generation` | GENERATION_TYPES["ui"] |

**三态语义**（`task_type_requires`）
- `None` —— 未给 / 未知 / 已知冲突 ⇒ **不做能力过滤**（通用推荐）
- `(c,...)` —— 已知类型 ⇒ `suggest(required_capabilities=...)` 全命中

**已登记冲突**
`research` 在 `GENERATION_TYPES` 里要求 `capabilities=['analysis']`，
但 models.json 的 capability 词表里**没有 `analysis`**
（现有：chat/code/reasoning/vision/tool-use/generation）
⇒ 若按 `analysis` 过滤将永远无候选 ⇒ 目前对该类型**不做过滤**并登记待裁决。

**测试**：能力过滤优先于成本（`bug_fix` 选贵的 `a-both` 而非便宜的 `a-code`）；
未知 task_type 不过滤；不绕过 N-20 声明校验；六层顺序不变。

---

### min_quality —— NOT_IMPLEMENTED（2026-11-22）

**当前状态**：`suggest(min_quality=N)` 参数存在，**不参与任何过滤或排序**。

**本轮改动**：传非零值时**显式告警**（不再静默忽略）：
```
model_catalog.suggest: min_quality=0.9 被忽略 —— NOT_IMPLEMENTED（系统无权威模型质量评分数据源）
```

**缺少的权威数据**
- `models.json` 无 `quality` 字段
- `usage` 统计只有 token/成本，**没有按模型聚合的质量或成功率**
- 无第三方基准接入

**禁止的替代**：不得用成本、模型名、上下文长度冒充质量分。

**接入前提**：先建立可信质量数据源（真实任务成功率 / 人工评分 / 外部基准）。

---

### F1-② product generate 最终请求验收（2026-11-22）

#### 验收对象修正（重要）

原计划要求"捕获最终 HTTP 请求体"。**实际不存在 HTTP 终点**：

```
product generate → adapter_call(self._adapters, selected_id, request)
                 → BUILTIN_PROVIDER_ADAPTERS['hermes'] = HermesProviderAdapter
                 → subprocess: hermes -z <prompt>
```

`BUILTIN_PROVIDER_ADAPTERS` 只有 `hermes` 一个实现
（`adapters/__init__.py:22`），它是 **subprocess 调 hermes CLI**，不发 HTTP。
若路由选出 `deepseek`，`adapter_call` 直接抛
`no adapter implementation for provider 'deepseek'`。

⇒ 可观测终点是**子进程 argv**，不是 HTTP body。本轮以此取证。

#### 发现并修复的两个真实缺陷

**缺陷 ①：模型从未到达实际调用**

```python
# adapters/hermes.py:117（修复前）
argv = [self._command, "-z", prompt]        # ← 只有 prompt
model = request.model or DEFAULT_MODEL      # ← 只用于标注 ProviderResponse
```
`request.model` 被赋给响应的 `model` 字段，**从未进入命令行** ⇒
即使 `ProviderRequest.model` 正确，实际调用用的仍是 hermes 自己的默认模型。

修复：`argv` 显式转发 `-m <model>` 与 `--provider <id>`（hermes CLI 支持这两个参数，
已实测 `hermes --help`）。

**缺陷 ②：`ProviderRequest.provider_id` 未设置**

`generation.py` 构造 `ProviderRequest` 时没有 `provider_id`，
Adapter 无从得知目标 Provider ⇒ `--provider` 无法转发。
修复：`provider_id=selected_id`。

**缺陷 ③：`RouteDecision` 无 `estimated_cost` ⇒ 运行时崩溃**

```python
estimated_cost=recommendation.estimated_cost   # RouteDecision 没有此属性
```
F1 把 `recommendation` 从 `Recommendation` 换成 `RouteDecision` 后，
这一行 **AttributeError 崩溃**（隔离环境实测复现）。
修复：`getattr(recommendation, "estimated_cost", None)`。

#### 最终证据（隔离 root，三元互不相同）

```
RouteDecision    provider=hermes model=a-second  decision_id=RTD-ba9f0211ab
                 policy=L1-L6/2.0  layer=L5-system-recommend
providers.models[0] = a-first
DEFAULT_MODEL       = hermes-default

捕获的 argv：
  -m a-second --provider hermes -z "Generate a prd artifact ..."
```

⇒ `argv model == RouteDecision.model_id == a-second` ✓
⇒ `≠ models[0] = a-first` ✓
⇒ `≠ hermes-default` ✓

#### 状态

**F1-②：ACCEPTED**（在"可观测终点 = 子进程 argv"这一修正后的验收定义下）

---

### F4-② research → analysis 契约冲突（2026-11-22）

#### capability 的唯一事实来源

**存在两套，语义不同，不可混用：**

| 来源 | 位置 | 语义 |
|---|---|---|
| **A. 能力分矩阵** | `definitions.py:62` `DEFAULT_CAPABILITY_PROFILES` | Provider 级 **估算质量分**（0-1），供 `CostAwareSelector` |
| **B. 声明能力列表** | 生产 `models.json` 的 `capabilities` 字段 | 模型级 **能力标签**，供 `ModelCatalog.suggest()` / L5 |

`A` 的 hermes matrix **含 `"analysis": 0.6`**（且标注"估算基准，非实测值"）。
`B`（生产 models.json 实际用词）只有：
`chat / code / reasoning / tool_use / generation`。

⇒ `analysis` **在 A 里存在，在 B 里不存在**。这不是笔误，是两套体系未统一。

#### research 的真实调用者

`factory product generate <idea_id> --type research`
→ `generation.py:56 GENERATION_TYPES["research"]["capabilities"] = ["analysis"]`
→ `TaskRequirement(task_type="research", required_capabilities=["analysis"])`
→ `_select()`

**是真实生产入口**（CLI 明文可选值）。不是死代码。

#### analysis 与 reasoning 的语义证据

- `capability.py:83 has()`：`capability in self.matrix and quality >= min_quality`
  —— **键存在即通过**，不存在即 False。`analysis` 在 B 体系里键不存在。
- 无任何代码把 `analysis` 与 `reasoning` 做等价映射（全仓 grep 无此逻辑）。
- `analysis` 在 `organization/cli.py:543` 是**业务分析产物**（另一语义），
  `learning/events.py` 是 **stage 名**，`contract.py` 是**实体类型**。
  **三者都不是模型能力标签。**

⇒ **没有证据**支持 `analysis ≡ reasoning`。

#### task_type 五态语义（已实施）

```python
class TaskTypeState(str, Enum):
    NOT_PROVIDED                 # 未提供 ⇒ 通用候选（合法缺省）
    MAPPED                       # 已知且映射合法 ⇒ 执行过滤
    UNKNOWN_TASK_TYPE            # 不在映射表 ⇒ 告警 + 不过滤
    UNMAPPED_TASK_TYPE           # 已知但无映射 ⇒ 标记（当前为空，预留）
    INVALID_CAPABILITY_MAPPING   # 引用词表外能力 ⇒ 不生效且不伪装通用
```

修复前四种情况全部退化为 `None` ⇒ **明确声明的能力要求被静默绕过**。
现在 `resolve_task_type()` 返回状态 + 原因，写进 `RouteDecision.reason`。

`CAPABILITY_VOCABULARY` = `{chat, code, reasoning, vision, tool_use, generation}`
—— **不含 analysis**。

#### 唯一推荐裁决：CONTRACT_BLOCKED

**不实施**。理由：

1. **无契约依据** —— 能力词表 B 的权威定义在 `models.json`，
   而它由 Provider 注册写入，没有一份声明"合法 capability 全集"的契约文件。
2. **不能新增 `analysis`** —— 当前没有任何模型声明它，加进去等于为一个
   猜测的语义开标签；且真实调用会失败（模型不支持）。
3. **不能映射成 `reasoning`** —— 没有代码或文档证明两者等价，这是
   "为了让过滤通过而改语义"，属于伪造。
4. **不能删 research** —— 它是真实 CLI 入口。

**建议的 ADR 草案（待所有者批准）**

> **ADR-draft: Model Capability Vocabulary v1**
>
> 1. 建立单一权威 `CAPABILITY_VOCABULARY`（当前已落在 `router.py`）。
> 2. `DEFAULT_CAPABILITY_PROFILES` 的 matrix 键必须 ⊆ 该词表；
>    现有 `hermes.analysis` 是**越界键**，需裁决：删除，或把 `analysis`
>    正式纳入词表并给所有相关模型补声明。
> 3. `GENERATION_TYPES["research"].capabilities` 必须 ⊆ 该词表。
> 4. 二者不一致时 CI 失败（当前无此守卫）。
>
> 验收标准：启动时校验上述两条子集关系；冲突时明确报错，
> 不允许静默降级成通用推荐。

**当前行为**：`research` 被标为 `INVALID_CAPABILITY_MAPPING`，
不做能力过滤，状态写入 `RouteDecision.reason`，**仍能选出模型**（不阻断业务），
但不伪装成"普通无过滤任务"。

---

### P-075 Provider 执行适配 —— 已修复（2026-11-22）

#### 根因

`BUILTIN_PROVIDER_ADAPTERS` 只有 `hermes` 一个实现；
ProductGenerator 用它做**唯一** adapter 映射 ⇒ Router 选出 `deepseek` 时
`adapter_call` 抛 `no adapter implementation for provider 'deepseek'`。
**路由成功 ≠ 业务能执行。**

#### 修复：复用，不新建

新增 `providers/adapters/direct.py`，**不新增**任何 HTTP Client / Registry /
选择器 / 执行引擎，而是把 `ProviderRequest` 翻译成项目既有的
`streaming.stream_chat()` 调用（它已负责 provider/model 归属校验、凭据解析、
`extra_body`、超时、真实 HTTP）。

```
LLMRouter → RouteDecision
  ↓
ProductGenerator → ProviderRequest(provider_id, model, decision_id, routing_policy)
  ↓
build_provider_adapters(root) → CompositeProviderAdapter
  ├─ hermes → HermesProviderAdapter（subprocess，保留）
  └─ 其余   → DirectHTTPProviderAdapter → streaming.stream_chat（唯一 HTTP 实现）
```

#### 顺带修复的两个真实缺陷

**① `HermesProviderAdapter` 转发 `--provider hermes` 被 CLI 拒绝**

Factory 的 provider id `hermes`（POS 智能来源标识）**不是** hermes CLI 的
provider 名。实测：
```
hermes --provider hermes -z ... → exit code 2
"Unknown provider 'hermes'. Check 'hermes model' ..."
```
修复：只在该 id **不是** Factory 自己的 `hermes` 时才转发 `--provider`。
（`deepseek` 这类同名且合法的仍转发。）

**② `resolve_direct_provider` 对显式指定的 Provider 不检查 enabled**

原逻辑只在"自动挑一个"时过滤 `enabled`，直接点名已禁用的 Provider 仍会直连
⇒ 新请求用了被禁用的 Provider。已补 enabled 校验。

#### Provider 覆盖（真实执行，非 mock）

| Provider | 路径 | 证据 |
|---|---|---|
| **deepseek** | 统一 HTTP 执行入口 | 隔离 root 真实 API 调用成功，产出 `ART-004`，30.2s |
| **hermes** | subprocess | argv 捕获 `-m a-second -z ...`，生成成功 |

**DeepSeek 真实调用记录**
- 模型：`deepseek-v4-pro`（RouteDecision 指定；`models[0]` 是 `deepseek-flash`）
- 请求次数：3 次（1 次 50 token 探针 + 2 次完整生成，其中 1 次因 token 预算不足空返回）
- 用途：验证 P-075 执行路径
- 结果：产出真实 PRD 内容（供应商评估），保存为 Artifact

**重要发现**：`deepseek-v4-pro` 是推理模型，`max_tokens=50` 时全部被
`reasoning_tokens` 消耗、`content` 为空。默认 `max_tokens=2048` 对短回复够用，
长文档生成需更大预算（本次用 4096）。这不是 adapter 缺陷，是推理模型的正常行为。

#### 错误分类

| 类别 | 触发条件 |
|---|---|
| `ROUTING_FAILED` | 请求缺 provider_id 或 model（不得用默认值兜底） |
| `ADAPTER_UNAVAILABLE` | provider 未注册 / 已禁用 / 无执行实现 |
| `CREDENTIAL_ERROR` | 凭据无法解析 |
| `PROVIDER_ERROR` | model 未声明 / Provider 返回 HTTP 错误 |
| `EXECUTION_TIMEOUT` | 超时 |
| `GENERATION_FAILED` | 其他执行失败 / 返回空内容 |

**状态：ACCEPTED**（deepseek + hermes 双路径真实执行成功）

---

### F4-② 非法能力映射执行阻断 —— 已修复（2026-11-22）

#### 三阶段区分

| 阶段 | 行为 |
|---|---|
| A 诊断 | `resolve_task_type()` 返回状态 + 原因；`model vocabulary` 可查；**不停止运行** |
| B 候选选择 | INVALID 时**不把非法能力删掉后当普通任务过滤**；L5 记状态进 `RouteDecision.reason` |
| C 正式执行 | **默认失败关闭**，抛 `ProductGenerationContractError` |

#### 阻断实现位置

`generation.py::generate()` 在**构造 TaskRequirement 之前**拦截
⇒ 与 Provider 无关地生效，所有 CLI/API 入口共用同一入口，**不存在绕过路径**。

错误信息含：`task_type`、非法 capability、具体原因。
测试用 fake adapter 证明**阻断发生在 adapter 调用之前**。

**状态：ACCEPTED**

---

### Capability Contract —— 已落地（2026-11-22）

#### 唯一权威

`router.py::CAPABILITY_VOCABULARY` = `{chat, code, reasoning, vision, tool_use, generation}`
`capability_contract.py` **引用**它，不另立一份。

#### 新增文件

`src/ai_factory_os/infrastructure/llm/providers/capability_contract.py`
—— 契约元数据 + 三来源校验 + 别名归一 + CLI/CI 入口。

#### 主体适用范围

| capability | 模型可声明 | Provider 可估算 | 可作任务需求 |
|---|---|---|---|
| chat / generation / code / reasoning / vision / tool_use | ✓ | ✓ | ✓ |

（三者语义不同，但共用一份词表；主体规则独立校验，不是字符串包含检查。）

#### ★ CI 抓到的新冲突：`tool-use` vs `tool_use` 分裂

| 来源 | 写法 |
|---|---|
| `definitions.py` / `gateway.py`（Provider 能力矩阵） | `tool-use` |
| 生产 `models.json`（模型声明） | `tool_use` |

同一能力两种写法 ⇒ 跨来源比较必然误判。
**处理**：不迁移生产数据，加 `CAPABILITY_ALIASES` 归一（`tool-use` → `tool_use`）。

#### 全仓冲突清单（修复后）

```
factory model vocabulary --json
  ok: true | blocking: false
  illegal: 0
  pending: 2
    PENDING DEFAULT_CAPABILITY_PROFILES/hermes: analysis
    PENDING GENERATION_TYPES/research: analysis
```

#### research / analysis 裁决：CONTRACT_BLOCKED

- **不新增** `analysis`（无模型声明它，加了等于为猜测语义开标签）
- **不映射**为 `reasoning`（无等价证明）
- **不删** `research`（真实 CLI 入口 `factory product generate --type research`）
- **不修改**生产 `models.json`
- 保持 `PENDING_OWNER_DECISION`，正式执行已阻断，诊断可查

**可选方案（待所有者裁决）**
- A. 正式纳入 `analysis` 并给相关模型补声明
- B. 删除 hermes 矩阵的 `analysis` 键，改 `research` 的能力需求为现有合法能力
- C. 保持阻断（本轮实现）

**状态：ACCEPTED（可实施部分）+ CONTRACT_BLOCKED（analysis 语义裁决）**
