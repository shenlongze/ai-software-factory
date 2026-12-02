# AI Factory OS — RC-04 Agent Identity 死 import 修复

> 日期：2026-11-23 · 实施 + 真实调用验证
> 基线：HEAD `1b43605666709e79b815dfd77812e418f4674f8` · branch `main` · stash 0
> 范围：仅 RC-04。未修改 RC-03 的 Kernel / HTTP / CLI 审计文件，未进入 RC-05。

---

## 结论：**ACCEPTED**

RC-04 已修复：Agent Identity 投影不再导入不存在的
`services.organization.session.agent_registry`，而是通过真实
`plugins.agents.registry.AgentRegistry(AgentStore(...))` 读取 Agent 名称。

- 真实 Agent 名称可正确进入 Identity。
- Registry 缺失/记录缺失仍按现有语义用 `agent_id` 兜底。
- Registry 损坏、导入失败、非法 file 路径均明确失败，不再伪装成功。
- 未创建第二套 Agent Registry 或 Agent Identity 事实源。

---

## 1. 根因

修复前，`src/ai_factory_os/services/organization/identity.py:177-183`：

```python
try:
    from .session.agent_registry import AgentRegistry
    entity = AgentRegistry(agents_file=...).get(agent_id)
    ...
except Exception:
    pass
```

两个问题叠加：

1. 模块路径错误：`ai_factory_os.services.organization.session.agent_registry` 不存在。
2. 即使路径正确，调用契约也错误：真实 `AgentRegistry` 的构造函数是
   `AgentRegistry(store: AgentStore, logger=None)`，不是 `AgentRegistry(agents_file=...)`。

`except Exception: pass` 同时吞掉 `ImportError` 和构造错误，导致该分支从未真正读取
Agent 名称，`project_agent()` 永远退化为 `display_name = agent_id`。

### 修复前实测

```json
{"registered_name":"Alice Agent","projected_name":"A-001","profile_ref":"agent:A-001"}
{"corrupt_registry_result":"silently_succeeded","projected_name":"A-002"}
```

损坏的 `agents.json` 也会被静默吞掉，并继续创建 Identity。

---

## 2. 事实源与调用链

| 对象 | 权威位置 | 职责 |
|---|---|---|
| Agent 领域记录 | `<root>/agents/agents.json` | Agent ID、name、role、skills、状态 |
| Agent 注册表 | `src/ai_factory_os/plugins/agents/registry.py:37` | `AgentRegistry`，基于 `AgentStore` 读写 |
| Identity 主体 | `<root>/identity/identities.json` | `identity_id`、`identity_type`、`profile_ref`、display_name 投影 |

真实调用链：

```text
factory agent add
  → apps/cli/commands.py:446 AgentRegistry(ctx.open_agent_store())
  → AgentStore(<root>/agents)
  → <root>/agents/agents.json

Identity.project_agent(root, agent_id)
  → AgentRegistry(AgentStore(<root>/agents)).get(agent_id)   # 只读
  → Agent.name / Agent.role
  → ensure_identity(... profile_ref="agent:<id>" ...)
  → <root>/identity/identities.json

Identity.resolve_actor_identity(root, actor)
  → identities.json
  → identity_id
```

Agent 名称的唯一事实源仍是 Agent 领域 Store；Identity 只保存投影结果。

---

## 3. 修改内容

### 3.1 正确导入真实 Registry

`src/ai_factory_os/services/organization/identity.py:36-37`：

```python
from ai_factory_os.plugins.agents.registry import AgentRegistry
from ai_factory_os.plugins.agents.store import AgentStore
```

导入错误现在会在模块导入时直接暴露，不再被函数级宽泛异常吞掉。

### 3.2 统一 AgentStore 解析

新增 `_agent_store_for_projection()`，见
`src/ai_factory_os/services/organization/identity.py:171-188`：

- 默认 `<root>/agents/agents.json`，与 `FactoryContext.open_agent_store()` 一致。
- 兼容已有 `agents_file` 参数：
  - `agents.json` 文件路径；
  - agents 目录；
  - 已存在的 `AgentStore` 实例；
  - 空字符串沿用默认 root store。
- 其他 `.json` 文件名明确抛 `ValueError`，避免错读任意文件。

### 3.3 明确 project_agent 契约

见 `src/ai_factory_os/services/organization/identity.py:191-214`：

| 输入/状态 | 行为 |
|---|---|
| 正常 Agent 记录 | `display_name = Agent.name` |
| Agent.name 为空 | 回退 `Agent.role`，再回退 `agent_id` |
| 显式 `display_name` | 显式值优先 |
| Registry 文件不存在 | 按 `agent_id` 投影 |
| Agent 记录不存在 | 按 `agent_id` 投影；不修改 Agent Store |
| Registry JSON/模型损坏 | 抛 `CorruptStoreError`；不创建 Identity |
| Registry 导入/读取异常 | 原样传播 |
| `agent_id` 为空 | 抛 `ValueError`；不写 Identity |

`ensure_identity()` 的幂等/唯一 profile_ref 语义未改，`identities.json` 仍是唯一
Identity 持久化入口。

### 3.4 专项测试

新增 `scripts/test_rc04_agent_identity.py`，共 13 项，覆盖：

- 真实 Registry 模块与构造方式；
- Agent 名称、ID、display_name 映射；
- Identity 幂等与唯一性；
- 缺失 Registry、缺失记录；
- 损坏 Registry；
- 导入失败不被吞；
- 自定义 `agents.json` 路径、AgentStore 实例、空 `agents_file`；
- 空 `agent_id`、非法 `.json` 文件路径；
- Agent Store 只读性。

---

## 4. 真实验证

### 4.1 修复后 Registry → Identity

```json
{"registered_name":"Alice Agent","projected_name":"Alice Agent","profile_ref":"agent:A-001"}
{"corrupt_registry_result":"CorruptStoreError","identity_created":false}
```

### 4.2 真实 CLI 联动

```text
factory --root <隔离 root> agent add --id A-100 --role developer \
  --skills python --name "CLI Agent"
→ ✔ Agent A-100 已注册

Identity.project_agent(<隔离 root>, "A-100")
→ {"identity_id":"I-622c7a08d1","profile_ref":"agent:A-100",
   "display_name":"CLI Agent","identity_type":"agent"}
```

证明 CLI 写入的 Agent 领域记录与 Identity 投影读取的是同一事实源。

### 4.3 测试结果

| 测试 | 结果 |
|---|---|
| RC-04 专项 | `13 passed` |
| RC-04 + Execution closure + Architect 回归 | `32 passed`（专项新增前） |
| `ruff check` | 全绿 |
| `ruff format --check`（新增测试） | 已格式化 |
| 全量 pytest | `1219 passed, 1 skipped`（432.19s） |
| 最终专项 + Markdown 链接 | `41 passed` |
| `check_architecture.py --rule R3` | 既有工作区 67 条跨域红线；均不在本轮修改文件，未扩大范围处理 |

---

## 5. 修改文件

| 文件 | 修改 |
|---|---|
| `src/ai_factory_os/services/organization/identity.py` | 修正 Registry import/构造；新增 AgentStore 解析；移除宽泛异常；明确缺失/损坏行为 |
| `scripts/test_rc04_agent_identity.py` | 新增 13 项专项测试 |
| `docs/audit/AI_FACTORY_OS_RD005_CROSS_REVIEW.md` | 将 RC-04 问题记录标记为已修复，并追加修复记录 |
| `docs/audit/AI_FACTORY_OS_RC04_AGENT_IDENTITY_IMPORT_FIX.md` | 本实施报告 |

未修改 `plugins/agents/*`、`infrastructure/plugins/*`、MCP、Plugin Kernel 或 RC-03 文件。
`identity.py` 在进入本轮前已含未提交的 `timezone → UTC` 调整，本轮原样保留，未回退或覆盖。

---

## 6. 已知边界

- 已存在的历史 Identity 记录不会因本修复被自动重写；`ensure_identity()` 保持原有幂等语义。
  历史 `display_name` 若已退化为 ID，需要后续显式 reconcile/迁移任务处理。
- `agents_file` 只支持 `AgentStore` 的 `agents.json` 契约；其他 JSON 文件名明确拒绝。
- 本轮不合并 Agent/Skill Registry，不迁移 Identity 存储，不接入 Plugin Kernel。

---

## 7. 生产与 Git 保护

- 所有验证使用 `/tmp` 隔离 root 与隔离 `HOME`/XDG 目录。
- 未访问或修改生产 `~/.factory`。
- 未执行 commit / push / reset / clean / stash / checkout / restore。
- 起始 HEAD `1b43605666709e79b815dfd77812e418f4674f8`，branch `main`，stash 0。
- 工作区条目从 372 变为 375：新增 `scripts/test_rc04_agent_identity.py`、本报告；
  `identity.py` 为本轮修改；`AI_FACTORY_OS_RD005_CROSS_REVIEW.md` 原已未跟踪，本轮更新其 RC-04 状态。
- 未修改生产版本号或其他 Agent 正在修改的 RC-03 文件。
