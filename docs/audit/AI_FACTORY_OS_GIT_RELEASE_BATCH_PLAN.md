# AI Factory OS — 阶段性 Git 交付整理（只读盘点）

> 日期：2026-11-25 · **只读盘点，未执行任何 Git 写操作**
> 结论：**PARTIALLY_READY**

---

## 0. 结论摘要

| 批次 | 内容 | 文件数 | 状态 |
|---|---|---|---|
| **A** | Foundation P0（已完成提交） | 15 文件 / 3 commit | ✅ 已提交，无需再动 |
| **B** | API Gateway / Security / Plugin / MCP 运行时闭包 | **32** | ✅ 可提交 |
| **C** | 该批次的测试与文档 | **16** | ✅ 可提交 |
| **D** | F-3 进程误判 + 测试环境安全 + Wheel 并发 | **4** | ✅ 可提交 |
| **E** | 版本事实源（`pyproject.toml`） | **1** | ⚠️ **必须补入**（见 §7） |

**总计可提交 53 个文件，形成 5 个新 commit（在现有 3 个之上）。**

**唯一阻塞项**：`src/ai_factory_os/services/execution/runtime/adapters/hermes.py`
等 5 个文件有未验收改动，但**不影响**干净 checkout 启动（见 §8）。

---

## 1. 当前 Git 基线

| 项 | 值 |
|---|---|
| 分支 | `main` |
| HEAD | `47ab4ad9c9396cf73e8c8a97ac19f81fdb3490fc` |
| 上游 | `origin/main` |
| 本地领先 | **3 个 commit（未 push）** |
| 暂存区 | **空** |
| stash | **0** |
| 工作区 | **272 modified + 114 untracked** |

### 1.1 本地未推送的 3 个 commit

```
47ab4ad9  docs(foundation): F-1~F-5 验收报告
596f737b  test(foundation): F-1~F-5 专项测试（130 项）
b7039a26  feat(foundation): F-1~F-4 服务实现（Doctor/Repair/Uninstall/Lifecycle）
```

---

## 2. 批次 A 核实结果（已完成，不得重复提交）

| Commit | 文件数 | 内容 |
|---|---|---|
| `b7039a26` | 5 | `services/foundation/{__init__,diagnose,repair,uninstall,lifecycle}.py` |
| `596f737b` | 5 | `scripts/test_f{1,2,3,4,5}_*.py` |
| `47ab4ad9` | 5 | `docs/audit/AI_FACTORY_OS_FOUNDATION_F{1..5}_*.md` |

**核实**：

- ✅ 3 个 commit 均在 HEAD 历史中，连续无间隔
- ✅ 暂存区为空，无重复提交风险
- ✅ `uninstall.py` 已在 `b7039a26`（686 行），工作区有 **+116 行增量**（批次 D）
- ✅ `lifecycle.py` 已在 `b7039a26`（553 行），工作区有 **+90 行增量**（批次 B）

**⚠️ 重要**：批次 A 的 5 个测试文件已在 `596f737b` 中，
当前只有 `test_f3_factory_uninstall.py` 有增量（批次 D）。
`test_f1/f2/f4/f5` 均为 clean，**不得重复提交**。

---

## 3. 批次 B：API Gateway / Security / Plugin / MCP（32 文件）

来源：Codex 报告 §5.1 的 31 文件运行时闭包 **+ 1 个必需补充**。

### 3.1 API 层（8 文件）

| # | 文件 | Git 状态 | 行数 | 归属 |
|---|---|---|---|---|
| 1 | `apps/api/chat.html` | `??` | 219 | Codex |
| 2 | `apps/api/main.py` | ` M` | 1028 | Codex + Hermes（详见 §6） |
| 3 | `apps/api/mcp_install.py` | `??` | 235 | Codex |
| 4 | `apps/api/mcp_read.py` | `??` | 264 | Codex |
| 5 | `apps/api/mcp_write.py` | `??` | 491 | Codex |
| 6 | `apps/api/plugin_manifests.py` | `??` | 246 | Codex |
| 7 | `apps/api/plugins.py` | `??` | 638 | Codex |
| 8 | `apps/api/security.py` | `??` | **814** | Codex |

**`security.py` 特别说明**：Git 未跟踪的 814 行完整安全模块。
包含 Bearer / Principal / `authorization_rule` / deny-by-default /
Plugin-MCP-Foundation scope / AuditStore。**必须整文件提交**，
不能只截取 Foundation 增量（会失去可导入性）。

### 3.2 CLI 层（4 文件）

| # | 文件 | Git 状态 | 行数 |
|---|---|---|---|
| 9 | `apps/cli/__init__.py` | ` M` | 6 |
| 10 | `apps/cli/commands.py` | ` M` | 5605 |
| 11 | `apps/cli/context.py` | ` M` | 99 |
| 12 | `apps/cli/main.py` | ` M` | 8151 |

### 3.3 Plugin / MCP Runtime（7 文件）

| # | 文件 | Git 状态 | 行数 |
|---|---|---|---|
| 13 | `src/ai_factory_os/compat_aliases.py` | ` M` | 179 |
| 14 | `src/ai_factory_os/infrastructure/plugins/__init__.py` | ` M` | 15 |
| 15 | `src/ai_factory_os/infrastructure/plugins/kernel.py` | ` M` | 820 |
| 16 | `src/ai_factory_os/infrastructure/plugins/mcp_installer.py` | `??` | 1567 |
| 17 | `src/ai_factory_os/infrastructure/plugins/mcp_runtime.py` | `??` | 461 |
| 18 | `src/ai_factory_os/infrastructure/plugins/mcp_session_manager.py` | `??` | 549 |
| 19 | `src/ai_factory_os/plugins/mcp/client.py` | ` M` | 673 |

### 3.4 Foundation Lifecycle（1 文件）

| # | 文件 | Git 状态 | 行数 | 说明 |
|---|---|---|---|---|
| 20 | `src/ai_factory_os/services/foundation/lifecycle.py` | ` M` | 643 | **+90 行 = Lifecycle API 自管理** |

**⚠️ 必须归批次 B，不能归 D**：

```python
# apps/api/main.py:470 / 482 / 493
res = LifecycleService(_root()).start_from_running_api(...)
res = LifecycleService(_root()).stop_from_running_api(...)
res = LifecycleService(_root()).restart_from_running_api(...)
```

这 90 行增量新增了上述三个方法。若 `lifecycle.py` 不进批次 B，
`main.py` 启动后调用 `/api/foundation/service/*` 会 `AttributeError`。

### 3.5 Audit（9 文件）

| # | 文件 | Git 状态 | 改动性质 |
|---|---|---|---|
| 21 | `governance/audit/__init__.py` | ` M` | `__all__` 排序（lint） |
| 22 | `governance/audit/audit_chain.py` | ` M` | `Optional[X]`→`X \| None`（lint） |
| 23 | `governance/audit/audit_context.py` | ` M` | 同上（lint） |
| 24 | `governance/audit/audit_event.py` | ` M` | +31 行（**功能**：EVENT_TYPES 扩充） |
| 25 | `governance/audit/audit_explain.py` | ` M` | lint |
| 26 | `governance/audit/audit_integrity.py` | ` M` | lint |
| 27 | `governance/audit/audit_query.py` | ` M` | +41 行（功能） |
| 28 | `governance/audit/audit_store.py` | ` M` | +144 行（功能） |
| 29 | `governance/audit/trace_context.py` | ` M` | lint |

### 3.6 Validation（2 文件）

| # | 文件 | Git 状态 | 行数 |
|---|---|---|---|
| 30 | `src/ai_factory_os/services/validation/check_policy.py` | `??` | 314 |
| 31 | `src/ai_factory_os/services/validation/verification_service.py` | `??` | 674 |

### 3.7 ★ 补充文件（32 号）

| # | 文件 | Git 状态 | 说明 |
|---|---|---|---|
| 32 | `src/ai_factory_os/services/validation/verification_store.py` | ` M` | **4 行 lint**（`timezone.utc`→`UTC`） |

**为什么补入**：`apps/cli/main.py:2212` 延迟导入 `verification_store`。
虽然 HEAD 版本功能等价（纯 lint），但**不提交会导致该文件的 lint 修复丢失**，
且它是 CLI 真实依赖 —— 放在同一批次最自然。
（若判定为"无关改动"，可排除，不影响可运行性。**建议补入**。）

---

## 4. 批次 C：测试与文档（16 文件）

### 4.1 测试（11 文件，全部 `??`）

| # | 文件 | 对应功能 |
|---|---|---|
| 1 | `scripts/test_foundation_api_cli_integration.py` | Foundation API/CLI 接线 |
| 2 | `scripts/test_api_security.py` | Security 模块 |
| 3 | `scripts/test_api_integration_acceptance.py` | API 集成验收 |
| 4 | `scripts/test_plugin_kernel.py` | Plugin Kernel |
| 5 | `scripts/test_plugin_api.py` | Plugin API |
| 6 | `scripts/test_plugin_write_api.py` | Plugin 受控写 API |
| 7 | `scripts/test_mcp_read_api.py` | MCP 只读 API |
| 8 | `scripts/test_mcp_write_api.py` | MCP 受控写 API |
| 9 | `scripts/test_mcp_installation.py` | MCP 安装器 |
| 10 | `scripts/test_mcp_installer_verification.py` | MCP 安装验证 |
| 11 | `scripts/test_mcp_session_manager.py` | Session Manager |

### 4.2 RC 专项测试（4 文件，全部 `??`）

| # | 文件 | 对应修复 |
|---|---|---|
| 12 | `scripts/test_rc01_mcp_lifecycle_guard.py` | RC-01 执行前守卫 |
| 13 | `scripts/test_rc02_plugin_health_truthfulness.py` | RC-02 Health 真实性 |
| 14 | `scripts/test_rc02b_health_api_consistency.py` | RC-02b 投影一致性 |
| 15 | `scripts/test_rc03_plugin_audit_context.py` | RC-03 审计 actor/trace |
| 16 | `scripts/test_rc03b_audit_failure_and_trace.py` | RC-03b 审计失败处理 |

（编号 12-16 实际为 5 个 RC 文件，合计 **16 个测试**）

### 4.3 文档（2 文件，`??`）

| # | 文件 |
|---|---|
| 17 | `docs/audit/AI_FACTORY_OS_API_GATEWAY_MCP_PLUGIN_INTEGRATION.md` |
| 18 | `docs/audit/AI_FACTORY_OS_FOUNDATION_API_CLI_INTEGRATION.md` |

**批次 C 合计 18 个文件。**

---

## 5. 批次 D：F-3 + 测试环境安全（4 文件）

| # | 文件 | Git 状态 | 改动 |
|---|---|---|---|
| 1 | `src/ai_factory_os/services/foundation/uninstall.py` | ` M` | +116 行：进程误判修复（`_read_argv` / `_is_factory_service_argv` / `_self_and_ancestor_pids`） |
| 2 | `scripts/test_f3_factory_uninstall.py` | ` M` | +进程识别测试 9 项 + 锁 5 项 + 快照自检 5 项 + tmp_path 隔离 |
| 3 | `docs/audit/AI_FACTORY_OS_FOUNDATION_WHEEL_FIXTURE_CONCURRENCY.md` | `??` | 轮子并发 + 进程误判报告 |
| 4 | `docs/audit/AI_FACTORY_OS_TEST_ENVIRONMENT_SAFETY.md` | `??` | 测试环境安全专项 + P1 修复记录 |

**注意**：`test_f3_factory_uninstall.py` 同时包含：
- Wheel fixture 跨进程锁（第 2 项工作）
- 进程识别测试（第 6 项工作）
- 环境快照保护（第 8 项工作）

三者**同属 F-3 测试文件**，无法拆分（同一文件的连续增量）。合并为一个 commit 合理。

---

## 6. 文件与 Agent 修改归属

### 6.1 混合归属文件（同文件含多方修改）

| 文件 | Codex 部分 | Hermes 部分 | 可否拆分 |
|---|---|---|---|
| `apps/api/main.py` | 统一 App/Root/认证/Router 装配 | `/api/foundation/*` 路由、`_READONLY_COMMANDS` 相关 | ❌ 无法拆分（同一文件） |
| `apps/cli/main.py` | CLI 基础设施 | doctor/repair/uninstall/start/stop/restart 分发 | ❌ 无法拆分 |
| `src/.../foundation/lifecycle.py` | （无） | Lifecycle API 自管理 90 行 | ❌ 已归批次 B |
| `src/.../foundation/uninstall.py` | （无） | 进程误判修复 116 行 | ❌ 已归批次 D |

### 6.2 判定：混合文件整体归属

虽然 `apps/api/main.py` 与 `apps/cli/main.py` 含多方修改，
但：

1. 两者都是**同一交付单元**（API Gateway + Foundation 接线）的一部分
2. Codex 报告已明确定义 31 文件闭包为**单一提交边界**
3. 拆分会产生**不可导入的中间状态**（`security.py` 未跟踪，`main.py` 引用它）

⇒ **整体归批次 B，标记为"多方合作但同一交付"**，不属于 `BLOCKED_MIXED_OWNERSHIP`。

---

## 7. ★ 批次 E：版本事实源缺口（1 文件）

### 7.1 问题

| 项 | HEAD 中 | 工作区 |
|---|---|---|
| `pyproject.toml` 版本 | **`1.3.50`** | **`1.4.0`** |
| `scripts/install.sh` | 硬编码 `1.1.15` | 动态读 pyproject |
| Foundation 服务代码 | 已提交（1.4.0 语义） | — |

### 7.2 严重性

**干净 checkout 会构建出 `1.3.50` 的 wheel**，与：
- `install.sh` 的动态读取逻辑（F-5 修复）不一致
- `docs/audit/*F5*` 报告的验收结论不一致
- 已提交的服务代码预期不一致

### 7.3 必须补入批次 B 前的文件

| # | 文件 | Git 状态 | 改动 |
|---|---|---|---|
| 1 | `pyproject.toml` | ` M` | `version = "1.3.50"` → `"1.4.0"` |
| 2 | `scripts/install.sh` | ` M` | +128 行（F-5 动态版本 + 装后校验） |
| 3 | `docs/ssot/architecture.md` | ` M` | 服务域 11→12（登记 `foundation`） |
| 4 | `apps/cli/registry.py` | ` M` | +19 行（F-2 命令域登记） |

这 4 个文件是 **F-1/F-2/F-5 的必要补充**，此前遗漏在批次 A 之外。

**建议**：作为**批次 A'（Foundation 补齐）**单独提交，位于 B 之前。

---

## 8. 明确不能提交的文件

### 8.1 未验收的其他 Agent 工作（不提交）

| 类别 | 示例文件 | 数量 |
|---|---|---|
| 路由/模型发现 | `test_r01_*.py`、`test_model_*.py`、`test_p0*.py` | 约 15 个测试 |
| B1 架构 | `test_b1_*.py`、`src/.../architect/` 相关 | 4 个测试 |
| Chat/Conversation | `test_chat_*.py` | 2 个测试 |
| Execution Runtime | `execution/runtime/adapters/hermes.py` 等 | 5 个文件 |
| Work/Decomposition | `services/work/decomposition.py` | 106 行 |
| 其他文档 | `docs/product/*.md` 等 | 约 30 个 |

### 8.2 已确认可安全排除的改动

**`execution/runtime/adapters/`（5 文件）**：

```
 M src/ai_factory_os/services/execution/runtime/__init__.py       (24 行, lint)
 M src/ai_factory_os/services/execution/runtime/adapters/__init__.py  (2 行, __all__ 排序)
 M src/ai_factory_os/services/execution/runtime/adapters/echo.py   (6 行)
 M src/ai_factory_os/services/execution/runtime/adapters/hermes.py (71 行, 新增私有方法)
 M src/ai_factory_os/services/execution/runtime/registry.py        (2 行)
```

**核实结论：不影响批次 B 的干净 checkout 启动**：

- `HermesRuntimeAdapter` 类在 HEAD 版本**已存在**（`git show HEAD:...hermes.py` 确认）
- 新增的是私有方法 `_route_hint` / `_workdir`（内部实现，不改变导出契约）
- `__init__.py` 的改动仅为 `__all__` 排序

⇒ CLI 顶层 `from ai_factory_os.services.execution.runtime.adapters import BUILTIN_ADAPTERS`
在 HEAD 版本即可满足。**可安全排除，不构成阻塞。**

### 8.3 生产数据与用户配置

| 项 | 状态 |
|---|---|
| `~/.factory/*` | ✅ 不在仓库内，不受影响 |
| `.venv/` | ✅ 被 gitignore |
| `build/` | ✅ 被 gitignore |
| `*.pyc` / `__pycache__/` | ✅ 被 gitignore |

---

## 9. 批次间依赖关系

```
A (已提交 b7039a26/596f737b/47ab4ad9)
   │
   ├─→ A' (Foundation 补齐: pyproject 1.4.0 + install.sh + architecture.md + registry.py)
   │      └─ 独立，无前置依赖；但建议在 B 之前，使版本号一致
   │
   ├─→ B (Runtime 闭包 32 文件)
   │      └─ 依赖: A 的 foundation 服务（已提交）+ A' 的 pyproject（推荐）
   │      └─ 硬依赖: lifecycle.py 的 90 行增量（必须同批）
   │
   ├─→ C (测试与文档 18 文件)
   │      └─ 依赖: B（测试被测对象）
   │
   └─→ D (F-3 修复 4 文件)
          └─ 依赖: A 的 uninstall.py（已提交）
          └─ 独立于 B/C（uninstall.py 不被 API 引用）
```

**关键**：`lifecycle.py` 同时在 B 的闭包和 Foundation 增量中 —— **只能归 B**。
若归 D，B 会因 `AttributeError` 无法启动。

---

## 10. 建议提交顺序与标题

| 顺序 | 批次 | 文件数 | 建议标题 |
|---|---|---|---|
| 1 | **A'** | 4 | `chore(foundation): 版本事实源统一至 1.4.0 并登记 foundation 服务域` |
| 2 | **B** | 32 | `feat(api): API Gateway / Security / Plugin / MCP 运行时闭包` |
| 3 | **C** | 18 | `test(api): API Gateway 与 Foundation 接线专项测试及验收报告` |
| 4 | **D** | 4 | `fix(foundation): F-3 卸载进程误判修复与测试环境安全保护` |

**合计 58 个文件 / 4 个新 commit。**

---

## 11. 提交前必要验证项

每个批次提交前应执行（**本轮未执行**，仅列出）：

| # | 验证项 | 批次 |
|---|---|---|
| 1 | `git diff --cached --name-only` 逐项核对，确认无夹带 | 全部 |
| 2 | 确认 `security.py` 完整 814 行被纳入（`git show :apps/api/security.py \| wc -l`） | B |
| 3 | `pyproject.toml` 版本为 `1.4.0` | A' |
| 4 | `lifecycle.py` 的 90 行在 B 中，不在 D 中 | B/D |
| 5 | 干净 checkout 可 `import apps.api.main` | B |
| 6 | 干净 checkout 可 `import apps.cli.main` | B |
| 7 | `test_f3_factory_uninstall.py` 单文件完整纳入 | D |
| 8 | 未纳入 `execution/runtime/adapters/*` | 全部 |
| 9 | 未纳入 `services/work/decomposition.py` | 全部 |
| 10 | 未纳入 49 个 untracked 测试中非本批次者 | C |

---

## 12. 最终结论

### **PARTIALLY_READY**

| 判定 | 说明 |
|---|---|
| ✅ 批次 A | 已提交，核实无误，无需再动 |
| ✅ 批次 A' | 边界清晰，4 文件可独立提交 |
| ✅ 批次 B | 32 文件，闭包完整，有明确验收报告，可提交 |
| ✅ 批次 C | 18 文件，均为本批次配套测试与文档，可提交 |
| ✅ 批次 D | 4 文件，边界清晰，可提交 |
| ⚠️ 排除项 | `execution/runtime/adapters/*` 5 文件、`decomposition.py` 等未验收改动，已核实可安全排除 |

**没有 `BLOCKED_MIXED_OWNERSHIP` 文件。**

存在混合归属的文件（`apps/api/main.py`、`apps/cli/main.py`）经核实
属于**同一交付单元内的多方合作**，而非需要拆除的冲突 —— Codex 报告
已明确定义其为一个提交边界，且拆分会产生不可导入状态。

**唯一需要用户裁决的事项**：
`verification_store.py` 的 4 行 lint 改动是否随批次 B 提交
（建议：是 —— 它是 CLI 真实依赖，且改动无害）。

**具备提交条件。** 但本任务不授权执行 Git 写操作，故止于此。
