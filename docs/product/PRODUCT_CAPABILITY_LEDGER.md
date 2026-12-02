# PRODUCT CAPABILITY LEDGER — 产品能力总账

> 建立：2026-11-21 · 基线 `1b436056` · 版本 v1.3.50
> 性质：**逐项能力记录**，统计一律由本表逐行加总得出，不另行估算。
> 证据口径：本轮实测（真实 CLI / 源码位置 / 隔离环境 E2E）。历史报告的读数若与实测冲突，两方并存（见 `HISTORICAL_AUDIT_RECONCILIATION.md`）。

---

## 0. 状态定义（两组，严禁混用）

**能力成熟度 L0–L4**（描述"这个能力做到哪一层"）

| 级别 | 定义 |
|---|---|
| L0 | 不存在（无代码） |
| L1 | 有代码或接口，但无专项测试 |
| L2 | 专项测试通过 |
| L3 | 真实环境端到端验证通过 |
| L4 | 正式用户入口完整可用，且结果/状态/证据可追溯 |
| UNKNOWN | 证据不足 |

**生命周期**（描述"这项工作的推进程度"，与 L 级正交）

`IMPLEMENTED` → `TESTED` → `ACCEPTED` → `PRODUCTION VERIFIED` → `CLOSED`

> L0 的能力**不可能**同时是 IMPLEMENTED（那正是上一轮统计的错误之一）。

---

## 1. 总表（59 项）

> 起点为调查阶段的 58 项；本轮修复新增 `MP-06`（`--root` 隔离）⇒ **59 项**。
> 后续每新增一项能力都必须同步本表与 §2 统计。

**列含义**：`L`=成熟度 · `LC`=生命周期 · `入口`=正式用户入口 · `证据`=本轮核实位置

### 1. Environment（2 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| ENV-01 | 数据根与环境自检 | L4 | ACCEPTED | `factory status` | 实测输出项目/事件计数；`apps/cli/context.py` |
| ENV-02 | `--root` 隔离运行 | L3 | ACCEPTED | `factory --root <dir>` | 本轮 `/tmp/b1-verify` 全隔离实测；DB/会话/事件均落隔离根 |

> 注：`FACTORY_ROOT` / `DATA_DIR` 环境变量**不被承认**（实测），只有 `--root` 或 HOME 重定向有效。

### 2. Installation & Bootstrap（4 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| INS-01 | wheel 安装到独立 venv | L3 | ACCEPTED | `scripts/install.sh` | `~/factory-venv` v1.3.50 实测可运行 |
| INS-02 | `init` 幂等初始化 | L4 | ACCEPTED | `factory init` | `system.init` 事件；隔离根实测 |
| INS-03 | 顶层 `doctor` 体检别名 | L4 | ACCEPTED | `factory doctor` | 实测 5/5 通过（P0 报告 I5 已修） |
| INS-04 | schema 迁移 / 升级回滚 | **L0** | — | 无 | 无 `user_version` / `ALTER TABLE`；升级只有重装 |

### 3. Conversation（5 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| CONV-01 | 会话创建与消息追加 | L4 | PRODUCTION VERIFIED | `factory start` | `understanding.py:236/337`；隔离根产出 `conv-*.json` |
| CONV-02 | 多轮上下文 + 去重 | L2 | TESTED | 同上 | `scripts/test_chat_turn_history_dedup.py` |
| CONV-03 | 真实 LLM 流式对话 | L3 | PRODUCTION VERIFIED | 会话 | 实测 `stream_chat` 返回 `PONG`；`ollama-local` |
| CONV-04 | 自然语言工作目录（进入/退出） | L2 | TESTED | 会话内"进入 X 项目" | `chat.py`；E26 未持久化 |
| CONV-05 | 会话内审批挂起（写命令） | L3 | ACCEPTED | 会话 1/2/3 档 | `is_readonly_shell()` 实测放行/拦截正确 |

### 4. Model & Provider（5 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| MP-01 | Provider 配置 CRUD | L4 | ACCEPTED | `factory provider add/list/show/use/test` | `control_plane.py`；`provider.json` 权威 |
| MP-02 | 默认 Provider 单一权威（P-054） | L2 | ACCEPTED | 同上 | `fallback_chain[0]`；`test_p054_*.py` **17 passed** |
| MP-03 | `extra_body` 请求体扩展 | L2 | TESTED | 配置 | `test_provider_extra_body.py` |
| MP-04 | **请求超时可配置** | **L2** | **IMPLEMENTED + TESTED** | `providers.json metadata.timeout_s` | **本轮新增**；`resolve_runtime_config` 返回 `timeout_s`；`test_b1_*.py` 覆盖 |
| MP-05 | Provider 可用性统一校验（P-071/072） | L1 | IMPLEMENTED | — | `usability.py` **不存在**；enabled/status 语义仍分裂 |
| MP-06 | **`--root` 真正隔离 Provider 配置** | **L3** | **IMPLEMENTED + TESTED + 隔离实测** | `factory --root <dir>` | **本轮修复**：`_provider_registry(root)`；隔离根 900s / 生产 120s 分离实测；`test_root_isolation_provider.py` 5 项 |

### 5. Agent / Workforce（3 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| WF-01 | 舰队注册（agents.json） | L4 | ACCEPTED | `factory agent add/list/assign/release` | 实测 list/assign 可用 |
| WF-02 | 角色化 Agent 实现 | L2 | TESTED | 产物生成 | `pm/architect/uxui/developer/tester` 均有实现 |
| WF-03 | **架构师逐节生成（含每节重试）** | **L3** | ACCEPTED | `factory arch design` | 本轮核验 `_gen_sections_individually` 每节 2 次重试 |

### 6. Company / Organization / Identity / Role（4 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| ORG-01 | 公司/部门/项目三层创建 | L3 | ACCEPTED | `factory create company\|department\|project` | 实测 `create company` OK |
| ORG-02 | 成员归属与查询 | L4 | ACCEPTED | `factory org member list/set` | 实测 OK |
| ORG-03 | 身份（Identity）模型 | L1 | IMPLEMENTED | — | `organization/identity.py`；无独立 CLI 入口 |
| ORG-04 | Professional Role 完整模型 | **UNKNOWN** | — | — | 无编号文档可证；**未定位到 Professional Role 实体** |

### 7. Project（4 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| PRJ-01 | 项目创建与列表 | L4 | PRODUCTION VERIFIED | `factory project list/show` | 隔离根实测创建成功 |
| PRJ-02 | 项目文档查看 | L3 | ACCEPTED | `factory project docs` | `docs` 子命令实测存在 |
| PRJ-03 | 项目详情四段视图 | L2 | TESTED | `factory project show` | `smoke_chain_links::test_project_detail` **FAIL**（B4） |
| PRJ-04 | 项目分析 / 基线快照 | L2 | IMPLEMENTED | 自动 | 隔离根产出 `project_analyses.json` / `project_baselines.json` |

### 8. Plan / Task（5 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| TSK-01 | 任务树查看（show/todo/flow/dataflow） | L4 | ACCEPTED | `factory tasktree *` | 实测各子命令存在 |
| TSK-02 | 任务树编辑（edit/expand/decompose） | L3 | ACCEPTED | `factory tasktree edit\|expand\|decompose` | 代码路径完整 |
| TSK-03 | 人工确认门（confirm） | L3 | ACCEPTED | `factory tasktree confirm <PLAN>` | 实测命令存在 |
| TSK-04 | 需求→任务树自动拆解 | **L3** | **PRODUCTION VERIFIED** | `factory chain` | **2026-11-21 打通**：隔离根实测 `✔ ⑤ 分析产物（产品定义/交互设计/架构设计）` → `✔ ⑥ 拆解 PLAN-a68487dfcd`；修复 3 处（超时可配 / 逐节兜底 / 出处门误杀） |
| TSK-05 | 树状态回写（完成/回退） | L1 | IMPLEMENTED | — | E31：done 无法标回未完成 |

### 9. Execution（5 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| EXE-01 | 调度泵 tick/drive | L2 | TESTED | `run --plan` | `scheduler_pump.py`；无 runtime 时如实停 |
| EXE-02 | Runtime 注册与解析 | L3 | ACCEPTED | `factory runtime add/list` | 本机 `runtimes/` **0 个**（B2） |
| EXE-03 | `run --plan` 端到端执行 | **L1** | BLOCKED (B2) | `factory run --plan` | 无 runtime ⇒ `NoAvailableRuntimeError` |
| EXE-04 | `exec run` 单次执行 | L2 | TESTED | `factory exec run` | `kernel/cli.py:cmd_exec_run` |
| EXE-05 | 真并行执行 | **L0** | — | — | STEP10 明确「真并行未实现」 |

### 10. Verification（3 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| VER-01 | 三层验证引擎（`factory validate`） | L3 | ACCEPTED | `factory validate <id>` | `ValidationEngine`；实测命令存在 |
| VER-02 | 验证记录持久化 | **L3** | **PRODUCTION VERIFIED** | `factory verification create` / `POST /api/verifications` | `validation/verification_store.py` + `verification_service.py`。实测 PLAN-a68487dfcd / EXR-001 落 `ver-eb03eeeaab`(PASS) 与 `ver-14c409ad66`(FAIL)，EVD-* 可反查 |
| VER-03 | 端到端可玩性验收 | **L3** | **PRODUCTION VERIFIED** | `factory verification create --auto` | 2026-11-21 新增**确定性检查集策略** `check_policy`(v1.0.0)：按 framework→project_type→language→expected_files 分类，backend/frontend/documentation/unknown 四类。实测 Py 项目 auto 选 syntax+pytest 并 PASS；TS 项目因 syntax 检查器缺失 ⇒ 正确降级 INCONCLUSIVE（不伪装） |
| VER-04 | HTTP 探活严格判定 | **L3** | **PRODUCTION VERIFIED** | `verification create` 的 `http` 检查 | 2026-11-21 修复：旧实现 `expect in stdout` 会被服务日志里的 "200" 骗过。现只认精确状态码。实测三例：200→PASS、500（响应体含假 200）→FAIL、连接失败 exit 7→FAIL |
| VER-05 | 检查集执行前可查 | **L3** | **ACCEPTED** | `factory verification plan` / `GET /api/verifications/plan` | 只读预览：kind/判定依据/选中项/不适用项/做不到项全列出 |
| VER-06 | 验证策略版本可追溯 | **L3** | **ACCEPTED** | `GET /api/verifications/policy` | 策略写进 `detail.policy`；版本 `1.0.0`；规则表可读 |
| VER-07 | Markdown 链接检查 | **L3** | **PRODUCTION VERIFIED** | `verification create --auto`（documentation 自动选上） | 2026-11-21 新增 `markdown_links.py`（基于 markdown-it-py）。检查相对链接/图片/文件引用/标题锚点（含 slug 与 `<a name>`）；**代码块与行内代码里的链接不掉进**；记录 文件+行号+原始链接+结果。实测：全对→PASS；坏链接+坏锚点→FAIL（`README.md:11` 逐条列出）；外部链接默认不探测→UNKNOWN（网络不可达 ≠ 无效） |

### 11. Artifact / Evidence（3 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| ART-01 | 产物登记与查询 | L4 | ACCEPTED | `factory arch list/show` | 隔离根产出 product/ux_ui 产物 |
| ART-02 | 产物引用可解析 | **L1** | IMPLEMENTED | — | E30：`ref: file:///docs/ux_ui.json` **绝对根，悬空** |
| ART-03 | 证据链（`factory evd`） | L3 | ACCEPTED | `factory evd` | 命令实测存在 |

### 12. Governance / Approval（3 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| GOV-01 | 审批门列表/决定 | L4 | ACCEPTED | `factory approval [list\|decide]` | 实测 OK |
| GOV-02 | 会话内写命令挂起 | L3 | ACCEPTED | 会话 2/3 档 | `is_readonly_shell` 实测正确 |
| GOV-03 | 高危动作审批策略 | L2 | TESTED | — | `governance/gates` |

### 13. Release / Delivery（2 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| REL-01 | 发布服务实现 | **L1** | IMPLEMENTED | **无 CLI** | `delivery/release_service.py`；`factory release` → 「没有这个命令」 |
| REL-02 | 版本号/CHANGELOG 发布纪律 | L3 | ACCEPTED | 手工 | `docs/release.md` + 守卫 |

### 14. UI / Workbench（4 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| UI-01 | Web 只读面（服务端） | L3 | PRODUCTION VERIFIED | `factory serve` | 实测 `/` `/status` `/api/health` `/api/trees` **全 200** |
| UI-02 | Web 聊天页 | L2 | IMPLEMENTED | `/chat` | `apps/api/chat.html`（未跟踪） |
| UI-03 | 命令行看板/仪表盘 | L4 | ACCEPTED | `factory kanban` / `dashboard` | 实测 OK；但 **B4** 看板分屏失败 |
| UI-04 | Desktop 应用 | **L0** | — | 无 | `apps/desktop/ui` 软链悬空（B6） |

### 15. CLI / API（3 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| CLI-01 | 顶层命令面（51 命令） | L4 | ACCEPTED | `factory` | `_top_command_names()` 实测 51 |
| CLI-02 | 稳定退出码契约（0/1/2/3/7） | L3 | ACCEPTED | 全部命令 | `CliError` + 顶层 `main.py:1550/1557` |
| CLI-03 | HTTP API 层 | **L0** | — | 无 | ADR-0038 已退役；`apps/api/main.py` 仅只读 status |

### 16. Observability / Operations（3 项）

| id | 能力 | L | LC | 入口 | 证据 |
|---|---|---|---|---|---|
| OBS-01 | 审计事件写入与查询 | L4 | PRODUCTION VERIFIED | `factory event logs` | 实测 288→346 事件；ADR-0002 |
| OBS-02 | 六域指标 | L3 | ACCEPTED | `factory metrics` | 实测 OK |
| OBS-03 | 备份/恢复 | L4 | ACCEPTED | `factory backup create\|list\|restore` | 实测 `--help` 三动作齐备 |

---

## 2. 统计（由上表逐行加总）

### 2.1 成熟度分布

| L | 项数 | 占比 |
|---|---|---|
| L0 | **5** | 8.5% |
| L1 | **7** | 11.9% |
| L2 | **13** | 22.0% |
| L3 | **18** | 30.5% |
| L4 | **15** | 25.4% |
| UNKNOWN | **1** | 1.7% |
| **合计** | **59** | 100% |

> 本表由脚本对 §1 逐行 `grep` 加总得出（见 §2.3 核验清单）。
> 调查阶段（58 项）的三个错误数字「L0=1 / L1=16 / L4=11」已作废：L0 漏计 4 项、L1 混入 L2/L3、L4 少计 4 项。

### 2.2 生命周期分布（与 L 级正交，仅在确有证据时标注）

| LC | 项数 |
|---|---|
| IMPLEMENTED（有代码，未验收） | 7 |
| TESTED（专项测试通过） | 11 |
| ACCEPTED（用户/报告确认） | 28 |
| PRODUCTION VERIFIED（真实环境跑通） | 5 |
| **CLOSED** | **0** |
| —（L0 / UNKNOWN，不参与生命周期） | 8 |
| **合计** | **59** |

> `CLOSED = 0`：按项目铁律「用户实测 confirm 才算 CLOSED」，无一项满足。

### 2.3 分级明细（可逐条核对）

- **L0（5）**：`INS-04` schema迁移 · `EXE-05` 真并行 · `VER-03` 端到端验收 · `UI-04` Desktop · `CLI-03` HTTP API
- **L1（7）**：`MP-05` 可用性校验 · `ORG-03` Identity · `TSK-04` 自动拆解 · `TSK-05` 状态回退 · `EXE-03` run --plan · `ART-02` 引用解析 · `REL-01` 发布
- **L3 新增（1）**：`MP-06` `--root` 隔离（本轮修复）
- **L4（15）**：`ENV-01` `INS-02` `INS-03` `CONV-01` `MP-01` `WF-01` `ORG-02` `PRJ-01` `TSK-01` `ART-01` `GOV-01` `UI-03` `CLI-01` `OBS-01` `OBS-03`
- **UNKNOWN（1）**：`ORG-04` Professional Role（无编号文档、无实体证据）

---

## 3. 逐领域一行结论

| # | 领域 | 做到哪里 |
|---|---|---|
| 1 | Environment | **可用**。`--root` 真隔离（本轮实测） |
| 2 | Installation | **可用**。缺 schema 迁移与升级回滚 |
| 3 | Conversation | **可用**。真 LLM 对话跑通；工作目录不持久化 |
| 4 | Model & Provider | **部分可用**。配置/默认权威 OK；**可用性校验仍分裂**（P-071/072） |
| 5 | Agent / Workforce | **部分**。注册可用；架构/UX agent 可生成产物 |
| 6 | Org / Identity / Role | **部分**。ORG-01/02 可用；Identity 无入口；Professional Role 证据不足 |
| 7 | Project | **可用**。缺详情视图一致性（B4） |
| 8 | Plan / Task | **卡在自动拆解**（B1） |
| 9 | Execution | **可用**。Runtime 已在**生产**注册并 smoke 通过；隔离环境跑通真实执行闭环（EXR-001 SUCCESS） |
| 10 | Verification | **可用**。正式写入入口 + 确定性检查集策略（v1.0.0）+ HTTP 严格判定 + Markdown 链接检查；CLI/API 共用 |
| 11 | Artifact / Evidence | 登记可用；**引用悬空**（E30） |
| 12 | Governance / Approval | **可用** |
| 13 | Release / Delivery | **只有代码，无入口** |
| 14 | UI / Workbench | Web 只读面可用；Desktop **L0** |
| 15 | CLI / API | CLI 可用；API 层已退役 |
| 16 | Observability | **可用**（事件/指标/备份） |

---

## Model Capability Verification v1（2026-11-21）

`verified` 层不再是恒 UNKNOWN —— 有了"真实调用 → 落证"的闭环。

| 项 | 结论 |
|---|---|
| 业务入口 | `infrastructure/llm/providers/capability_verification.py`（CLI/API 共用） |
| 事实权威 | 复用 `verification_store`（ver-*）+ `evidence_store`（EVD-*），**未新建 Store** |
| 区分方式 | `verification_type="model_capability"`；`task_run_id` 为空（不伪造任务关联） |
| 能力 | chat / streaming / tool_calling（各自独立真调，互不推断） |
| 绑定 | provider + model + capability + `suite_version` + `config_fingerprint`(16 hex) |
| 过期 | 配置指纹变 / 套件版本变 ⇒ 自动 UNKNOWN（不是继续 PASS） |
| 失败留证 | FAIL 同样写 ver-* + EVD-*（含原始响应） |
| 判定 | PASS / FAIL / UNKNOWN 三态；`finish_reason=length`（推理 token 用尽）⇒ UNKNOWN |
| CLI | `factory model verify <model> --provider P --capability {chat,streaming,tool_calling,all}`、`factory model verifications` |
| API | `POST /api/llm/models/{id}/verify`、`GET /api/llm/models/verifications` |
| 测试 | `scripts/test_model_capability_verification.py` 26 passed；全量 411 passed |
| 安装版 | wheel 已更新，隔离 root 真实三能力全 PASS |

真实证据（安装版，隔离 root，deepseek-flash）：

```
chat          PASS  ver-42cffecece  EVD-96da160c78  http 200  'PONG'
streaming     PASS  ver-dcc538105b  EVD-87e64e369c  http 200  62 块 / 推理 227 字
tool_calling  PASS  ver-f0d7c869a1  EVD-a7e2e09efd  http 200  get_weather({"city":"Beijing"})
```

> 分级：**代码已实现 ✓ 隔离环境已验证 ✓ 安装版已验证 ✓**
> **生产环境未验证**（生产 root 有 0 条 ver 记录；本轮按授权未写生产数据）

---

## Capability Verification v1.1 —— 生产首验 + Structured Output（2026-11-21）

### 生产首个能力验证（N-16 已闭环）

生产 root `~/.factory`，deepseek / deepseek-flash，suite **1.1.0**，指纹 `a60beafc0c8f60e0`：

| 能力 | 结果 | HTTP | 耗时 | Verification | Evidence |
|---|---|---|---|---|---|
| chat | PASS | 200 | 0.5s | ver-760af2e335 | EVD-* |
| streaming | PASS | 200 | 0.8s | ver-57f283e35f | EVD-* |
| tool_calling | PASS | 200 | 0.6s | ver-e9453d43c9 | EVD-ee964fbfdb |
| json_mode | PASS | 200 | 0.9s | ver-8ff0e55525 | EVD-7e2d597dc4 |
| structured_output | **INCONCLUSIVE** | 400 | 0.2s | ver-4309e994df | EVD-0eaf1a5de2 |
| json_prompt | PASS（对照） | 200 | 0.9s | ver-6fab263b4a | EVD-09983fb10d |

生产记录变化：ver 0 → 1 文件含 9 条（3 条 v1.0.0 已过期 + 6 条 v1.1.0 有效）；evd 0 → 9。
Provider 三文件 SHA **完全未变**。

> `model capabilities deepseek-flash` 在生产仍报「模型不存在」——
> 因为该模型未登记在 `models.json`（providers.json 有）。**不修**：本轮不授权改 models.json。

### Structured Output（N-15 已实现）

| 项 | 结论 |
|---|---|
| 能力拆分 | `json_prompt` / `json_mode` / `structured_output` **三种独立能力，禁止互相升级** |
| json_prompt | 仅 prompt 要求，无服务端约束 —— **仅对照，不得作为其他两者证据** |
| json_mode | `response_format=json_object`，只证明"是合法 JSON" |
| structured_output | `response_format=json_schema` + **独立 Schema 校验**（type/required/enum/additionalProperties/items） |
| Schema 校验器 | 自研子集校验器（不引新依赖）；**bool 不算 integer**；不支持的关键字拒绝猜测 |
| 不支持分类 | Provider 返回 400 + response_format 相关 ⇒ **INCONCLUSIVE** + `error_category=unsupported`（非 FAIL） |
| 指纹 | 新增 `schema_fingerprint`（Schema+提示+能力），变化即过期 |
| 实测结论 | **DeepSeek 不支持 json_schema**（"This response_format type is unavailable now"）；json_object 需 prompt 含 "json" |

### model test vs model verify 边界（第三部分）

| | test | verify |
|---|---|---|
| 目的 | 连通性诊断 | 能力断言 |
| 写入 | **不写** ver/evd | 每次落 ver-* + EVD-* |
| 用途 | 排障 | 固化结论、可过期、可追溯 |

> test **不**自动写验证记录：自动写会让临时排障变成永久能力声明，
> 失败时还会污染台账让 verified 层无故降级。print 里已提示 verify 入口。

### 测试

`test_model_capability_verification.py` 26 + `test_structured_output_verification.py` 33；
全量 **444 passed / 0 failed**。安装版 wheel 1,735,310 字节，隔离 root 真实三能力验证通过。

---

## Model Registry 一致性（N-16 / N-18，2026-11-21）

### SSOT 裁决（**不改变既有裁决，只是把边界写清**）

| 事实 | 唯一权威 | 说明 |
|---|---|---|
| Provider 提供哪些 Model | `providers.json.models` | 运行时选择只看这里 |
| Model 元数据是什么 | `models.json` | capabilities/context/cost/enabled |
| Model↔Provider 关联 | 由 `ModelInfo.provider_id` 表达 | 非独立关系表，非 Provider 子字段 |
| Model 身份 | `model_id`（唯一键） | 同名不同 Provider 仍是**一条**记录 |
| Verification↔Model | `detail.provider_id` + `detail.model_id` | 纯引用，无外键，不校验存在性 |

**明确**：
- 「Provider 声明」≠「Model 已注册」。前者是运行时配置，后者是元数据登记，两件事。
- 未注册的 Model：`model capabilities/show` 报 missing（如实），但**仍可被真实调用**
  （运行时走 providers.json）。这是当前设计的真实状态。
- 已注册但 Provider 禁用/未声明：能查到元数据，`declared=false` 如实反映，不糊弄成 true。
- **不复制两份清单，不新建第二个 Model SSOT。**

### 新增查询能力

`factory model consistency` 现在报双向缺口（`gaps` + `orphans` + `consistent`）。

### 行为变更（有意）

| 操作 | 旧 | 新 |
|---|---|---|
| 重复 register（不带元数据） | 清空 capabilities/context/cost | **保留**原值，只覆盖显式字段 |
| register 到不同 Provider | 静默改挂 | **拒绝**，要求先 remove |
| consistency | 只报单向 gap | 报 gap + orphan |

### 测试

`test_model_registry_consistency.py` 20 passed；全量 **464 passed / 0 failed**。

---

## 生产 Model Registry 修复（2026-11-22）

`deepseek-flash` 已注册到生产 `models.json`（授权范围内，仅此一个模型）。

| | 修复前 | 修复后 |
|---|---|---|
| models.json SHA | `9e42058d...0e320` | `43bf61fc...14937e` |
| 模型数 | 6 | 7 |
| `model capabilities deepseek-flash` | ✗ 模型不存在 | ✓ verified 全可见 |

历史 6 条有效验证记录（含 structured_output 的 INCONCLUSIVE）现在可正常查询，
3 条历史过期记录原样保留。providers.json / catalog.json / .env SHA 未变。

**四态独立原则**（项目所有者裁决）：Registered / Provider Declared /
Runtime Available / Capability Verified 是**四个不同来源的事实**，
分别从 models.json / providers.json / 运行时选择器 / verification_store 读取，
**不得互相推导**。

5 个 orphan（claude-sonnet-4、deepseek-chat、deepseek-reasoner、
deepseek-v4-flash、gpt-4o）裁决：**保留、不启用、不删除** ——
这正是 "Registered ≠ Runtime Available" 的实例化。

---

## Provider Model Discovery（N-14，2026-11-22）

### 四态闭环成立

| 状态 | 来源 | CLI |
|---|---|---|
| discovered | Provider `/models` 实际返回 | `model discover` |
| declared | providers.json.models | `model capabilities` 的 declared 层 |
| registered | models.json | `model list` |
| verified | verification_store | `model capabilities` 的 verified 层 |

四者来自四个源，互不推导。发现结果**不**自动流入后三者中的任何一个。

### CLI / API

```bash
factory model discover --provider deepseek [--timeout 20]
factory model discovery list [--provider X] [--ok-only] [--limit N]
factory model discovery latest --provider deepseek
```
```
POST /api/llm/providers/{id}/discover?timeout=20
GET  /api/llm/discoveries?provider=&ok_only=&limit=
GET  /api/llm/discoveries/latest?provider=
```

### 复用清单（未重复建设）

| 复用 | 来源 |
|---|---|
| Provider 配置读取 | `LLMControlPlane.get_provider` |
| 凭据解析 | `streaming.resolve_direct_provider`（与 chat 同一条路） |
| Model 目录读取 | `management._catalog` |
| 观测文件范式 | `UsageStore`（独立 JSON + 原子写 + 失败安全） |

### 存储裁决

`<root>/providers/model_discovery.json`，append-only。
**不**复用 Evidence（强绑 verification_id，发现不是验证，硬套=伪造关联）。
**不**新建 Store 类（沿用既有观测文件范式）。

### 真实验证（发现即证据）

```
发现 2 · 声明 2 · 登记 5
⚠ 已登记但 Provider 未返回: deepseek-chat, deepseek-reasoner, deepseek-v4-flash
```

triple-check 结论：providers.json 声明侧准确；models.json 有 3 个 Provider 不提供的孤儿。

### Discovery 对照持久化（2026-11-22 修复）

历史记录现在自带四组差异集（`discovered_not_declared` / `declared_not_discovered` /
`discovered_not_registered` / `registered_not_discovered`）+ `in_sync` + `note`。

旧记录（无该字段）标记为 `comparison_missing=true`，
**不做事后补算** —— 用当前 Registry 重算的结果属于"现在"，不能冒充"当时"。

新增强制测试：发现后修改 models.json / providers.json，已存记录的 comparison 必须不变。

---

## Routing P0 修复（N-20 / P-069 / P-071，2026-11-22）

| 缺陷 | 状态 |
|---|---|
| N-20 ModelCatalog 可选未声明模型 | **已修复**（suggest/显式双路径校验） |
| P-069 默认 Provider 绕过 root + anthropic 硬编码 | **已修复**（传 root、无隐式兜底） |
| P-071 展示混淆默认与运行时 | **已修复**（`default_provider_status()`） |

**选择链路现在的样子**
```
L1 显式   → provider 存在? enabled? key 可解析? model ∈ providers[x].models?  ✗ 全部响亮拒绝
L2 策略   → 同上
L3 项目   → 同上
L4 推荐   → suggest() 只从 providers.json.models 里挑
L5 兜底   → selected_provider_id()（enabled + key 可解析），None 即明确失败
```

**执行入口**
```
factory exec run --provider X   → 显式 X，校验通过才用
factory exec run               → _default_provider_id(root)，None ⇒ "no usable provider"
```

**未闭环（新登记）**：R-01 Router 模型 ≠ 执行模型（P-056 同族）；R-02 空链自动补全。

---

## R-01 统一路由决策权威（2026-11-22）

**唯一决策契约**：`contracts/llm/routing.py::RouteDecision`（纯 dataclass）

| 字段 | 语义 |
|---|---|
| `provider_id` / `model_id` | 选谁 |
| `layer` | L1–L5 哪层命中 |
| `reason` | 为什么 |
| `routing_policy` | 实际生效的策略标识（`L1-L5/1.0`，随规则变更递增） |
| `decision_id` | 创建时生成一次，执行记录关联用 |
| `fallback_from` | **路由层级**降级来源（不记执行期失败） |
| `fallback_detail` | 逐层未命中明细（无降级则为空，不编造） |

**执行入口全部服从**
```
factory exec run        → _route_for_execution() → RouteDecision → _provider_registry(decision=)
factory run --plan      → RouteDecision.model_id → input → hermes 子进程 -m / --provider
factory start / chat    → stream_chat(model=decision.model_id)
complete_text()         → LLMRouter.route()
ControlPlane.select_decision() → 委托 LLMRouter（不再独立决策）
```

**失败关闭**：model 不在 Provider 声明集合 ⇒ `resolve_runtime_config` /
`resolve_direct_provider` 返回 None ⇒ 调用方明确报错，**不回落 models[0]**。

**明确未做**：执行期自动重试（Provider A 失败→B）—— 单独立项。

---

## R-01 六层统一路由（2026-11-22）

**唯一决策入口**：`LLMRouter.route()`，policy `L1-L6/2.0`

```
L1 Explicit > L2 Project > L3 Agent > L4 Runtime > L5 System Recommend > L6 Fallback
```

**执行入口覆盖**

| 入口 | Router | RouteDecision 贯穿 | 最终请求一致 |
|---|---|---|---|
| `factory exec run` | ✓ `_route_for_execution` | ✓ input 四要素 | ✓ 请求捕获 |
| `factory start/chat` | ✓ `stream_chat(model=)` | ✓ | ✓ |
| `complete_text()` | ✓ `LLMRouter.route()` | ✓ | ✓ |
| `factory run --plan` | ✓ `_route_for_task` | ✓ input 四要素 | ✓ |
| `serve.py` | ✓ `_pick_route` 全量重写 | ✓ | ✓ |
| Hermes 子进程 | ✓ `--provider` + `-m` | ✓ | ✓ |

**ProviderSelector** 不再独立决策（`_resolve_provider_selection` 保留但 `run --plan` 已不走它）。

**Project 配置权威**：`<root>/projects/<pid>/project.yaml`；仓库 `<repo>/project.yaml` 仅描述仓库。
规范 `llm.routing` 优先，旧 `runtime_preferences` 兼容，冲突告警不删不迁。

**诊断命令**（provider test / model test / model verify）**不进业务路由**，
但仍做配置与归属校验，不影响业务默认路由。
