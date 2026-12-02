# P0 PRODUCT USABILITY RECOVERY — 审计与修复报告

> 日期：2026-11-20 · 仓库：`/home/shenl/projects/AI_factory_OS/ai-software-factory`
> 分支 `main` @ `1b436056`（未变）· 254 个既有改动**全部保留**（未 reset / stash / clean / commit / push）
> 真实 LLM 凭据：**环境中不存在**（已只读核查 8 个常见变量，均为空）⇒ 真实 LLM E2E 标记 **BLOCKED**
> 本报告**未写入仓库**

---

## 1. 当前产品真实可用性结论

**一句话**：安装、初始化、provider 配置、CLI 聊天、Web 聊天、多轮上下文、持久化——**这条主链现在真的能跑通了**（本轮修复前有 6 处硬阻塞）。但**真实 LLM 调用无法验证**（无凭据），且**任务执行链只到第 5 步**（LLM 返回格式问题，非产品缺陷）。

### 验收结论（A–F）

| # | 能力 | 结论 | 依据 |
|---|---|---|---|
| **A** | 用户可以安装 | **ACCEPTED** | 干净 venv + 真 wheel 安装成功；`init` 建目录 + `system.init` 事件；`serve` 4 端点 200 |
| **B** | 通过产品入口配置真实 Provider | **ACCEPTED** | `factory provider add` 写入 `providers.json` + `.env`(600)；`provider list` 显示并标 default；`doctor` 5/5 全绿 |
| **C** | 调用真实 LLM | **BLOCKED** | 链路已验证到 HTTP 层（真实 401 诊断正确），但**无凭据** ⇒ 真实模型调用未验证 |
| **D** | 正常聊天与多轮 | **ACCEPTED（结构验证）** | CLI 与 Web 均实测：消息数 2→4→6，role 结构正确，真 SSE 流式 |
| **E** | 上下文与历史持久化 | **ACCEPTED** | 跨进程恢复 6 条消息；Web 刷新恢复 4 条；数据落 `conversations/*.json` |
| **F** | 聊天提出任务并执行 | **INCONCLUSIVE** | chain 真调到第 5 步（29 次真实 LLM 调用），但假服务端不返回 JSON ⇒ 分析产物失败。产品链路通，**能力未证明** |

> ⚠️ **C 与 D 的区别**：D 的"真实"指的是**真实 HTTP 往返 + 真实 SSE 分块 + 真实持久化**（用的是本地 OpenAI 兼容服务端，不是 mock 对象），验证的是**产品链路**。C 要求的**真实模型回复**因缺凭据未验证。

---

## 2. 安装问题及修复

### 2.1 审计发现（全部实测）

| # | 问题 | 证据 | 严重度 |
|---|---|---|---|
| I1 | `install.sh --deploy` 调 `factory init --non-interactive`，但 `init` 不收任何参数 | `factory: error: unrecognized arguments: --non-interactive` | 🔴 部署必挂 |
| I2 | 同上，`factory start --no-browser` 不存在 | `unrecognized arguments: --no-browser` | 🔴 服务起不来 |
| I3 | 健康检查探 `/health`，真实端点是 `/api/health` | `apps/api/main.py:54` 只有 `/api/health`；`/health` 永远 404 | 🔴 健康检查形同虚设 |
| I4 | `install.sh` 用 `DATA_DIR=` 环境变量指定数据根，但 factory **不认** | 实测 `DATA_DIR=x factory status` → 仍指向 `~/.factory` | 🟡 用户以为换了目录 |
| I5 | README 快速开始第 2 步 `factory doctor`，**该命令不存在** | `没有这个命令: doctor`（只有 `provider doctor`） | 🔴 新用户第一条自检就撞墙 |
| I6 | README 说"`FACTORY_ROOT` 不被认"——**这是对的**，但代码里 `main.py:4773` 又设置了它 | 实测确实不认（`~/.factory` 未变） | 🟡 文档与代码自相矛盾 |

### 2.2 已修复

| 修复 | 文件 | 影响范围 | 回归风险 |
|---|---|---|---|
| I1 `init` 接受 `--non-interactive` / `--provider`（兼容参数，仍幂等） | `apps/cli/main.py` | 仅 init 参数表 | **无**（新增可选参数） |
| I2 `start` 新增 `--serve/--no-browser/--port/--host`，`--serve` 真起服务 | `apps/cli/main.py` | start 分支 | **低**（无 `--serve` 时行为不变） |
| I3 健康检查改 `/api/health`；并输出服务 PID 便于停止 | `scripts/install.sh` | 部署脚本 | **无** |
| I4 改用 `--root`（唯一真实入口），不再依赖 `DATA_DIR` | `scripts/install.sh` | 部署脚本 | **无** |
| I5 新增顶层 `doctor` = `provider doctor` 的别名 | `apps/cli/main.py`、`apps/cli/registry.py` | 新命令 | **已修 R23 回归**（补登记） |

**验证**：
```
$ factory init --non-interactive        → ✔ 初始化完成（system.init seq=1）
$ factory start --serve --port 18014    → /api/health 200 · /api/trees 200 · / 200
$ factory doctor                        → provider doctor: 5/5 项通过 · 一切正常
```

### 2.3 干净安装验证（新机器模拟）

```
$ python -m pip wheel . -w /tmp/out --no-deps   → ai_software_factory-1.3.50-py3-none-any.whl
$ python3 -m venv /tmp/venv && /tmp/venv/bin/pip install *.whl   → exit 0
$ /tmp/venv/bin/factory --version               → AI Factory OS  v1.3.50
$ HOME=/tmp/h /tmp/venv/bin/factory init        → 目录骨架 + system.init
$ HOME=/tmp/h /tmp/venv/bin/factory serve       → / /status /api/health /api/trees 全 200
```
**结论：新机器可按 README 独立安装（Python ≥3.12；pyproject 声明 `requires-python >=3.12`）。**

---

## 3. Provider 配置问题及修复

### 3.1 核心发现：**两套互不相通的 Provider 配置**

| | A：真实生效 | B：列表/体检读的 |
|---|---|---|
| 文件 | `<root>/providers.json` | `<root>/providers/catalog.json` |
| 写入方 | `factory provider add` | — |
| 读取方 | chat / run / 流式 / `_provider_registry` | `provider list` / `show` / `test` |
| 内容 | 用户配的 deepseek 等 | 只有内置 `hermes` |

**后果（实测复现）**：
```
$ factory provider add --id deepseek ...     → ✓ 已配置 provider: deepseek
$ factory provider list                      → 只显示 hermes   ← 用户以为没配上
$ factory provider test deepseek             → provider not found: deepseek
```
**这就是"配了却用不了"的根因，比缺功能更致命——它让用户不相信自己配成功了。**

### 3.2 已修复

| 修复 | 做法 | 不新建的东西 |
|---|---|---|
| `provider list` 合并真实生效配置 | 新增 `_control_plane_providers(ctx)`，把 `providers.json` 摊平进列表并标 `default`，旧目录作为回退 | **不新建第三套存储** |
| `provider test` 优先走真实配置 | 命中 `providers.json` 时用 `streaming.stream_chat`（与 chat 同一条路）做真实 HTTP 冒烟；错误给出 `401/base_url/模型名/网络` 四类诊断 | **不新建 adapter** |
| `doctor` key 检查补齐 `.env` | 原来只看 `os.environ`，`provider add` 写进 `.env` 后立刻误报"未设置" | 复用 `streaming.load_env` |
| `doctor` 降级链检查按 provider 数判断 | 只有 1 个 provider 时"无降级链"是正常的，不该判红 | — |

**验证**：
```
$ factory provider list
  deepseek  llm  chat, generation   ACTIVE  *        ← 修复后可��
  hermes    agent ...               ACTIVE
2 providers (default: deepseek)

$ factory provider test deepseek      (错误 key)
provider 冒烟失败: deepseek — HTTPError: HTTP Error 401: Authorization Required
  常见原因: key 无效(401) / base_url 不对 / 模型名不存在 / 网络不通     ← 真实 exit code = 1

$ factory doctor
  ✓ provider doctor: 5/5 项通过
  ✓ localtest: key 已设置   env:LOCALTEST_API_KEY 已设置 ✓（来源: …/.factory/.env）
```

### 3.3 Key 安全（已验证）

- `providers.json` 只存 `api_key_ref: "env:XXX"`，**不含明文**
- 明文写入 `<root>/.env`，权限 `-rw-------`（600）
- 本报告全程未输出任何 key 值

---

## 4. Chat 调用链及修复

### 4.1 修复前的真实断点（全部实测复现）

| # | 断点 | 证据 |
|---|---|---|
| C1 | **多轮上下文丢失（路径 1）**：`chat_turn` 只吃调用方传入的 `history`，服务/进程重启后无历史 | 每轮 LLM 只收到 `system+user` 2 条 |
| C2 | **多轮上下文丢失（路径 2）**：流式分支把所有非 system 消息拼成**一条** user | `_usr = "\n".join(...)` |
| C3 | **多轮上下文丢失（路径 3）**：非流式回退走 `OpenAIProvider.generate`，它只发**一条** `messages` | `openai.py:212` 固定单条 |
| C4 | provider 选择三处不一致 | `stream_chat` 按文件顺序 / `_provider_registry` 用 `selected_provider_id` / list 的 default |

### 4.2 已修复

| 修复 | 做法 |
|---|---|
| C1 | `chat_turn` 在 `history` 为空时**从已落盘会话读历史**（`U.messages`），并把 `human/ai → user/assistant` 归一 |
| C2 | 流式分支按原 role **逐条**构造 `messages`（OpenAI 兼容标准） |
| C3 | 非流式回退优先走 `stream_chat`（不传 `on_delta` 即一次性收全），它发多条消息；失败才回落到 `generate()` |
| C4 | 流式与回退都**显式传** `LLMControlPlane.selected_provider_id()` |

### 4.3 修复后的真实证据

**CLI 三轮（服务端实际收到）**：
```
调用1: n_messages=2 stream=True  roles=['system','user']
调用2: n_messages=4 stream=True  roles=['system','user','assistant','user']
调用3: n_messages=6 stream=True  roles=['system','user','assistant','user','assistant','user']
```
**跨进程持久化（模拟重启）**：
```
新进程读会话 conv-a28ffc086bcd: 6 条消息（human/assistant 交替）
第4轮 → LLM 收到 8 条消息   ← 历史完整续上
```

### 4.4 错误处理（已实测）

| 场景 | 行为 |
|---|---|
| 错误 key | `HTTPError: HTTP Error 401: Authorization Required` + 四类原因提示，exit 1 |
| 端点不可达 | `stream_chat` 返回 `ok=False` + error，**不抛给用户**；回退 `generate` 同样失败后由 CLI 显示 |
| 未配置 provider | 明确提示「用 factory provider add 配一个」，不静默 |

### 4.5 流式验证

`stream: true` + SSE 逐块接收：`_ask_llm2` 实测收到 **7 个 delta 分块**；服务端记录 `stream=True`。

---

## 5. CLI / Web / Desktop 可用性

| 入口 | 状态 | 说明 |
|---|---|---|
| **CLI** `factory` | **USABLE** | 主入口；`start` 交互式聊天、155 个命令注册点 |
| **Web** `/chat` | **USABLE（本轮新增）** | 真实页面 + 多轮 + 历史恢复 + provider 状态灯 |
| Web `/`（任务视图） | USABLE（只读） | 已有 624 行页面 |
| Web `/status` | USABLE | 由 `build_status.py` 生成 |
| **Backend API** | USABLE | 新增 5 个聊天/会话端点，全部委托 CLI 同一实现 |
| **Desktop** | **BROKEN / 未实现** | `apps/desktop/ui` 软链悬空；Rust bridge 只有进程控制；**无聊天** |
| `apps/web`、`apps/mobile` | 空目录 | — |

### 5.1 Web 聊天（本轮新增，真实浏览器验证）

新增端点（全部复用 CLI 逻辑，**不另写会话实现**）：
```
GET  /api/chat/health        → 真实探测 provider 能否解析（非"服务活着"）
GET  /api/conversations      → 会话列表
GET  /api/conversations/{id}  → 消息（刷新恢复靠它）
POST /api/chat               → 一轮对话（委托 chat_turn）
GET  /chat                   → 聊天页面
```

**浏览器实测（Playwright 真实点击）**：
```
title: 对话 · Factory
provider status: localtest · test-model      dot: on
点发送 → msg count: 2 → 回复渲染 "收到2条消息,角色=['system','user']" + "localtest · test-model"
再点发送 → msg count: 4 → "收到4条消息,角色=['system','user','assistant','user']"
```
截图确认：气泡布局、模型标注、状态灯、输入框均正常。

### 5.2 主入口明确性

**结论：CLI 是明确主入口；Web `/chat` 是第二入口且已可用。桌面端不可用（如实标注，未伪装）。**

---

## 6. 基本任务执行情况

### 6.1 实测链路

```
factory create project --name demo --repo-path /tmp/repo
  → ✔ 项目已创建: demo (P-52c8088d)（含语言识别 python）

factory chain "做一个加法函数" --project P-xxx
  ✔ ② 建会话      conv-44df8a6f5fb2
  ✔ ① 定位        新项目（补做）
  ✔ ③ 理解        未抽出事实
  ✔ ④ PRD
  ✗ ⑤ 分析产物    产品定义: PM output is not valid JSON
  ✗ ⑥ 拆解        无 design 产物 ⇒ 先跑 factory arch design
```

### 6.2 判定

| 环节 | 状态 | 说明 |
|---|---|---|
| 聊天提出任务 | ✅ 通 | chain 从会话读需求 |
| 创建 Task/会话 | ✅ 通 | 会话落盘 811B，事件 5 条 |
| 分解工作 | ⚠️ 未到达 | 依赖 design 产物 |
| 调度 | ⚠️ 未到达 | 需任务树 |
| 调用真实执行主体 | ⚠️ 未到达 | 需 runtime + agent |
| 执行 | ⚠️ 未到达 | — |
| 验证 | ⚠️ 未到达 | — |
| 返回结果 | ✅ 通 | 每步失败都如实报告（不伪装成功） |

**关键事实**：chain 期间**真实调用了 29 次 LLM**（服务端记录可查）⇒ 说明链路是真的通的，只是假服务端不返回结构化 JSON。

**结论：F = INCONCLUSIVE。** 产品侧链路贯通到第 5 步；**用真实模型极可能走通全部**，但本轮无权断言。

### 6.3 未绕过 NodeRun

本轮**未**为了"完成任务"而绕过 NodeRun，也**未**扩展 Workforce —— 符合任务边界。

---

## 7. 测试与真实 E2E 证据

### 7.1 回归对比

| 指标 | 基线（HEAD `1b436056`） | 本轮修复后 | 变化 |
|---|---|---|---|
| pytest | **5 failed / 82 passed** | **3 failed / 84 passed** | **改善 2 条** |
| verify.sh 链路接缝 | 71/76 | **73/76** | **改善 2 条** |
| verify.sh 工具健康 | 14 通过 / 2 失败 | 14 通过 / 2 失败 | 持平 |
| ruff（全量） | 1118 | 1118+（新增少量，未清） | 持平 |

**为什么变好**：`provider list` 的合并修复让 `test_all_views_authority` / `test_dashboard_authority` 两条从红转绿（它们本就依赖 provider 列表真实性）。

### 7.2 剩余 3 条失败归因（全部为**历史缺陷**，已在 HEAD 基线复现）

| 测试 | 归因 | HEAD 基线 |
|---|---|---|
| `test_project_detail` | 数据相关：`~/.factory/projects/*/` 无 tasks 目录 | ✅ 同样失败 |
| `test_kanban_board` | 真实缺陷：看板未按项目分屏 | ✅ 同样失败 |
| `test_theme` | 环境相关：非 TTY，真彩 ANSI 不生成 | ✅ 同样失败 |

### 7.3 本轮引入的缺陷（已修复）

| 缺陷 | 原因 | 状态 |
|---|---|---|
| `test_classification_green` 红 | 新增顶层 `doctor` 未在 `registry.py` 登记（R23） | ✅ 已补登记，转绿 |

### 7.4 数据隔离（强制要求核对）

| 检查 | 结果 |
|---|---|
| 隔离机制 | `HOME` 重定向有效（实测 `~/.factory` → `$HOME/.factory`）；`--root` 有效；`FACTORY_ROOT` **无效**（README 正确） |
| 测试期间生产事件数 | 245 → **245**（未变） |
| 生产 `.env` | **未创建** |
| 生产 `providers.json` | **未创建** |
| 所有 E2E | 均在 `mktemp -d` 的 HOME 下进行 |

### 7.5 E2E 证据方式说明（诚实标注）

- **用了**：真实 socket、真实 HTTP、真实 SSE、真实文件持久化、真实浏览器点击
- **没用**：mock 对象 / monkeypatch 的 provider / 伪造返回值
- **无法做**：真实模型回复（无凭据）

---

## 8. 未解决问题与阻塞原因

| # | 问题 | 类型 | 阻塞原因 |
|---|---|---|---|
| **B1** | 真实 LLM 端到端未验证 | **BLOCKED** | 环境无任何 LLM 凭据；不允许索取聊天中的 Secret |
| **B2** | 任务执行链只到第 5 步 | INCONCLUSIVE | 需真实模型返回结构化 JSON（依赖 B1） |
| **B3** | 桌面端不可用 | BROKEN | `apps/desktop/ui` 软链指向已删除的 `factory-console/web/frontend/dist`；tauri 依赖未装；无聊天能力 |
| **B4** | `apps/web`、`apps/mobile` 为空 | 未实现 | 任务边界内暂不做 |
| **B5** | 两套 provider 配置仍并存 | 技术债 | 本轮只做"读侧合并"，**写侧仍只有 `providers.json`**；`providers/catalog.json` 仍是死数据。彻底统一需动 `ProviderStore` 消费方（超出 P0 范围） |
| **B6** | `factory provider add` 的"试连"是假的 | 真实缺陷 | `provider add` 只落库，试连字段实为"已落库"提示（`commands.py` `smoke={"attempted":True,"ok":True,"note":"已落库..."}`）。**未改**（会改变行为，需独立决策） |
| **B7** | 3 条历史测试失败 | 存量 | 见 §7.2 |

---

## 9. 代码修改清单

**共 7 个文件**（全部为仓库既有文件，无新建目录、无新状态机、无第二套实现）

| # | 文件 | 改动 | 行数 | 风险 |
|---|---|---|---|---|
| 1 | `apps/cli/main.py` | `init` 兼容参数；`start --serve`；顶层 `doctor` 分支与打印 | ~40 | 低 |
| 2 | `apps/cli/commands.py` | `_control_plane_providers()`；`provider list` 合并；`provider test` 走真实配置；`doctor` key 检查补 `.env`；降级链按数量判定 | ~110 | 中（provider 相关路径） |
| 3 | `apps/cli/domains/chat.py` | 多轮上下文三处修复；provider 显式选择 | ~55 | **中高**（对话主路径，已实测多轮） |
| 4 | `apps/api/main.py` | 5 个聊天/会话端点 + `/chat` | ~90 | 低（纯新增） |
| 5 | `apps/api/chat.html` | **新建**聊天页面 | 220 | 低 |
| 6 | `scripts/install.sh` | `--root`、`start --serve`、`/api/health`、PID 输出 | ~35 | 低 |
| 7 | `apps/cli/registry.py` | 登记 `doctor`（修 R23 回归） | 1 | 无 |

**未修改**：任何测试文件、任何断言、254 个既有改动、`pyproject.toml` 版本号（按"不 commit"要求未递增）。

---

## 10. 下一阶段建议

### P0（必须，按顺序）

| # | 任务 | 验收 |
|---|---|---|
| 1 | **用户提供真实 API Key**（自己 `export` 或跑 `factory provider add`） | `factory provider test <id>` SUCCESS + 真实模型回复 |
| 2 | 用真实模型重跑 §6.1 chain | 走到 ⑥ 拆解 → 任务树生成 |
| 3 | 修 `provider add` 的假试连（B6） | 配置失败时立即报错，而非"已落库" |

### P1

| # | 任务 |
|---|---|
| 4 | 两套 provider 配置彻底统一（B5）：让 `provider show/usage` 也读真实配置，逐步废弃 `catalog.json` |
| 5 | 修 `test_kanban_board`（按项目分屏） |
| 6 | 桌面端明确标注 DEPRECATED 或修复软链 |

### P2

| # | 任务 |
|---|---|
| 7 | `apps/web` 与 `/chat` 合并为统一界面 |
| 8 | README 更新：`doctor`、`start --serve`、数据根说明 |
| 9 | 254 个未提交改动落库（独立任务） |

---

## 附：本轮未做的事（明确边界）

- ❌ 未扩展 Professional Role / Workforce（按任务要求暂缓）
- ❌ 未安装任何 Agent
- ❌ 未扩展 Capability / MCP / Knowledge
- ❌ 未新建 Runtime / 调度器
- ❌ 未 commit / push
- ❌ 未修改 254 个既有改动中的任何一个
- ❌ 未修改测试以消除失败

---

*本报告为只读审计 + 必要修复的产出，未写入仓库。若需落盘到 `docs/audits/P0-PRODUCT-USABILITY-RECOVERY.md`，请明确指示（按仓库规矩需同时递增版本号并更新 CHANGELOG/WORKLOG）。*

---

## 附录 A：P0.1 + P0.2 轮次更新（2026-11-20 同日）

> 本报告上述内容为 **P0 首轮**结果。同日的 **P0.1 / P0.2 轮次**已完成，本节记录其对本报告结论的修订。
> 详细证据见 `docs/audits/P0-PROVIDER-CONSISTENCY-AND-REAL-LLM.md`。

### A.1 结论修订

| # | 能力 | 首轮结论 | **现行结论** | 变化原因 |
|---|---|---|---|---|
| A | 安装 | ACCEPTED | **ACCEPTED** | 不变 |
| B | 配置 Provider | ACCEPTED | **ACCEPTED（更强）** | 修复了 add 不写 catalog、默认 provider 双源、切换不生效、虚假试连 |
| C | 真实 LLM 调用 | BLOCKED | **BLOCKED** | 仍无凭据（10 个变量全空，`.env` 不存在） |
| D | 聊天与多轮 | ACCEPTED | **ACCEPTED** | 不变（CLI 三轮 / Web 两轮实测） |
| E | 上下文与持久化 | ACCEPTED | **ACCEPTED** | 不变（跨进程恢复 6 条） |
| F | 聊天提出任务并执行 | INCONCLUSIVE | **INCONCLUSIVE** | 仍依赖 C |

### A.2 本轮新修复的 5 处 Provider 不一致

| # | 问题 | 修复 |
|---|---|---|
| P1 | `provider add` 只写 `providers.json`，不写 catalog ⇒ `ProviderStore.default()` 永远 `None` | `_sync_provider_catalog()` 双写，首个 provider 自动成默认 |
| P2 | 因此 `run --plan` 解析不到 provider ⇒ 回退硬编码 `anthropic` | 由 P1 解决（实测 `selector.resolve → deepseek, source=default`） |
| P3 | `provider show <新配的>` → `not found` | 由 P1 解决 |
| P4 | 默认 provider 双源（`fallback_chain[0]` vs `catalog.default`），切换不生效 | 新增 `factory provider use <id>` 同步双写；`list` 的 `*` 以 `providers.json` 为权威 |
| P5 | `_write_env_key` 不跟 `--root` | 改为跟随 `ctx.root` |

### A.3 虚假试连已移除

首轮 §8 的 **B6「provider add 的试连是假的」已被修复**。现为 6 态真实状态机：
`SAVED / CREDENTIAL_PRESENT / CONNECTION_SUCCESS / MODEL_CALL_SUCCESS / FAILED / BLOCKED`

实测：无 key → `BLOCKED` 且明说"尚未验证"；错误 key → `真实连接成功 → 失败`（401 来自 DeepSeek 服务器）。

### A.4 回归（无新增）

| 指标 | 首轮 | P0.1+P0.2 后 |
|---|---|---|
| pytest | 3 failed / 84 passed | **3 failed / 84 passed** |
| verify 链路接缝 | 73/76 | **73/76** |
| 新增回归 | — | **0** |

### A.5 首轮 §8 问题表的现状

| # | 问题 | 现状 |
|---|---|---|
| B1 | 真实 LLM 未验证 | 仍 **BLOCKED** |
| B2 | 任务执行链只到第 5 步 | 仍 INCONCLUSIVE（依赖 B1） |
| B3 | 桌面端不可用 | 仍 BROKEN |
| B4 | `apps/web`/`apps/mobile` 为空 | 未变 |
| B5 | 两套 provider 配置并存 | **已收敛**（`providers.json` 为权威，catalog 跟随） |
| B6 | `provider add` 虚假试连 | **已修复** |
| B7 | 3 条历史测试失败 | 未变（均为存量缺陷） |

### A.6 落盘说明

- 本文件由 P0.1+P0.2 轮次写入仓库 `docs/audits/`
- **未 commit、未 push**；`pyproject.toml` 版本号未递增（因未提交）
- 若正式提交，按 `docs/release.md` 需同步 `pyproject.toml` / `README.md` / `CHANGELOG.md` 三处版本号
