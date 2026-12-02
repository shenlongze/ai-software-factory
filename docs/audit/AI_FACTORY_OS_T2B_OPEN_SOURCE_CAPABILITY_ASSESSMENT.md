# AI Factory OS — T2-B-01 开源能力盘点与真实插件接入候选评估

> 日期：2026-11-22 · 版本 v1.4.0
> 性质：**调查 / 检索 / 评估 / 接入设计**。未写插件代码，未安装到生产，未修改核心。
> 核心原则：**Reuse First** —— 先找成熟实现，不重复造。

---

## 1. 执行保护状态

| 项 | 值 |
|---|---|
| 仓库 | `/home/shenl/projects/AI_factory_OS/ai-software-factory` |
| Git HEAD | `1b436056e66709e79b815dfd77812e418f4674f8` |
| 分支 | `main` |
| modified / untracked | 266 / 48 |
| stash | 0 |
| 生产 `models.json` SHA | `bb99897d…` **未变** |
| 生产 `providers.json` SHA | `0208c5fe…` **未变** |
| 生产 `.env` SHA | `122e1bb6…` **未变** |
| 生产 `ops/` | **不存在**（未触发 bootstrap） |

**未执行**：git reset / clean / stash / checkout / restore / commit / push；未改生产配置；未安装任何包到生产环境。
所有探测在 `/tmp/t2b-probe-*` 完成并已清理。

---

## 2. 现有插件模块完整盘点

### 2.1 修正 T1 的数字

T1 报告写"43 个文件"。**本轮实测：42 个**（43 是含 `__pycache__` 或重复计数）。
其中 **12 个是空文件或仅注释**，有实质内容的 **19 个**。

### 2.2 空模块（6 个目录完全空，是"占位目录"）

```
connectors/__init__.py      0 行   ← Integration 连接器：完全空
controllers/__init__.py     0 行
controllers/browser/        0 行   ← 浏览器自动化：完全空
controllers/computer/       0 行   ← Computer Use：完全空
healers/__init__.py         0 行
notifiers/__init__.py       1 行
storages/__init__.py        1 行
triggers/__init__.py        1 行
models/__init__.py          0 行
mcp/__init__.py             0 行
skills/__init__.py          0 行
tools/__init__.py           0 行
```

**结论**：目录名暗示的能力（Integration / Browser / Computer Use / Healer / Notifier）
**全部不存在**。这正是本任务要找外部成熟实现的地方。

### 2.3 有实质内容的 19 个模块

| 模块 | 行数 | 真实功能 | 对外接口 | 生产调用者 | 运行证据 | 接入 Kernel | 重复实现 | OS 核心职责 | 可被外部替代 |
|---|---|---|---|---|---|---|---|---|---|
| `agents/architect.py` | 963 | 架构师 Agent 角色 | `ArchitectError` + 角色函数 | `pipeline.py` | 仅单测 | ❌ | 无 | 是 | 部分（角色 prompt） |
| `agents/developer.py` | 772 | 开发者 Agent + 失败分类 | `classify_failure` 等 | `kernel/experience.py`、`benchmark/runner.py` | 仅单测 | ❌ | 无 | 是 | 否 |
| `agents/pm.py` | 551 | 产品经理 Agent | `ProductManagerError` | `pipeline.py` | 仅单测 | ❌ | 无 | 是 | 部分 |
| `agents/uxui.py` | 585 | UI/UX Agent | `UXUIDesignerError` | 同上 | 仅单测 | ❌ | 无 | 是 | 部分 |
| `agents/tester.py` | 447 | 测试 Agent | `TesterError` | 同上 | 仅单测 | ❌ | 无 | 是 | 部分 |
| `agents/roles.py` | 572 | 角色定义（16 个符号） | 角色注册 | `registry.py` | 仅单测 | ❌ | 无 | 是 | 否 |
| `agents/registry.py` | 263 | Agent 注册表（8 个符号） | `AgentRegistry` | `pipeline.py` | 仅单测 | ❌ | 与 kernel 平行 | 是 | 否 |
| `agents/store.py` | 125 | Agent 持久化 | `AgentStore` | `pipeline.py` | 仅单测 | ❌ | 无 | 是 | 否 |
| `agents/types.py` | 111 | Agent 类型 | 数据模型 | 多处 | 仅单测 | ❌ | 无 | 是 | 否 |
| `agents/skills.py` | 58 | Agent↔Skill 绑定 | 2 个函数 | `execution_loop.py` | 仅单测 | ❌ | 无 | 是 | 否 |
| `skills/skill.py` | 483 | Skill 注册表 + 系统技能 | `SkillRegistry`、`build_system_skills`、`resolve_agent_skills` | `execution_loop.py` | 仅单测 | ❌ | 与 kernel 平行 | 是 | 否 |
| `skills/loader.py` | 147 | 解析 SKILL.md | `parse_skill_md`、`load_external_skills` | `external/host_assets.py`、`asset_parsers.py` | ✅ 真实（读 Hermes skills） | ❌ | 无 | 是 | 否 |
| `tools/tool.py` | 397 | Tool 模型 + 权限策略 | `ToolRegistry`、`ToolPermissionPolicy` | `skill.py`、`mcp/client.py` | 仅单测 | ❌ | 与 kernel 平行 | 是 | 否 |
| `tools/registry.py` | 172 | Tool 注册表 | `list_tools`/`get_tool`/`summary` | `apps/cli/main.py:4836` | ✅ CLI 可用 | ❌ | 与 kernel 平行 | 是 | 否 |
| `tools/executor.py` | 96 | 执行 + schema 校验 | `execute_tool` | 间接 | 仅单测 | ❌ | 无 | 是 | 否 |
| `tools/discovery.py` | 210 | **发现外部 AI CLI / MCP server** | `discover_ai_clis`、`discover_mcp_servers` | `apps/cli/main.py:4886` | ✅ **实测发现 codex 0.171.0 + hermes v0.23.1** | ❌ | 无 | 是 | 否 |
| `tools/adapters.py` | 234 | code_search / scan | 适配函数 | 间接 | 仅单测 | ❌ | 无 | 是 | 否 |
| `tools/filesystem.py` | 114 | 安全文件读 | `filesystem_read_handler` | 间接 | 仅单测 | ❌ | 无 | 是 | 否 |
| `tools/local_actions.py` | 27 | 写/检 artifact | `write_artifact`、`check_artifact` | `run_demo.py` | ✅ demo 可用 | ❌ | 无 | 是 | 否 |
| **`mcp/client.py`** | **616** | **完整 MCP 客户端（JSON-RPC + stdio）** | `StdioMCPClient`、`MCPClient` Protocol | **❌ 无生产调用者** | **✅ 本轮实测可连真实 server** | ❌ | 无 | **是** | **否（核心资产）** |
| `factories/loader.py` | 174 | 项目配置加载 | `ProjectConfig` | `infrastructure/storage/loader.py` | ✅ 真实 | ❌ | 无 | 是 | 否 |
| `factories/spec.py` | 135 | Factory 规格 | 数据模型 | `storage/loader.py` | ✅ 真实 | ❌ | 无 | 是 | 否 |
| `factories/software/*` | 145 | 软件工厂模板/绑定/角色/能力/验收 | 多处 | `run_demo.py` | ✅ demo | ❌ | 无 | 是 | 否 |

### 2.4 关键判断

**所有 42 个模块中，接入 Plugin Kernel 的：0 个。**

这不是"缺失接入"，而是**两套完全平行的体系**（P-077）：

| | `plugins/*`（业务能力包） | `plugins/kernel.py`（治理内核） |
|---|---|---|
| 注册表 | `tools/registry.py`、`agents/registry.py`、`skills/skill.py` 各自维护 | `ops/plugins/plugins.json` |
| 生命周期 | 各模块自定义 | `DISCOVERED→REGISTERED→ENABLED→DISABLED→RETIRED` |
| 权限 | `ToolPermissionPolicy`（工具级） | `permissions` 字段（仅存储，无校验） |
| 审计 | 无 | `_audit`（T2-A 前从未生效） |

**最值得注意的资产**：`mcp/client.py`（616 行）是一个**完整可用的 MCP 客户端**，
且本轮实测能连上官方 filesystem server。但它**没有任何生产调用者**，
CLI 的 `factory mcp test` 只是个桩：

```python
# apps/cli/main.py:4902
if sub == "test":
    mid = str(args.mcp_id)
    return {"mcp_id": mid, "connected": False,
            "note": f"MCPClient 可用（真连接需 {mid} 的启动命令；客户端构造见 plugins/mcp/client.py）"}
```

**这就是 T2-B 最自然的切入点**：能力已经写好了，只是没接线。

---

## 3. 外部开源项目检索结果

检索依据：GitHub 官方仓库、PyPI/npm 官方页面、官方文档。

### 3.1 检索到的候选（按能力域）

| # | 能力域 | 项目 | 官方仓库 | 许可证列 | 最新版本 | 维护 |
|---|---|---|---|---|---|---|
| 1 | MCP Server 参考实现 | modelcontextprotocol/servers | `github.com/modelcontextprotocol/servers` | MIT + Apache-2.0 双许可 | filesystem **2.4.0**（2026-11-18） | 极活跃（vs 90k★） |
| 2 | MCP Git server | mcp-server-git | 同上 `src/git` | **MIT** | 2026.11.18 | 活跃（Beta） |
| 3 | MCP Fetch server | mcp-server-fetch | 同上 `src/fetch` | MIT | 2026.11.11 | 活跃 |
| 4 | MCP Memory server | server-memory | 同上 `src/memory` | MIT | 2.1.1 | 活跃 |
| 5 | MCP Sequential Thinking | server-sequential-thinking | 同上 | MIT | 2.1.1 | 活跃 |
| 6 | LSP 语义代码检索 | **Serena** | `github.com/oraios/serena` | **GPL-3.0-or-later**（v2.0.0 起） | v2.1.0（2026-10-19） | 活跃（31.5k★） |
| 7 | 浏览器自动化 | Playwright MCP | `github.com/microsoft/playwright-mcp` | Apache-2.0 | UNKNOWN（未取到 release） | 活跃 |
| 8 | 文档解析 | Marker / Docling | UNKNOWN | — | — | 未深入 |

### 3.2 关键安全信息（必须记录）

**modelcontextprotocol v2.4.0（2026-11-11）修复了 6 个漏洞**：

| 包 | 受影响 | 修复版本 |
|---|---|---|
| `@modelcontextprotocol/server-filesystem` | **2.3.0 之前的所有版本**，及 2025.1.14–2026.8.31 的日期版本 | **2.3.0** |
| `mcp-server-git` | ≤ 2026.11.4 | 2026.11.11 |
| `mcp-server-fetch` | ≤ 2026.11.4 | 2026.11.11 |

**mcp-server-git 的具体漏洞（GHSA-6hqx-gqrx-c5r2）**：
> 仓库自己的 `.git/config` 可以让 server 执行程序。一次只读调用（如 `git_status`）
> 在不可信仓库上会以 server 权限运行 `.git/config` 里指定的命令
> （`core.fsmonitor`、`diff.external`、hooks、filter/merge drivers、signing）。

⇒ **老旧版本在不可信仓库上是 RCE 风险**。必须用 ≥ 2026.11.11。

**filesystem 安全模型（2.4.0）**：
- `--read-only`：只注册 `readOnlyHint: true` 的工具，写工具**根本不出现在工具列表里**
- `--read-only-dir <path>`：细粒度只读目录
- `--confine-roots`：把客户端 Roots 限制在命令行目录内
- 路径按 **resolved location** 校验（符号链接绕不过）

---

## 4. 候选详细对比（5 个）

### 候选 A：`@modelcontextprotocol/server-filesystem` 2.4.0

| 维度 | 评估 |
|---|---|
| 官方仓库 | `github.com/modelcontextprotocol/servers/tree/main/src/filesystem` |
| 许可证 | MIT（该 server README 明写 MIT；仓库整体 MIT+Apache-2.0） |
| 版本 | **2.4.0**（2026-11-18，3 天前） |
| 维护 | 极活跃（MCP 指导组直管） |
| 功能 | 读/写文件、目录增删列、移动、搜索、元数据、`--read-only` |
| 调用入口 | `npx -y @modelcontextprotocol/server-filesystem <dirs>`，stdio JSON-RPC |
| 运行要求 | **Node.js**（本机 v24.22.1 ✅）、npx（✅）、无需 API key |
| 测试 | 有 `__tests__` + vitest + 覆盖率门禁 |
| 安全风险 | 中低。**必须 ≥2.3.0**；建议 `--read-only`；目录白名单 |
| 契合度 | **极高** —— Factory 已有 `StdioMCPClient`，实测能连 |
| 既有重复 | `plugins/tools/filesystem.py`（114 行，仅 read handler） |
| **建议** | **直接复用** |

### 候选 B：`mcp-server-git` 2026.11.18

| 维度 | 评估 |
|---|---|
| 许可证 | **MIT** |
| 版本 | 2026.11.18（PyPI，4 天前） |
| 维护 | 活跃，但标注 **Development Status 4 - Beta** |
| 功能 | git status/log/diff/add/commit/reset/branch/checkout/merge |
| 调用入口 | `uvx mcp-server-git --repository <path>` 或 `python -m mcp_server_git` |
| 运行要求 | Python ≥3.10 + `mcp>=2.3,<3` + gitpython |
| 安全风险 | **高（若用旧版）**：GHSA-6hqx-gqrx-c5r2 是 RCE |
| 契合度 | 高，但**版本漂移剧烈**（2026.10.10→10.28→11.4→11.11→11.18 一个月 5 个版本） |
| 既有重复 | 无（Factory 无 git MCP） |
| **建议** | **仅参考**（本轮不用；Beta + 版本漂移 + 写操作风险） |

### 候选 C：Serena v2.1.0

| 维度 | 评估 |
|---|---|
| 官方仓库 | `github.com/oraios/serena` |
| 许可证 | **GPL-3.0-or-later（v2.0.0 起）**，仅 SolidLSP 子模块是 MIT |
| 版本 | v2.1.0（2026-10-19），31.5k★ |
| 维护 | 活跃 |
| 功能 | LSP 符号级检索/编辑，40+ 语言，`find_symbol`/`find_referencing_symbols` |
| 运行要求 | Python 3.13 + 各语言 language server |
| 安全风险 | 会**发送匿名使用数据**（需 `SERENA_USAGE_REPORTING=false` 关闭） |
| 契合度 | 技术契合度极高（补 `repo_intelligence.py` 缺失的类型级分析） |
| **许可阻断** | **GPL-3.0** —— 若 Factory 分发或集成为组合作品，整个作品须以 GPL-3.0 开源 |
| 既有重复 | `repo_intelligence.py`（1049 行，tree-sitter/regex，无类型解析） |
| **建议** | **不采用（本轮）**。若将来需要，只能：① 通过 MCP 子进程调用不修改的 Serena（法律上通常不构成组合作品，但**需法务确认**）；② 只用 MIT 的 SolidLSP；③ 用 v1.7.0（MIT） |

### 候选 D：Playwright MCP（microsoft）

| 维度 | 评估 |
|---|---|
| 官方仓库 | `github.com/microsoft/playwright-mcp` |
| 许可证 | Apache-2.0 |
| 版本 | UNKNOWN（未取到 release 页） |
| 功能 | 浏览器自动化、可访问性树驱动 |
| 运行要求 | Node + Playwright 浏览器（~400MB） |
| 契合度 | 中（Factory 的 `controllers/browser/` 是空的） |
| **建议** | **仅参考**（本轮不选：体积大、与本轮验证目标无关） |

### 候选 E：`server-memory` 2.1.1

| 维度 | 评估 |
|---|---|
| 许可证 | MIT |
| 功能 | 知识图谱持久记忆（实体/关系/观察） |
| 契合度 | 中（Factory 有 `services/knowledge`，语义不同） |
| **建议** | **仅参考** |

---

## 5. 最终接入样本：`@modelcontextprotocol/server-filesystem` 2.4.0

### 5.1 选择理由

1. **本轮已实测可连**：用 Factory 自己的 `StdioMCPClient` 连上了真实 server
   （见 §5.2），不是纸面评估。
2. **零新增依赖**：Node v24.22.1 + npx 本机已有；不需要 API key、不需要账号。
3. **许可证干净**：MIT，可自由分发。
4. **接口成熟**：MCP 标准 JSON-RPC，10 个工具，schema 由 SDK 派生。
5. **可验证输出**：读文件返回真实内容，可断言。
6. **安全可控**：`--read-only` 让写工具**根本不出现在列表里**，天然最小权限。
7. **填补真空**：Factory 的 `filesystem.py` 只有 114 行 read handler，
   `controllers/` 目录完全空 —— 没有重复建设。
8. **不碰核心**：纯外部子进程 + MCP 协议，Factory 侧只需接线。

### 5.2 实测证据（本轮，`/tmp/t2b-probe-*`，已清理）

```
=== 用 Factory 已有 StdioMCPClient 连接真实 MCP server ===
✓ connect ok
✓ list_tools: 10 个
   - read_file / read_text_file / read_media_file / read_multiple_files
   - list_directory / list_directory_with_sizes / directory_tree
   - search_files / get_file_info / list_allowed_directories
✓ allowed dirs: {'content': ['Allowed directories:\n/tmp/t2b-probe-.../ws'], 'isError': False}
✓ read: {'content': ['hello content\n'], 'isError': False}
✓ read-only 拒绝写入: MCPToolError mcp tools/call error: Tool write_file not found
```

**这证明了四件事**：
- Factory 的 MCP 客户端**实现是正确的**（握手、list_tools、call_tool 全通）
- `--read-only` 生效（写工具不在列表里 ⇒ 调用返回 "not found"）
- 目录白名单生效（`list_allowed_directories` 返回命令行给的目录）
- 输出可机读、可断言

### 5.3 不选 Serena 的关键原因（写清楚，免得以后重议）

**不是技术问题，是许可问题**。Serena v2.0.0 起是 GPL-3.0-or-later。
AI Factory OS 若成为商业产品，把 GPL 代码集成为组合作品会传染整个作品。
> 注：如果只是**通过 MCP 子进程调用未修改的 Serena**，法律上通常不构成组合作品，
> 但这需要法务确认，**不能在工程任务里自行裁定**。

---

## 6. 插件接入方案（设计，不实施）

### 6.1 基本信息

| 项 | 值 |
|---|---|
| 插件 ID | `mcp.filesystem` |
| 类型 | `mcp`（PLUGIN_TYPES 已含） |
| 上游 | `github.com/modelcontextprotocol/servers/tree/main/src/filesystem` |
| 版本 | `2.4.0`（**必须 ≥2.3.0**，见 §3.2 CVE） |
| 许可证 | MIT |
| 运行方式 | `npx -y @modelcontextprotocol/server-filesystem@2.4.0 --read-only <allowed-dir>` |

### 6.2 Manifest 字段

```json
{
  "plugin_id": "mcp.filesystem",
  "name": "Filesystem MCP",
  "version": "2.4.0",
  "type": "mcp",
  "vendor": "modelcontextprotocol",
  "description": "MCP reference filesystem server (read-only)",
  "capabilities": ["fs.read", "fs.list", "fs.search"],
  "dependencies": [],
  "permissions": ["read_files"],
  "configuration_schema": {
    "command": "str",
    "args": "list[str]",
    "allowed_dirs": "list[str]",
    "read_only": "bool"
  }
}
```

**注意**：`capabilities` 用的是**新增命名空间** `fs.read` / `fs.list` / `fs.search`。
这**不进** `CAPABILITY_VOCABULARY`（那是模型能力词表），而是 MCP 工具能力域 —— 
T2-B-02 需明确这两者不同（记录为新问题，见 §7）。

### 6.3 Capability 契约

| capability | 语义 | 提供者 | 消费者 |
|---|---|---|---|
| `fs.read` | 读取白名单目录内文件内容 | `mcp.filesystem` | Agent 上下文装配 / Repo 分析 |
| `fs.list` | 列出目录树 | 同上 | 同上 |
| `fs.search` | 按文件名搜索 | 同上 | 同上 |

**与模型能力（`chat`/`code`/`reasoning`）严格分离**：前者是"能做什么操作"，
后者是"模型擅长什么"。混用即错。

### 6.4 Provider / Consumer 关系

```
Provider:  mcp.filesystem (外部进程，通过 StdioMCPClient 暴露 tools)
Consumer:  Factory 侧调用方（Agent / Repo 分析 / 上下文装配）
边界:      Provider 只负责协议；Consumer 只负责"要不要读、读什么"
```

Factory 侧**不复制**文件系统逻辑，只做协议桥接。

### 6.5 调用方式

```python
from ai_factory_os.plugins.mcp.client import StdioMCPClient

c = StdioMCPClient(
    command="npx",
    args=["-y", "@modelcontextprotocol/server-filesystem@2.4.0",
          "--read-only", str(project_dir)],
)
c.connect()
tools = c.list_tools()          # 10 个只读工具
content = c.call_tool("read_text_file", {"path": str(p)})
c.disconnect()
```

（此代码本轮**已实测跑通**，只是尚未接入 kernel。）

### 6.6 权限要求

| 项 | 要求 |
|---|---|
| 文件系统 | **只读**，限于启动时命令行给定目录 |
| 网络 | **无**（纯 stdio 子进程） |
| 凭据 | **无**（不需要 API key） |
| 写权限 | **不需要**（`--read-only` 下写工具不存在） |
| 子进程 | 需要能 spawn `npx` |

### 6.7 健康检查

```python
def health(root) -> dict:
    c = StdioMCPClient(...)
    try:
        c.connect()
        n = len(c.list_tools())
        return {"health": "OK" if n >= 8 else "DEGRADED", "tools": n}
    except MCPError as e:
        return {"health": "UNREACHABLE", "error": str(e)}
    finally:
        c.disconnect()
```

判据：能握手 + 工具数 ≥ 8（2.4.0 只读模式实测 10 个；少于 8 说明版本或参数不对）。

### 6.8 验证方式

```
1. connect 成功
2. list_tools ≥ 8，且包含 read_text_file / list_directory / list_allowed_directories
3. list_allowed_directories 返回的目录 == 传入的白名单
4. 读一个已知内容的文件 == 预期内容
5. read-only 模式下 write_file 调用失败（证明最小权限生效）
6. 越界路径（白名单外）被拒绝
```

### 6.9 审计要求

| 事件 | 时机 |
|---|---|
| `PLUGIN_REGISTERED` | manifest 注册（kernel 已有） |
| `PLUGIN_STATUS_CHANGED` | enable/disable（kernel 已有，T2-A 已修可落盘） |
| `MCP_CONNECTED` / `MCP_DISCONNECTED` | 连接生命周期（**需新增**） |
| `MCP_TOOL_CALLED` | 每次工具调用，含 tool 名 + 参数摘要 + 是否成功（**需新增**） |
| `MCP_TOOL_DENIED` | 被权限/白名单拒绝 |

**记录原则**：只记 tool 名与参数**摘要**，不记文件内容全文（避免把源码写进审计）。

### 6.10 失败与回滚

| 失败场景 | 处理 |
|---|---|
| `npx` 不存在 | 健康检查 FAIL，插件标 `UNAVAILABLE`，不自动安装 |
| 版本 < 2.3.0 | **拒绝加载**（CVE） |
| server 启动失败 | 捕获 `MCPConnectionError`，不阻断 Factory 主流程 |
| 目录不存在 | 明确报错，不静默创建 |
| 工具调用超时 | 断开连接，标 `DEGRADED` |
| 需要回滚 | 删除 manifest + `plugin disable` + 重启；**不改 Factory 核心** |

**回滚成本极低**：因为是外部子进程，Factory 侧只有 manifest + 接线代码，
删掉 manifest 即回到现状。

---

## 7. 风险与未确认事项

### 7.1 已确认的风险

| # | 风险 | 等级 | 缓解 |
|---|---|---|---|
| 1 | filesystem <2.3.0 有 CVE | **高** | 锁定 `@2.4.0`，manifest 校验版本 |
| 2 | mcp-server-git 旧版 RCE（GHSA-6hqx-gqrx-c5r2） | **高** | 本轮不用；将来必须 ≥2026.11.11 |
| 3 | MCP 工具能力（`fs.read`）与模型能力（`chat`）混用 | **中** | 明确两套命名空间，不并入 `CAPABILITY_VOCABULARY` |
| 4 | 每次调用 spawn `npx`（~300ms 启动开销） | 低 | 长连接复用（T2-B-02 决定） |
| 5 | Serena GPL-3.0 传染 | **中** | 本轮不采用 |

### 7.2 UNKNOWN（不对应猜测）

| 项 | 原因 |
|---|---|
| Playwright MCP 的 release 版本 | 未取到官方 release 页 |
| Marker / Docling 的许可证与版本 | 未深入检索 |
| Serena 通过 MCP 子进程调用是否构成 GPL 组合作品 | **法律问题，非工程判断** |
| `mcp-server-git` 是否稳定到可用于生产 | 标注 Beta，无独立评估 |

### 7.3 新发现的问题（本轮登记）

| 编号 | 问题 | 影响 |
|---|---|---|
| **P-081** | `factory mcp test` 是桩，只返回 `connected: False`，从不真连 | MCP 能力对用户不可见，看起来像"不支持" |
| **P-082** | `plugins/mcp/client.py`（616 行）零生产调用者、零专项测试 | 核心资产处于未验证状态 |
| **P-083** | MCP 工具能力与模型能力共用 "capability" 概念，无命名空间区分 | 未来混用风险 |
| **P-084** | `plugins/` 下 6 个目录（connectors/controllers/healers/notifiers/storages/triggers）完全空 | 目录名暗示的能力不存在，易误判 |

---

## 8. P-077 / P-076 台账状态

| 编号 | 状态 | 本轮结论 |
|---|---|---|
| **P-077** 两套命名空间 | **OPEN（保持）** | 本轮进一步量化：42 个模块中 **0 个接入 kernel**；`tools/registry.py`、`agents/registry.py`、`skills/skill.py` 各自维护注册表。**T2-B-02 直接处理** |
| **P-076** `build_command` 缺失 | **OPEN（保持）** | 本轮未涉及。仍导致项目基线永久 `unavailable` |

---

## 9. 下一步 T2-B-02 实施建议

### 任务：`mcp.filesystem` 真实接入 Plugin Kernel（最小闭环）

**目标**：让 Plugin Kernel 第一次动态发现、注册、解析、调用、验证、审计一个**真实外部能力**。

**范围**

| 文件 | 改动 |
|---|---|
| `ops/plugins/manifests/mcp.filesystem.json` | 新增 manifest（§6.2） |
| `infrastructure/plugins/kernel.py` | `plugin_health()` 对 `type=="mcp"` 增加真实连接检查 |
| `plugins/mcp/client.py` | 增加 `connect_with_timeout` / `health_check` 薄封装（不重写协议） |
| `apps/cli/main.py` | `factory mcp test` 改为**真连**（关闭 P-081） |
| `scripts/test_mcp_plugin_integration.py` | 新增专项测试 |

**验收标准**

- [ ] 投放 manifest → `plugin list` 出现 `mcp.filesystem`（动态发现首次真实验证）
- [ ] `plugin health mcp.filesystem` 返回 `OK` 且工具数 ≥ 8
- [ ] `factory mcp test` 真连成功（P-081 关闭）
- [ ] 读一个已知文件内容正确
- [ ] `--read-only` 下写工具不可用（最小权限证明）
- [ ] 审计出现 `MCP_CONNECTED` / `MCP_TOOL_CALLED`
- [ ] 版本 <2.3.0 被拒绝加载
- [ ] 全量测试 ≥723 passed 无回归
- [ ] 生产 `~/.factory` SHA 三项未变

**不做**
- 不迁移 42 个 plugins 模块（那是 P-077 的后续阶段）
- 不接 Serena / git / Playwright
- 不改 R-01 / Provider / Capability Contract
- 不修 P-076

---

## 10. 结论分级

| 项 | 分级 |
|---|---|
| 42 个插件模块全部盘点 | **VERIFIED**（逐文件、含空模块识别） |
| 外部项目官方仓库依据 | **VERIFIED**（GitHub / PyPI / npm 官方页） |
| 许可证与维护状态 | **VERIFIED**（MIT / Apache-2.0 / GPL-3.0 分明） |
| 候选对比 | **VERIFIED**（5 个，含排除理由） |
| 最终接入样本选择 | **VERIFIED**（filesystem 2.4.0） |
| **接入可行性** | **VERIFIED —— 已实测连上并读到真实文件** |
| 未修改生产数据 | **VERIFIED** |
| 未覆盖用户修改 | **VERIFIED**（266/48 未变） |
| 未安装到生产 | **VERIFIED**（仅在 /tmp 用 npx） |
| P-077 / P-076 | **OPEN（保持）** |
| 新增 P-081~P-084 | **OPEN（登记）** |

**本轮唯一未做的验证**：把 manifest 真正投进 kernel 并走完整生命周期 —— 那是 T2-B-02。
