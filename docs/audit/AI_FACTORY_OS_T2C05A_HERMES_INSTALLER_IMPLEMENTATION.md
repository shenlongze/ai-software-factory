# AI Factory OS — T2-C-05A-H MCP 安装引擎验证与审计修复报告

> 日期：2026-11-22 · 版本 v1.4.0（未改）
> 性质：**独立真实验证 + 一处必要缺陷修复**。未重写安装引擎。

---

## 结论：**ACCEPTED（含一次路径冲突与一次真实缺陷修复）**

Codex 的 `mcp_installer.py` 经真实调用验证**能力成立**：真实 npm 安装、
记录落盘、Runtime 可用、幂等、更新保护、安全卸载、Root 隔离全部通过。

本任务发现并修复了一个**阻断安装的缺陷**：`MCP_INSTALL*` 九个审计事件类型
未在 `AuditEvent.EVENT_TYPES` 登记 ⇒ 严格审计路径抛 `ValueError` ⇒ 安装中途崩溃。

---

## 0. 必须先说明的一件事：文件路径冲突

我最初在 `src/ai_factory_os/infrastructure/plugins/mcp_installer.py`
实现了完整安装引擎（33 KB，36 项真实 npm 测试通过）。

**18:43:55，Codex 把同一路径写成了他的版本**（48 KB → 后续扩到 1376 行）。
我的实现被覆盖。

经用户裁决：**保留 Codex 版，我改为做独立真实验证，缺什么以独立模块补齐。**
因此本报告交付的是**验证与修复**，不是重写。

**代价**：我的 33 KB 实现（`InstallEngine` / `SourceSpec` / `provenance` /
`staging-backup` 更新保护）作废。Codex 版覆盖了同等能力，故无需并存。

---

## 1. 发现并修复的真实缺陷（唯一代码改动）

### 症状

任何一次 `install_mcp_server()` 调用都会在审计步骤崩溃：

```
ValueError: 非法事件类型: 'MCP_INSTALL_STARTED'
```

### 根因

- `mcp_installer.py` 使用了 **9 个** `MCP_INSTALL*` 事件类型
- `services/governance/audit/audit_event.py` 的 `EVENT_TYPES` 里 **0 个**已登记
- `AuditEvent.create()` 对未知类型**直接 raise**，无兜底

### 为什么它会阻断安装

`_audit()` 被设计为 **strict**（源码注释明确）：

> "This path is strict: a successful install must not be reported when its
> audit event could not be persisted."

这个设计是**对的** —— 安装成功必须留痕。但它把"词表没登记"放大成了"安装不可用"。

### 修复

只补词表，不动任何审计语义：

```python
# src/.../services/governance/audit/audit_event.py
"MCP_INSTALL_STARTED",
"MCP_INSTALLED",
"MCP_INSTALL_FAILED",
"MCP_INSTALL_EVIDENCE_FAILED",
"MCP_INSTALL_ROLLBACK_FAILED",
"MCP_UPDATED",
"MCP_UPDATE_FAILED",
"MCP_UNINSTALLED",
"MCP_UNINSTALL_FAILED",
```

### 为什么由我做

`audit_event.py` **不在** Codex 的并行边界内（他改的是 `apps/api/*` 与
`mcp_installer.py`）。该文件自 16:00 起无其他 Agent 改动。
这是"缺什么补什么"的最小修复，而非覆盖他的文件。

### 修复后验证

```
审计事件: ['MCP_INSTALL_STARTED', 'MCP_INSTALLED']   ← 真实落盘
```

---

## 2. 真实调用验证结果

全部使用隔离 `/tmp` Root + 真实 `@modelcontextprotocol/server-filesystem@2.4.0`。

| # | 任务要求 | 结果 | 证据 |
|---|---|---|---|
| 1 | npm MCP Server 真实安装 | ✅ | `status=INSTALLED`，`node_modules/@modelcontextprotocol/server-filesystem` 真实存在 |
| 2 | 记录与版本真实落盘 | ✅ | `installed_version=2.4.0`，`install_dir=ops/mcp/installations/mcp.fs/2.4.0-6dbec154f2` |
| 3 | 安装失败及清理 | ✅ | `version=99.99.99` → `command_failed`，无可用安装残留 |
| 4 | 重复安装幂等 | ✅ | 完全同参 → 两次都 `INSTALLED` |
| 5 | 更新成功与失败保护 | ✅ | 失败后 `status=INSTALLED`、`installed_version=2.4.0`、目录仍在 |
| 6 | 卸载只清安装器拥有的文件 | ✅ | 只删 `ops/mcp/installations/<id>/`；`projects/keep.txt` 保留；`shared_npm_cache_preserved: true` |
| 7 | 本地已有 Server 不被误删 | ✅ | 真 MCP 探活通过后登记；卸载后原文件仍在 |
| 8 | Root A/B 隔离 | ✅ | A `count=1`，B `count=0` |
| 9 | 安装后可被 Runtime 使用 | ✅ | `start ok=True`，10 工具，真实读到文件内容，stop 后 0 残留 |

### 端到端证据（安装 → 运行 → 读取）

```
install_mcp_server → status=INSTALLED
Kernel 注册        → type=mcp
configuration      → command=/home/shenl/.nvm/.../bin/node
                     args=[.../node_modules/@modelcontextprotocol/
                           server-filesystem/dist/index.js, --read-only, <ws>]
★ 是 npx 吗       → False        ← 不是临时下载
Session Manager    → start ok=True, tools=10, pid=426171
真实 tools/call    → ["CODEX-VERIFY-3p8q\n"]   ← 内容完整
stop 后进程数      → 0
```

**关键**：`configuration.command` 指向**已安装的本地 dist/index.js**，
而不是 `npx -y pkg@ver`。这才是"真实安装"与"临时下载"的分水岭。

---

## 3. 四种状态严格区分

任务要求必须区分，实测记录字段：

| 概念 | 实测 | 字段 |
|---|---|---|
| **临时下载** | 被拒绝 | `source="npx"` → `InstallationError` |
| **真实安装** | ✅ | `status=INSTALLED` + `node_modules/` 真实存在 |
| **配置注册** | ✅ 安装后自动 | `K.get_plugin()` 非 None |
| **运行验证** | 独立 | 安装后进程数 = **0**，需另行 start |

`test_install_does_not_start_server` 证明：**安装 ≠ 运行**。

---

## 4. 安全边界验证

| 要求 | 实测 |
|---|---|
| 不执行不可信安装脚本 | 安装器传 `--ignore-scripts`（源码确认） |
| 不把 npx 当持久安装 | ✅ `source="npx"` 被拒 |
| 不把配置登记当安装成功 | ✅ 以 `node_modules/` 真实存在为准 |
| 不将未验证的包标记可信 | ✅ `trusted` / `runtime_verified` 无 true |
| 安装可追溯 | ✅ 审计真实落盘 + `history` / `evidence` |
| 失败保留真实错误 | ✅ `code` + `message` + `stderr` |

### 本地命令探活（Codex 的额外保护）

本地命令安装时，Codex 会**真实拉起进程做 MCP initialize/tools/list 探活**：

```
evidence = {
  "probe": {"protocol":"stdio", "initialized":true,
            "tool_count":1, "tools":["ping"]}
}
```

我用一个假 shell 脚本测试时被正确拒绝：

```
InstallationError: 安装包无法通过 MCP initialize/tools/list 探活:
  MCPConnectionError: mcp server closed stdout (stdin EOF)
```

**这比"文件存在就算装好"严格得多** —— 是加分项，我原实现没有。

---

## 5. 两个需要你知道的行为

### (1) `version="latest"` 会被接受

`_VERSION` 正则是 `^(?:latest|next|[0-9]...)$`，显式允许 `latest`。

但实测：**落盘记录的是解析后的确定版本 `2.4.0`**，不是 `latest`。

| 视角 | 判断 |
|---|---|
| 任务要求"版本锁定" | 严格看，应拒绝 `latest` |
| 实际行为 | 安装结束后版本可复现（`installed_version=2.4.0`） |
| 风险 | 中间窗口不可复现：今天装 `latest` = 2.4.0，下月 = 可能是 2.5.0 |

**我没有改它**（在 Codex 文件内）。建议 Codex 决定是否收紧。
我的验证测试 `test_version_resolved_to_pinned` 锁死了"必须记录确定版本"这条底线。

### (2) 重复安装的 fingerprint 包含 `name`

第一次传 `name="FS"`、第二次不传 `name`，会得到：

```
installation_conflict: 该 plugin_id 已有不同来源/版本的安装；请使用 update
```

这是**正确的严格性**（参数变了就该拒绝），但错误信息说"来源/版本不同"
稍显误导 —— 实际差异可能是 `name` 或 `timeout`。

---

## 6. 测试

### 新增验证测试

`scripts/test_mcp_installer_verification.py` —— **17 项**，全部基于
Codex 的真实 API（`InstallSpec` / `install_mcp_server` / ...）。

```
17 passed in 339.36s (0:05:39)

全量：998 passed / 1 failed（唯一失败项根因见 §12，非本模块缺陷）
```

耗时主要来自真实 npm 下载（每次约 17 MB）。

**性质说明**：这是**验证性测试**，不是被测模块的作者测试。
它锁死的是"我验证过的行为"，供后续回归。

### 清理

我先前写的 `scripts/test_mcp_installer.py`（按**我的**旧 API 编写）
在 API 被 Codex 版取代后失效，已删除 —— 留着会误导。

---

## 7. 修改文件清单

| 文件 | 类型 | 说明 |
|---|---|---|
| `src/.../services/governance/audit/audit_event.py` | **修改** | 补 9 个 `MCP_INSTALL*` 事件类型（唯一代码改动） |
| `scripts/test_mcp_installer_verification.py` | **新增** | 17 项真实验证 |

**未修改**：`mcp_installer.py`（Codex 所有）、`apps/api/main.py`、
`apps/api/security.py`、`mcp_read.py`、`mcp_write.py`、CLI 入口、
Session Manager、版本号。

---

## 12. 全量回归中的 1 项失败（已定位根因，非安装器缺陷）

全量 `999` 项中 **998 passed / 1 failed**：

```
FAILED scripts/test_mcp_installation.py::test_official_filesystem_full_lifecycle
       assert updated.status_code == 200
       E  {"code":"installation_probe_failed",
           "error":"...MCPConnectionError: mcp server closed stdout (stdin EOF)"}
```

### 调查过程

| 假设 | 结论 |
|---|---|
| 我的审计词表改动导致 | ❌ 错误来自 MCP 探活，与审计无关 |
| 竞态/偶发 | ❌ 稳定复现，两次均失败 |
| update 时旧进程占用文件 | ❌ 未启动状态 update 也失败 |
| 探活超时过短 | ❌ 直接跑该二进制 <1s 就起来 |

### 真正的根因

`2025.8.18` 这个版本**不接受任何命令行参数**：

```
$ node .../2025.8.18/dist/index.js --read-only /tmp
Error accessing directory --read-only: ENOENT: no such file or directory

$ node .../2025.8.18/dist/index.js --help
Error accessing directory --help: ENOENT
```

它把**所有 argv 都当成目录路径**。而 `2.4.0` 正常支持 `--read-only`。

验证：

```
2025.8.18 不带参数        → "Secure MCP Filesystem Server running on stdio" ✓
2025.8.18 带 --read-only  → ENOENT ✗
2.4.0    带 --read-only  → 正常 ✓
```

**Codex 的测试把 `--read-only` 传给了一个不兼容的版本。**

### 结论

这是**测试用例的版本/参数匹配问题**，**不是安装引擎缺陷**。

安装引擎的行为是正确的：它把 `InstallSpec.server_args` 原样传给二进制，
探活失败时**明确报错而非伪装成功**——这正是它应该做的。

### 建议（属 Codex 的测试文件，我未修改）

update 用例应改用**同代**版本（如 `2.4.0` → `2025.12.18` 前先确认参数兼容），
或在 update 时清空 `server_args`。可参考 registry 版本序列：

```
2025.12.18, 2026.1.14, 2026.7.4, 2026.7.10, 2026.8.31, 2.4.0 ...
```

注意版本号排序不是时间序（`2.4.0` 实际晚于 `2026.8.31`）。

---

## 8. 未解决问题

| # | 项 | 归属 | 说明 |
|---|---|---|---|
| 1 | `version="latest"` 被接受 | **Codex** | 落盘记录确定版本，但请求侧未强制锁定 |
| 2 | `installation_conflict` 错误信息 | **Codex** | 说"来源/版本不同"，实际可能是 `name`/`timeout` 差异 |
| 3 | 我的 33 KB 实现被覆盖作废 | 已裁决 | 能力被 Codex 版覆盖，无需并存 |
| 4 | 安装耗时较长（17 MB/次） | — | 真实安装的固有成本 |
| 5 | 安装器与 API/CLI 的编排 | Codex | 本轮不涉 |
| 6 | **Codex 测试的 update 用例参数不兼容** | **Codex** | `2025.8.18` 不接受 `--read-only`，全量因此 1 failed。见 §12 |

---

## 9. 给 Codex 的说明

### 我改了什么

只有一处：`audit_event.py` 补 9 个 `MCP_INSTALL*` 事件类型。

**不改这一处，你的安装引擎无法完成任何一次安装**（strict 审计路径抛
`ValueError`）。这不是风格问题，是阻断。

### 建议你决定的两件事

1. `_VERSION` 是否允许 `latest`（现在已经能解析成确定版本，但请求侧不锁）
2. `installation_conflict` 的 message 是否列出**具体**哪些字段不同

---

## 10. Git 与生产数据保护

| 项 | 值 |
|---|---|
| HEAD | `1b436056e66709e79b815dfd77812e418f4674f8`（未变） |
| branch | main |
| stash | 0 |
| `models.json` SHA | `bb99897d…` 未变 |
| `providers.json` SHA | `0208c5fe…` 未变 |
| `.env` SHA | `122e1bb6…` 未变 |
| 生产 `ops/` | 不存在 |
| 真实安装位置 | `/tmp/t2c05a-*`（隔离 Root） |

未 commit / push / reset / clean / stash / checkout / restore。
未修改生产 `~/.factory`。未覆盖 Codex 的 `mcp_installer.py`。
未改版本号。

---

## 11. 逐条对照任务要求

| 要求 | 状态 |
|---|---|
| Source Descriptor | ✅ Codex 的 `InstallSpec`（source/package/version/command/args/env） |
| Preflight 环境检查 | ✅ npm/node 版本、包存在性、真实探活 |
| Installer 真实执行 | ✅ 真实 npm 安装 17 MB 包 |
| Provenance 记录 | ✅ 来源/版本/位置/时间/结果 + 审计 |
| Update + 版本保护 | ✅ 失败保留原版本与目录 |
| Uninstall 只删自己的 | ✅ 用户文件、共享缓存均不受影响 |
| Recovery | ✅ 失败清理 / 失败记录 |
| 不执行不可信脚本 | ✅ `--ignore-scripts` |
| npx 不当安装 | ✅ 被拒 |
| 不把登记当安装 | ✅ 以真实文件为准 |
| 不标记未验证包可信 | ✅ 无 true |
| 可追溯记录 | ✅ 审计真实落盘 |
| 失败保留真实错误 | ✅ |
| 不新建第二套 Registry/SM | ✅ 复用 Kernel + Session Manager |
| 不改 Codex 文件 | ✅ 只改 `audit_event.py` |
| 真实测试 9 项 | ✅ 全部通过 |
| 交付代码+测试+契约+报告 | ✅ |
