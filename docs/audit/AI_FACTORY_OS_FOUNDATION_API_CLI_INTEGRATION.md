# AI Factory OS — Foundation API/CLI Integration

> 日期：2026-11-25
> 仓库：`/home/shenl/projects/AI_factory_OS/ai-software-factory`
> 分支：`main`
> HEAD：`47ab4ad9c9396cf73e8c8a97ac19f81fdb3490fc`
> 详细依赖与验收证据：`docs/audit/AI_FACTORY_OS_API_GATEWAY_MCP_PLUGIN_INTEGRATION.md`

## 结论

**ACCEPTED — 当前工作区已具备形成完整、可独立检出的 API Gateway / MCP / Plugin / Foundation 代码批次的条件；尚未 commit。**

本轮完成了此前阻断项的收口：

1. `apps/api/security.py` 确认为完整安全基线，不能拆分提交。
2. API/CLI 依赖闭包已通过 `git archive HEAD` + 候选文件 overlay 验证。
3. API 与 CLI 在隔离导出树中均可导入、启动和执行 Foundation 命令。
4. Lifecycle API 不再尝试停止或重启承载当前请求的进程：
   - `start` 返回幂等 `ALREADY_RUNNING`；
   - `stop` / `restart` 明确返回 `409 REFUSED`；
   - Service 层额外阻止任何“停止自身 PID”的调用。
5. 原有 CLI `start --daemon` / `stop` / `restart` 仍使用同一 `LifecycleService`，未被 API 安全边界削弱。

## 三个原混合文件

| 文件 | 状态 | 结论 |
|---|---|---|
| `apps/api/security.py` | Git 未跟踪 | 814 行完整安全模块；Bearer、Principal、deny-by-default、Plugin/MCP/Foundation scope、AuditStore 均真实使用 |
| `apps/api/main.py` | 已修改 | 统一 App、Root、认证、授权、审计及各 Router 装配；本次修正 Lifecycle API 自管理边界 |
| `apps/cli/main.py` | 已修改 | Doctor/Repair/Uninstall/Lifecycle 接线完整；只读命令不隐式创建业务目录 |

## 真实调用链

```text
HTTP Client
→ FastAPI create_app(root)
→ install_security(app, config)
→ Bearer authentication
→ Principal
→ authorization_rule / deny-by-default
→ request audit (Governance AuditStore)
→ Router
→ LifecycleService / Plugin Kernel / MCP Session Manager / Foundation Service
→ Root 下的真实文件、Registry、进程与审计
```

CLI：

```text
factory CLI
→ apps/cli/main.py dispatch
→ Foundation Service / LifecycleService / MCP Installer
→ 与 API 相同的业务实现
```

## Lifecycle API 修复

API 请求由目标 API 进程自身处理时，同步停止该进程会使响应和审计无法可靠落盘。因此采用明确的安全拒绝，而不是伪造成功或引入高风险 PID 操作：

- `start_from_running_api()`：当前 Root 已有 API 实例，返回 `ALREADY_RUNNING`，不创建第二实例。
- `stop_from_running_api()`：返回 `REFUSED`，不发送信号。
- `restart_from_running_api()`：返回 `REFUSED`，不停止当前实例，也不启动第二实例。
- `stop()`：增加自 PID 最后防线，任何情况下都不会 kill 当前管理进程。
- 外部 CLI/supervisor 仍通过 `start/stop/restart` 完成真实生命周期管理；保留 PID、starttime、cmdline、root 四元组校验。

## 验证结果

| 验证 | 结果 |
|---|---|
| Foundation 接线测试 | `9 passed` |
| F-4 Lifecycle 专项 | `20 passed` |
| API/Plugin/MCP/Foundation 联合回归 | `288 passed` |
| 全量测试 | `1366 passed, 1 skipped` |
| 唯一跳过 | 临时 HOME 下固定路径 `npx` 不可用，`test_mcp_response_limit.py` 官方 filesystem 慢测 |
| 干净导出 | API/CLI 导入、API 启动、认证访问、Lifecycle 自管理拒绝、CLI Foundation 命令全部通过 |
| Wheel | 隔离构建、内容核验、临时 venv 安装、安装后 API/CLI 验证通过 |
| 进程清理 | 验证后无 Factory API / MCP 残留进程 |

## Git 与生产保护

- 未执行 `git add`、commit、push、reset、clean、stash、checkout、restore。
- HEAD 仍为 `47ab4ad9c9396cf73e8c8a97ac19f81fdb3490fc`。
- stash 为 0，暂存区为空。
- 所有验证均使用 `/tmp` Root、临时 HOME/XDG。
- 未访问或修改生产 `~/.factory`。
- 未修改版本号。

## 提交建议

建议按两组顺序提交：

1. **运行时代码闭包**：API、Security、MCP/Plugin Router、Kernel/Runtime、CLI 接线与 Lifecycle 修复。该组包含 31 个精确文件，详见新报告第 8 节；可独立检出、导入和启动。
2. **验收测试与报告**：API/MCP/Plugin/Foundation 专项测试及本轮两份报告。该组依赖第 1 组，不建议单独检出。

本轮不执行提交，等待用户确认提交边界。
