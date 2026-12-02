# P0.1 + P0.2 — Provider 一致性与真实 LLM 验收

> 日期：2026-11-20 · 仓库：`ai-software-factory` · 分支 `main` @ `1b436056`（未变）
> 本轮**未 commit / 未 push**；254 个既有改动完整保留（备份核对 254/254）。
> 生产数据：`~/.factory` 事件数 **245 → 245**（未污染）。
> 全程未输出任何 Secret。

---

## 0. 结论摘要

| 项 | 结论 |
|---|---|
| **真实 LLM（C）** | **BLOCKED** —— 环境中不存在任何 LLM 凭据（10 个常见变量全空，`~/.factory/.env` 不存在） |
| **Provider 一致性** | **ACCEPTED** —— 已修复 5 处不一致，读写方全部收敛到同一权威语义 |
| **虚假试连** | **ACCEPTED** —— 已彻底移除，改为 6 态真实状态机 |
| **回归** | **0 新增回归**（pytest `3 failed/84 passed`、verify `73/76`，与上一轮完全一致） |

**一句话**：Provider 的「配置 → 解析 → 连接 → 调用 → 诊断」现在是**一条一致、可诊断、可审计的链**；唯一断点是缺一把真实 key，这只能由用户提供。

---

## 1. 现状保护（强制要求核对）

```
$ git branch --show-current          → main
$ git rev-parse HEAD                 → 1b436056e66709e79b815dfd77812e418f4674f8
$ git status --porcelain | wc -l     → 258   (254 既有 + 3 修改 + 1 新文件)
$ 254 改动备份完整性                  → 254/254（wt-versions 逐字节核对）
$ ~/.factory/factory.db events       → 245（本轮开始前 245）
$ ~/.factory/providers.json          → 不存在（未被测试污染）
$ ~/.factory/.env                    → 不存在
```

所有测试均在 `mktemp -d` 的隔离 `HOME` 下执行；`--root` 与 `HOME` 两种隔离方式均已实测有效。

---

## 2. 真实 LLM 验收 —— **BLOCKED**

### 2.1 凭据只读检查（不显示任何值）

| 变量 | 结果 |
|---|---|
| `DEEPSEEK_API_KEY` | 无 |
| `OPENAI_API_KEY` | 无 |
| `ANTHROPIC_API_KEY` | 无 |
| `OPENROUTER_API_KEY` | 无 |
| `GLM_API_KEY` | 无 |
| `KIMI_API_KEY` / `MOONSHOT_API_KEY` | 无 |
| `MINIMAX_API_KEY` / `XIAOMI_API_KEY` / `NVIDIA_API_KEY` | 无 |
| `~/.factory/.env` | 文件不存在 |

**⇒ 真实模型的 3 轮对话无法执行，标记 BLOCKED。未伪造任何成功。**

### 2.2 已能证明"链路真实"到什么程度

虽然拿不到有效 key，以下**真实事实**已证明到 HTTP 层：

```
$ factory provider test real   (base_url = 真实 https://api.deepseek.com/v1/chat/completions)
provider 冒烟失败: real — HTTPError: HTTP Error 401: Authorization Required
  常见原因: key 无效(401) / base_url 不对 / 模型名不存在 / 网络不通
真实 exit = 1
```

**这条 401 来自 DeepSeek 服务器本身**，证明：
- provider 配置被正确解析（base_url / model / env 引用）
- Authorization 头确实发出
- 真实网络往返成功
- 错误被诚实地翻译成用户能懂的原因

**但"模型返回了内容"没有发生 → `MODEL_CALL_SUCCESS` 未达成 → C 只能是 BLOCKED。**

### 2.3 用户补上 key 后的验收命令

```bash
export DEEPSEEK_API_KEY=<你的 key>          # 或 factory provider add 交互式粘贴
factory provider add --id deepseek \
  --base-url https://api.deepseek.com/v1/chat/completions \
  --models deepseek-chat --env DEEPSEEK_API_KEY --non-interactive
# 应看到: 配置已保存 → key 已找到 → 真实连接成功 → 真实模型调用成功
factory start    # 三轮对话
```

---

## 3. Provider 配置一致性（核心交付）

### 3.1 两套存储的真实定位（先讲清，再说修法）

| | `providers.json` | `providers/catalog.json` |
|---|---|---|
| 层 | **配置层**（用户真实设定） | **目录层**（能力元数据 + 默认值） |
| 写方 | `factory provider add` | `ProviderStore.save_definition` |
| 读方 | chat / 执行 / streaming / `_provider_registry` | `provider list/show/test/compare/recommend`、`run --plan`、dashboard |
| 设计意图 | 权威配置 | 内置能力目录 |

### 3.2 实测到的 5 处不一致（修复前）

| # | 问题 | 证据 |
|---|---|---|
| **P1** | `provider add` **只写 providers.json，不写 catalog** ⇒ `ProviderStore.default()` 永远是 `None` | 实测：add 后 `default: None`, `defs: []` |
| **P2** | 因此 `run --plan` 的 `selector.resolve(registry_default=None)` 解析不到 ⇒ 回退硬编码 `anthropic` | 代码链：`commands.py:1673` |
| **P3** | `provider show <新配的>` → `provider not found` | 实测 |
| **P4** | 默认 provider 有**两个来源**：`providers.json.fallback_chain[0]` vs `catalog.default` ⇒ 改一个另一个不动 | 实测：设 catalog default=pB，list 仍显示 pA |
| **P5** | `_write_env_key` 硬编码 `~/.factory`，**不跟 `--root`** | 代码：`Path.home()/".factory"/".env"` |

### 3.3 修复方案（不新建第三套存储）

| 修复 | 做法 | 权威定义 |
|---|---|---|
| **P1** | `provider add` 写完 `providers.json` 后调 `_sync_provider_catalog()`，同步登记 catalog；**第一个 provider 自动成为默认** | 配置层先写，目录层跟随 |
| **P2** | 由 P1 自动解决（catalog 有 default ⇒ selector 层 4 命中） | — |
| **P3** | 同 P1（show 读 catalog） | — |
| **P4** | 新增 `factory provider use <id>`：**同时写** `providers.json.fallback_chain` 和 `catalog.default`；`provider list` 的 `*` 以 `providers.json` 为准 | **`providers.json` 为权威** |
| **P5** | `_write_env_key(..., root=ctx.root)` 跟随数据根 | — |

### 3.4 修复后：11 个生产消费方的统一语义

| 消费方 | 读什么 | 一致性 |
|---|---|---|
| `provider add` | 写 providers.json + catalog | ✅ 双写 |
| `provider list` | providers.json 合并 catalog，`*` 取 `selected_provider_id` | ✅ |
| `provider show` | catalog（已由 add 同步） | ✅ |
| `provider test` | **providers.json 优先**，真 HTTP 冒烟 | ✅ |
| `provider doctor` | providers.json（含 `.env` key 检查） | ✅ |
| `provider use` | 双写（新增） | ✅ |
| chat（`_ask_llm2`/`chat_turn`） | providers.json `selected_provider_id` | ✅ |
| execution（`run --plan`） | catalog default（已同步） | ✅ |
| dashboard | catalog | ✅ |
| `product_workflow_resume` / `intelligence evaluate` | catalog | ✅ |
| streaming / `_provider_registry` | providers.json | ✅ |

**唯一权威 = `providers.json`（配置/选择）；`catalog.json` 降级为它的镜像 + 内置能力目录。** 两者不再各说各话。

### 3.5 向后兼容（不能破坏旧用户）

**场景：只有旧 catalog、没有 providers.json**

```
$ 造 legacy catalog (default=legacy-openai)
$ factory provider list
  hermes         agent  ...            ACTIVE
  legacy-openai  cloud  chat   1.0.0    ACTIVE  *
  2 providers (default: legacy-openai)

$ chat_turn("hi")
  → （没配置 LLM provider —— 用 factory provider add 配一个, 我才能跟你对话。）
```

**结论**：旧数据仍可用、仍能显示、仍能作默认；chat 诚实报告缺 LLM 而**不崩溃、不伪造**。**未删除任何旧配置。**

### 3.6 Provider 切换验收（修复 P4 后）

```
$ factory provider list            → pA *   (default: pA)
$ factory provider use pB          → 已切换（chat / 执行 / list 三处同一来源）
$ factory provider list            → pB *   (default: pB)
$ chat 一轮                        → meta model: model-B | provider: pB
$ 服务端记录                       → last model: model-B   ← 端到端一致
```

---

## 4. 虚假试连修复

### 4.1 修复前的真实情况（代码证据）

```python
# commands.py 修复前
smoke = {"attempted": True, "ok": True,
         "note": "已落库; 用 `factory provider test ...` 做一次真实冒烟"}
```

⇒ 只要写文件成功就报 `ok: True`，**从未发出任何网络请求**。用户会以为连上了。

### 4.2 修复后：6 态真实状态机

| 状态 | 含义 | 由什么证明 |
|---|---|---|
| `SAVED` | 写入 providers.json 成功 | 本地文件（事实） |
| `CREDENTIAL_PRESENT` | 能解析出 key（env 或 `.env`） | 本地解析（事实） |
| `CONNECTION_SUCCESS` | **真实 HTTP 有响应**（含 4xx） | 远端服务器（事实） |
| `MODEL_CALL_SUCCESS` | **真实模型返回了内容** | 远端模型（事实） |
| `FAILED` | 明确失败 | 真实错误 |
| `BLOCKED` | 无法验证（缺凭据） | 前置缺失 |

### 4.3 三场景实测输出

**① 无 key（BLOCKED，不报成功）**
```
✓ 已配置 provider: deepseek
  状态   : 配置已保存 → 无法验证（缺凭据）
  真连   : — 未执行（没有 key ⇒ 无法发起真实请求）
           配置已保存，但**尚未验证**能否真正连上。
```

**② 有 key 但无效（真实连到 DeepSeek）**
```
  状态   : 配置已保存 → key 已找到 → 真实连接成功 → 失败
  真连   : ✗ HTTPError: HTTP Error 401: Authorization Required
```
⇒ **准确区分了"连上了"和"模型调用失败"**（401 = 服务器答复，不是网络不通）。

**③ key 有效（本机尽力验证，用本地 OpenAI 兼容端点）**
```
  状态   : 配置已保存 → key 已找到 → 真实连接成功 → 真实模型调用成功
  真连   : ✓ 模型回复: ...
```
> ⚠️ ③ 用的是**本地兼容端点**，证明**代码路径**正确；**不能**用来证明真实模型可用（见 §2）。

---

## 5. 回归验收

### 5.1 隔离机制有效性（先证明再用）

| 方式 | 实测 |
|---|---|
| `HOME=<tmp>` | ✅ `factory status` 指向 `<tmp>/.factory` |
| `--root <dir>` | ✅ 全部数据落在该目录 |
| `FACTORY_ROOT=<dir>` | ❌ **不生效**（README 正确）—— 已记入文档风险 |

### 5.2 逐项验收

| # | 项 | 结果 | 证据 |
|---|---|---|---|
| 1 | CLI Provider 配置 | ✅ | `provider add` SAVED + catalog 同步 |
| 2 | CLI Provider Test | ✅ | 真实 401 / 本地 SUCCESS，exit code 正确 |
| 3 | Provider List | ✅ | 显示真实配置，`*` 取权威来源 |
| 4 | Provider Doctor | ✅ | 5/5 全绿（含 key 来源显示） |
| 5 | CLI Chat | ✅ | 三轮 2→4→6 条消息 |
| 6 | Web Chat | ✅ | `/chat` 200，两轮 2→4 |
| 7 | 多轮聊天 | ✅ | role 结构 `system,user,assistant,user,...` |
| 8 | Provider 切换 | ✅ | `use pB` 后 chat 实际用 model-B |
| 9 | 错误 Key 诊断 | ✅ | 401 + 四类原因，exit=1 |
| 10 | 持久化 + 重启恢复 | ✅ | 新进程恢复 6 条消息；Web 刷新恢复 4 条 |

### 5.3 测试结果对比

| 指标 | 上一轮基线 | 本轮 | 变化 |
|---|---|---|---|
| pytest | 3 failed / 84 passed | **3 failed / 84 passed** | **0** |
| verify 链路接缝 | 73/76 | **73/76** | **0** |
| R23 命令登记 | 绿 | **绿** | 0 |
| ruff 全量 | 1118 | 1118 | 0 |

### 5.4 失败归因（区分历史 / 新增）

| 测试 | 归因 | 是否本轮引入 |
|---|---|---|
| `test_project_detail` | 数据相关（项目无 tasks 目录） | ❌ 历史（HEAD 复现） |
| `test_kanban_board` | 真实缺陷（看板未按项目分屏） | ❌ 历史（HEAD 复现） |
| `test_theme` | 环境相关（非 TTY） | ❌ 历史（HEAD 复现） |

**本轮新增回归：0。**

---

## 6. 代码修改清单（本轮 P0.1+P0.2）

| # | 文件 | 改动 | 风险 |
|---|---|---|---|
| 1 | `apps/cli/commands.py` | 6 态状态机；`_sync_provider_catalog`；`cmd_provider_use`；`_read_env_key`；`_write_env_key(root=)`；list 权威 default | 中（provider 主路径，已实测） |
| 2 | `apps/cli/main.py` | `provider use` 子命令；add 打印 6 态 | 低 |
| 3 | `apps/cli/domains/chat.py` | （上一轮）：多轮上下文 3 处 + provider 显式选择 | 中高（已验证） |
| 4 | `apps/api/main.py` | （上一轮）：5 个聊天端点 | 低 |
| 5 | `apps/api/chat.html` | （上一轮）：新建聊天页 | 低 |
| 6 | `scripts/install.sh` | （上一轮）：`--root` / `start --serve` / `/api/health` | 低 |
| 7 | `apps/cli/registry.py` | （上一轮）：登记 `doctor` | 无 |

**未修改**：测试文件、任何断言、254 个既有改动、`pyproject.toml` 版本号（未 commit 故未递增）。

---

## 7. 未解决问题

| # | 问题 | 类型 | 说明 |
|---|---|---|---|
| **B1** | 真实 LLM 调用未验证 | **BLOCKED** | 需用户提供 key |
| B2 | `apps/desktop` 不可用 | BROKEN | 软链悬空、无 tauri 依赖、无聊天能力 |
| B3 | `catalog.json` 仍是"镜像"而非"派生" | 技术债 | 两处写入靠显式双写；未来应改为从 providers.json 派生 |
| B4 | 无 `provider remove` | 未实现 | `ProviderStore.remove_definition` 存在但无 CLI 入口 |
| B5 | `FACTORY_ROOT` 环境变量无效 | 文档陷阱 | README 已正确说明不认；但 `main.py:4773` 仍设置它（无害但易误导） |

---

## 8. 下一阶段建议

1. **用户提供 key** → 执行 §2.3 三条命令 → C 从 BLOCKED 转 ACCEPTED
2. 用真实模型重跑 `factory chain`（上一轮卡在 ⑤ 分析产物的 JSON 解析）
3. `catalog.json` 改为从 `providers.json` **派生**（消除双写）
4. 补 `provider remove`

---

*本轮完成 P0.1（真实 LLM 验收 = BLOCKED）与 P0.2（Provider 一致性 = ACCEPTED），未进入 Workforce 或 T1。*
