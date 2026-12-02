# AI Factory OS — T2-B-03 MCP Filesystem 真实接入与 Plugin Kernel 运行闭环

> 日期：2026-11-22 · 版本 v1.4.0
> 外部实现：`@modelcontextprotocol/server-filesystem@2.4.0`（官方，MIT）

---

## 1. 任务范围

把官方 MCP Filesystem Server 接入 Plugin Kernel，完成**注册 → 启动 → 健康 → 工具发现
→ 工具调用 → 验证 → 审计 → 停止**闭环。

**核心验证目标**：Plugin Kernel 能否真正统一管理外部 MCP Server，
而不是 CLI 显示 "connected"。

**不做**：SkillHub/ClawHub 接入、Marketplace 抽象、Skill 下载安装、P-085 修复、
大规模 Registry 迁移、Kernel 重构。

---

## 2. 修改前保护状态

| 项 | 值 |
|---|---|
| 仓库 | `/home/shenl/projects/AI_factory_OS/ai-software-factory` |
| HEAD | `1b436056e66709e79b815dfd77812e418f4674f8` |
| 分支 | `main` |
| modified / untracked | 266 / 50 |
| stash | 0 |
| `models.json` SHA | `bb99897d…` |
| `providers.json` SHA | `0208c5fe…` |
| `.env` SHA | `122e1bb6…` |
| 生产 `ops/` | 不存在 |

---

## 3. 现有代码与调用链证据（修改前）

### 3.1 Kernel 真实能力

| 函数 | 真实行为 | 证据 |
|---|---|---|
| `register_plugin()` | 写 `ops/plugins/plugins.json` + `_audit` | `kernel.py:293` |
| `list_plugins()` / `get_plugin()` | **只读**合并视图（T2-A 修复） | `kernel.py:373/358` |
| `plugin_status()` | 状态机 + history + audit | `kernel.py:381` |
| `plugin_health()` | `executor_ok = plugin_id in PROVIDER_EXECUTORS or type in (agent/skill/tool/model)` | `kernel.py:392` |
| `execute_plugin()` | 状态检查 → self_elevate 检查 → 查执行器 → 调用 → audit | `kernel.py:407` |
| `register_executor()` | 写全局 `PROVIDER_EXECUTORS` | `kernel.py:402` |

### 3.2 MCP Client 修改前缺陷（实测确认）

| # | 缺陷 | 证据 |
|---|---|---|
| 1 | **无读超时**：`readline()` 无限阻塞 | `client.py:236` 原 `while True: line = readline()` |
| 2 | **disconnect 不回收**：只 `terminate()` 不 `wait()` ⇒ 僵尸进程 | `client.py:210-217` |
| 3 | **无存活检测**：进程死了仍 `connected=True` | 无 `is_alive` |
| 4 | **stderr 丢弃**：`stderr=DEVNULL`，失败原因不可见 | `client.py:194` |

### 3.3 结论

- **Kernel 无法表达外部进程生命周期** —— 只认"执行器函数"，不知道"进程还在不在"。
- **`plugin_health` 对 `mcp` 类型返回 `NO_EXECUTOR`** —— 不管进程是否活着。
- **`factory mcp test` 是桩**（P-081）：返回 `{"connected": False, "note": "..."}`。

---

## 4. Kernel 缺口与裁决

| 缺口 | 裁决 |
|---|---|
| 无 `configuration` 字段（实值配置） | **本轮修复**（最小必要）：新增可选参数，向后兼容 |
| `plugin_health` 不认 mcp 进程 | **不改进 Kernel 通用逻辑**，改为在 Adapter 内提供真实健康；Kernel 侧通过 `register_executor` 让 `executor_ok` 为真 |
| 无 `MCP_*` 审计事件类型 | **本轮新增 6 个**（`EVENT_TYPES` 是白名单，必须登记） |
| 会话是进程内状态 | **接受**，并让 `call_tool` 自动拉起；同进程内仍能观察"进程死亡不伪装健康" |

**明确不属于本轮**：Kernel 状态机重构、插件依赖解析、多版本共存、Registry 合并（P-086 剩余部分）。

---

## 5. 实际修改文件

| 文件 | 改动 |
|---|---|
| `src/ai_factory_os/infrastructure/plugins/mcp_runtime.py` | **新增**（MCP Runtime Adapter，唯一新模块） |
| `src/ai_factory_os/plugins/mcp/client.py` | 加 `timeout` / `is_alive()` / `disconnect` 回收 / `_request` 读超时 |
| `src/ai_factory_os/infrastructure/plugins/kernel.py` | `register_plugin` + `configuration`；`scan_manifests` 透传 |
| `src/ai_factory_os/services/governance/audit/audit_event.py` | 新增 6 个 `MCP_*` 事件类型 |
| `apps/cli/main.py` | `factory mcp test` 真实连接（P-081）；参数用 `SUPPRESS` 避免覆盖 |
| `scripts/test_mcp_plugin_integration.py` | **新增** 32 项专项测试 |

**未改**：MCP 协议实现、Kernel 状态机、R-01 路由、Provider/Model、Capability Contract。

---

## 6. MCP Adapter 架构

```
CLI / API
   ↓  kernel.execute_plugin(plugin_id, input={"action": ...})
Plugin Kernel（唯一注册 / 权限 / 审计入口）
   ↓  PROVIDER_EXECUTORS[plugin_id] = MCPAdapter
MCPAdapter（进程生命周期 + 权限门禁 + 事件）
   ↓
StdioMCPClient（既有 616 行，协议实现未重写）
   ↓
npx -y @modelcontextprotocol/server-filesystem@2.4.0 --read-only <dir>
```

**三条硬边界**
1. 不建 Registry —— 元数据一律走 `kernel.register_plugin()`
2. 不重写协议 —— JSON-RPC 全部委托 `StdioMCPClient`
3. 不绕过 Kernel —— 只通过 `register_executor` 挂载

**能力命名空间（应对 P-083）**
manifest 用 `mcp.tool.<tool_name>` 声明，**不进** `CAPABILITY_VOCABULARY`
（那是模型能力：chat/code/reasoning）。两套命名空间互不干扰。

---

## 7. Manifest 实际内容（隔离 root）

```json
{
  "plugin_id": "mcp.filesystem",
  "name": "Filesystem MCP",
  "version": "2.4.0",
  "type": "mcp",
  "vendor": "modelcontextprotocol",
  "description": "官方 MCP filesystem server（只读）",
  "capabilities": ["mcp.tool.read_text_file", "mcp.tool.list_directory"],
  "dependencies": [],
  "permissions": ["read_files"],
  "configuration_schema": {"command": "str", "args": "list[str]", "timeout": "number"},
  "configuration": {
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-filesystem@2.4.0",
             "--read-only", "<tmp>/ws"],
    "timeout": 90
  }
}
```

**版本锁定**：`@2.4.0` 显式钉住，不用浮动 `@latest`。

---

## 8. 真实 Server 启动证据（A + B）

```
=== A. 注册（scan_manifests → kernel.register_plugin）===
  scan: {'registered': ['mcp.filesystem'], 'skipped': [], 'errors': []}
  注册记录存在: True
  type: mcp | version: 2.4.0 | perms: ['read_files']
  configuration.command: npx
  configuration.args[1]: @modelcontextprotocol/server-filesystem@2.4.0

=== 重复注册（幂等）===
  second scan: {'registered': [], 'skipped': ['mcp.filesystem'], 'errors': []}

=== B. 启动（经 Kernel execute_plugin）===
  status: ENABLED
  execute(start) ok: True
  pid: 380190        ← 真实子进程 PID
```

---

## 9. 工具发现证据（C）

```
★ 真实发现工具 10 个:
   read_file / read_text_file / read_media_file / read_multiple_files
   list_directory / list_directory_with_sizes / directory_tree
   search_files / get_file_info / list_allowed_directories
```

来源是 `tools/list` 真实响应，**不是硬编码列表**。
只读模式下列表里**没有** `write_file`/`edit_file`（server 侧就不暴露）。

---

## 10. 文件读取结果（D）

```
=== D1 read_text_file ===
{"plugin_id": "mcp.filesystem", "ok": true,
 "result": {"content": ["T2B03-MARKER-8f3a1c\nline2\n"], "isError": false}}

=== D2 read_file（另一工具，同样正确）===
{"ok": true, "result": {"content": ["T2B03-MARKER-8f3a1c\nline2\n"], "isError": false}}
```

**逐字节比对**：
```
返回内容: 'T2B03-MARKER-8f3a1c\nline2\n'
文件实际: 'T2B03-MARKER-8f3a1c\nline2\n'
★ 完全一致: True
★ 含唯一标记 T2B03-MARKER-8f3a1c: True
```

---

## 11. 路径隔离结果（E）

读取白名单外 `/tmp/.../outside/secret.txt`：

```
{"ok": false,
 "result": {"content": ["Access denied - path outside allowed directories:
              /tmp/t2b03-.../outside/secret.txt not in /tmp/t2b03-.../ws"],
            "isError": true}}
```

**由 server 运行时强制**（`--read-only <dir>` 的路径解析），
不是 UI 隐藏、不是提示词约束。
**未泄露内容**：返回值里不含 `SECRET-OUTSIDE`。

---

## 12. 只读权限结果（F）

**双重保护**：

1. **Server 侧**：`--read-only` ⇒ `write_file` 根本不在工具列表里
2. **Kernel/Adapter 侧**：manifest `permissions: ["read_files"]` 不含 `write_files`

调用 `write_file` 的结果：
```
ok: False
error: plugin mcp.filesystem 无权调用写类工具 'write_file'（manifest permissions 缺 write_files）
denied 标记: True
新文件未创建: True
★ 原文件 SHA 不变: True | 25244d8bbbcf15fb
```

---

## 13. Audit 记录证据（G）

```
=== 审计（共 29 条）===
  ★ MCP_SERVER_STARTED: 3
  ★ MCP_SERVER_STOPPED: 2
  ★ MCP_TOOL_CALLED: 7
  ★ MCP_TOOL_DENIED: 2
  ★ MCP_TOOL_DISCOVERED: 3
  ★ PLUGIN_EXECUTED: 10
  ★ PLUGIN_REGISTERED: 1
  ★ PLUGIN_STATUS_CHANGED: 1

  PLUGIN_REGISTERED        ✓
  MCP_SERVER_STARTED       ✓
  MCP_TOOL_DISCOVERED      ✓
  MCP_TOOL_CALLED          ✓
  MCP_TOOL_DENIED          ✓
  MCP_SERVER_STOPPED       ✓
```

**字段可追溯性**（一条 `MCP_TOOL_CALLED`）：
```
trace_id:   mcp.filesystem
actor_id:   plugin_kernel
action:     plugin.mcp_tool_called
timestamp:  2026-11-22T08:01:57.891624+00:00
metadata:   {"plugin_id": "mcp.filesystem", "tool": "read_text_file", "ok": false, ...}
```

能追溯 **Plugin / Tool / 操作 / 结果 / 时间**。

---

## 14. 停止与异常测试（H）

| 场景 | 结果 |
|---|---|
| **H1 正常停止** | `stop → True`，stop 后 `session = None` |
| **H2 重复停止** | `False`（幂等，不抛异常） |
| **H3 进程被 SIGKILL** | `health = PROCESS_EXITED`，`alive = False` —— **不伪装 OK ✓** |
| **H4 再次启动** | `alive: True`，`tools: 10`（幂等恢复） |
| **H5 资源释放** | `stop_all → 1`，`ps` 全量扫描**无残留 server 进程** |
| **超时** | 假 server `hang` 模式：`MCPConnectionError: mcp initialize timed out after 2s`，耗时 < 15s |
| **中途退出** | 假 server `die` 模式：明确 `MCPConnectionError`，不等满超时 |
| **启动失败** | `MCPAdapterError: MCP server 启动失败` + 审计 `MCP_SERVER_START_FAILED` |

> 注：`pgrep -f "server-filesystem"` 会匹配到自己这条 shell 命令行，
> 因此用 `ps -eo cmd` 全量扫描确认——**无真 server 进程残留**。

---

## 15. CLI 真实连接结果（P-081）

```
$ factory --root <iso> mcp test mcp.filesystem
  mcp.filesystem: 已连接
    argv:  npx -y @modelcontextprotocol/server-filesystem@2.4.0 --read-only /tmp/.../ws
    pid:   381124
    工具:  10 个
      - read_file
      - read_text_file
      ...
      - list_allowed_directories
```

**修复前后对比**

| | 修复前 | 修复后 |
|---|---|---|
| 返回 | `{"connected": False, "note": "MCPClient 可用（真连接需...）"}` | 真实握手 + 真实工具列表 + 真实 PID |
| 退出码 | 恒定 0 | 连接成功 0 / 失败 1 |
| 进程 | 不启动 | 启动后**立即释放** |

**设计边界**：CLI `mcp test` 是**诊断**，共用 `StdioMCPClient`（同一套协议实现），
但**不注册、不写审计、不碰 Kernel 托管状态** —— 装插件必须走 Kernel。

**同时修复的既有 CLI bug**：`mcp test` 的新增参数默认值从 `""`/`[]`/`60.0`
改为 `argparse.SUPPRESS`。原写法会让子解析器默认值**覆盖父级 `args.command`**
（`mcp` → `''`），导致 `factory mcp ...` 报 `unknown command:`。这也是
`build_parser()` 里 `json_opt` 注释早已警告过的坑。

---

## 16. 问题台账更新

| 编号 | 结论 | 证据 |
|---|---|---|
| **P-081** CLI 桩 | **CLOSED** | `mcp test` 真连成功，10 工具，退出码正确 |
| **P-082** MCP Client 无业务调用 | **CLOSED** | Kernel → Adapter → Client 真实调用链已建立，32 项测试 |
| **P-083** 能力命名空间混用 | **PARTIALLY ADDRESSED** | 新增 `mcp.tool.*` 前缀约定，未并入 `CAPABILITY_VOCABULARY`；**未做全局校验**，保持 OPEN |
| **P-084** 空模块/虚假能力 | **OPEN** | 本轮未触碰（不在范围） |
| **P-086** 并行注册表 | **OPEN（范围缩小）** | MCP **未新增** Registry ✓；剩余：tools/agents/skills 三套仍与 Kernel 并行 |
| **P-077** 插件命名空间 | **OPEN** | 本轮未迁移 42 个模块；MCP 走 Kernel，但 `plugins/*` 仍平行 |
| **P-085** SKILL.md 嵌套解析 | **OPEN** | 按要求本轮不处理 |

---

## 17. 测试结果与失败分析

```
修改前基线（T2-A 记录）：723 passed
本轮实测全量：            755 passed / 0 failed
新增专项：                32 passed（test_mcp_plugin_integration.py）
原有 Plugin Kernel 专项： 52 passed（test_plugin_kernel.py，未受影响）
执行命令：.venv/bin/python -m pytest scripts/ -q
耗时：115.40s
```

**无跳过、无隐藏失败。** 测试用**本地假 MCP server**（Python 脚本，最小 MCP stdio 协议），
不依赖 npx/网络/包下载 ⇒ CI 可重复、可离线。
真实官方 filesystem server 的端到端证据在本文 §8–§14。

**Ruff**：本轮新增/修改文件 `mcp_runtime.py`、`test_mcp_plugin_integration.py`
`All checks passed`；`mcp/client.py` 剩余 2 项 `S110` 属**既有代码**（454/623 行），非本轮引入。

---

## 18. 生产环境保护结果

| 项 | 执行前 | 执行后 | 状态 |
|---|---|---|---|
| `models.json` SHA | `bb99897d…` | `bb99897d…` | **未变** |
| `providers.json` SHA | `0208c5fe…` | `0208c5fe…` | **未变** |
| `.env` SHA | `122e1bb6…` | `122e1bb6…` | **未变** |
| 生产 `ops/` | 不存在 | **不存在** | **未变** |

**本轮未对 `~/.factory` 执行任何写操作。** 全部在 `/tmp/t2b03-*` 隔离 root，
已确证写入落在临时目录（注册记录、审计、manifest 均在 `<tmp>/root/` 下）。

---

## 19. Git HEAD 与工作区变化

```
HEAD     1b436056e66709e79b815dfd77812e418f4674f8   未变
branch   main
stash    0
modified 266            （未变，含历史 lint 重构）
untracked 52            （+2：mcp_runtime.py, test_mcp_plugin_integration.py）

本轮改动文件：
  M apps/cli/main.py
  M src/ai_factory_os/infrastructure/plugins/kernel.py
  M src/ai_factory_os/plugins/mcp/client.py
  M src/ai_factory_os/services/governance/audit/audit_event.py
  ?? src/ai_factory_os/infrastructure/plugins/mcp_runtime.py
  ?? scripts/test_mcp_plugin_integration.py
  ?? docs/audit/AI_FACTORY_OS_T2B_MCP_FILESYSTEM_INTEGRATION.md
```

**未 commit、未 push、未 reset/clean/stash/checkout。**

---

## 20. 尚未解决的问题

| # | 问题 | 说明 |
|---|---|---|
| 1 | **会话是进程内状态** | 每个新进程首次调用会重新拉起 server。多进程并发会产生多个 server 实例。**没有守护进程/单例管理**。 |
| 2 | **P-086 未整体关闭** | tools/agents/skills 三套 Registry 仍与 Kernel 并行；本轮只保证 MCP 不加第 5 套 |
| 3 | **P-085 未修** | SKILL.md 嵌套 `metadata.openclaw.requires.*` 仍被丢弃 |
| 4 | **无版本冲突检测** | 同一 plugin_id 不同 version 并存未支持（`register_plugin` 遇重复直接报错） |
| 5 | **npx 首次启动慢** | 冷启动需下载包（~300ms–数秒），无缓存策略 |
| 6 | **`plugin_health` 通用逻辑仍不认 mcp** | 靠 `register_executor` 让 `executor_ok` 为真；Kernel 本身不知道"进程"概念 |
| 7 | **审计记录不含决策链** | 只记 plugin/tool/ok，没有 correlation 到具体 Execution |

---

## 21. 下一步任务建议

**T2-B-04：MCP Server 会话守护与多进程一致性**

理由：本轮已证明单进程内闭环正确，但**会话是进程内状态**是最实际的短板——
CLI 每次调用都会重新拉一个 server 进程。这直接影响生产可用性，且是 Kernel
"外部进程插件" 治理模型的核心缺口。

范围建议：单例会话（按 `root + plugin_id` 加锁）、存活巡检、
跨进程复用（socket/pidfile），**不改 Kernel 状态机**。

---

## 22. 结论分级

| 项 | 分级 |
|---|---|
| Kernel 调用链查明 | **VERIFIED** |
| 官方 Server 注册 | **VERIFIED**（真实 scan → register，幂等） |
| 真实启动 + 握手 | **VERIFIED**（真实 PID） |
| 工具发现 | **VERIFIED**（10 个，来自 tools/list） |
| 文件读取精确断言 | **VERIFIED**（逐字节一致） |
| 路径隔离 | **VERIFIED**（server 运行时强制） |
| 只读权限 | **VERIFIED**（双重保护，SHA 不变） |
| 审计 6 类事件 | **VERIFIED**（真实落盘，字段可追溯） |
| 停止 / 异常 / 无孤儿 | **VERIFIED** |
| CLI 真实连接 | **VERIFIED**（P-081 关闭） |
| 全量测试 | **VERIFIED**（755 passed / 0 failed） |
| 生产无变化 | **VERIFIED** |
| P-081 / P-082 | **ACCEPTED（可关闭）** |
| P-083 | **PARTIALLY ADDRESSED（保持 OPEN）** |
| P-077 / P-084 / P-085 / P-086 | **OPEN（未在本轮关闭）** |
