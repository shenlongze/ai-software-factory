# AI Factory OS — Foundation P0 代码同步与阶段性 Git 提交

> 日期：2026-11-23 · 本地提交（未 push、未安装）
> 基线：HEAD `1b436056` · branch `main` · 与 `origin/main` 同步

---

## 结论：**PARTIALLY_COMMITTED**

**15 个纯新增文件已安全提交为 3 个 commit。**

**6 个混合文件暂不提交** —— 实测发现它们与并行 Agent 的未验收工作混杂，
整文件提交会夹带 2700+ 行他人代码。已按用户决策保留现场，等待拆分方案。

---

## 1. 执行前状态

| 项 | 值 |
|---|---|
| HEAD | `1b436056e66709e79b815dfd77812e418f4674f8` |
| 分支 | `main` |
| upstream | `origin/main`，**ahead=0**（同步） |
| stash | 0 |
| 修改文件 | 269 |
| 未跟踪文件 | 123 |

---

## 2. Foundation P0 文件归属清单

### 2.1 可安全提交（纯新增，15 个）

| # | 文件 | 行数 | 归属 |
|---|---|---|---|
| 1 | `src/.../services/foundation/__init__.py` | 44 | F-1~F-4 包导出 |
| 2 | `src/.../services/foundation/diagnose.py` | 769 | **F-1 Doctor** |
| 3 | `src/.../services/foundation/repair.py` | 602 | **F-2 Repair** |
| 4 | `src/.../services/foundation/uninstall.py` | 686 | **F-3 Uninstall** |
| 5 | `src/.../services/foundation/lifecycle.py` | 553 | **F-4 Lifecycle** |
| 6 | `scripts/test_f1_factory_doctor.py` | 456 | F-1 测试（40 项） |
| 7 | `scripts/test_f2_factory_repair.py` | 482 | F-2 测试（35 项） |
| 8 | `scripts/test_f3_factory_uninstall.py` | 420 | F-3 测试（23 项） |
| 9 | `scripts/test_f4_startup_lifecycle.py` | 408 | F-4 测试（20 项） |
| 10 | `scripts/test_f5_version_consistency.py` | 187 | F-5 测试（15 项） |
| 11 | `docs/audit/...FOUNDATION_F1_FACTORY_DOCTOR.md` | 456 | 验收报告 |
| 12 | `docs/audit/...FOUNDATION_F2_FACTORY_REPAIR.md` | 487 | 验收报告 |
| 13 | `docs/audit/...FOUNDATION_F3_UNINSTALL.md` | 403 | 验收报告 |
| 14 | `docs/audit/...FOUNDATION_F4_STARTUP_LIFECYCLE.md` | 462 | 验收报告 |
| 15 | `docs/audit/...FOUNDATION_F5_VERSION_CONSISTENCY.md` | 378 | 验收报告 |

**合计 6437 行新增，全部为 Foundation P0 独占文件。**

### 2.2 暂不提交（混合文件，6 个）

| 文件 | Foundation 增量 | 文件总增量 | 占比 | 结论 |
|---|---|---|---|---|
| `apps/cli/main.py` | ~66 行 | **1853 行** | **3.6%** | ❌ 混杂 |
| `apps/api/main.py` | ~12 行 | **870 行** | **1.4%** | ❌ 混杂 |
| `apps/api/security.py` | 6 常量 + 3 段规则 | 814 行（整文件未跟踪） | 极小 | ❌ 混杂 |
| `apps/cli/registry.py` | 19 行 | 19 行 | 多数 | ⚠️ 但含他域登记 |
| `scripts/install.sh` | F-5 版本读取 | 128 行 | 部分 | ⚠️ 混杂 |
| `docs/ssot/architecture.md` | foundation 域登记 | 9 行 | 多数 | ⚠️ 但属 SSoT |

#### 为什么不能整文件提交

**实测 diff 统计**：

```
apps/cli/main.py    Foundation 相关新增 66 / 总新增 1853 行  = 3.6%
apps/api/main.py    Foundation 相关新增 12 / 总新增  870 行  = 1.4%
```

`apps/api/security.py` 是 **Git 未跟踪的 814 行完整模块**，其中：
- Foundation 增量：6 个权限常量 + 3 段路由规则
- 其余：MCP / Plugin / API 安全框架（属于 T2-C-04A 等前序工作）

**若整文件提交，会把并行 Agent 尚未验收的 2700+ 行一并纳入基线**，
违反「不提交其他 Agent 未完成的工作」的硬约束。

---

## 3. `apps/api/security.py` 归属与处理结论

### 3.1 归属核实

| 检查项 | 结果 |
|---|---|
| 是否为项目实际 API 安全模块 | ✅ 是（`install_security` / `authorization_rule` / `Principal`） |
| 被哪些模块依赖 | 6 个：`main.py` / `plugins.py` / `mcp_read.py` / `mcp_write.py` / `mcp_install.py` / 自身 |
| 是否可独立导入 | ✅ 实测导入成功 |
| `main.py` 是否硬依赖 | ✅ 3 处引用 |
| Foundation 增量 | 6 常量 + 3 段规则（L88-101, L472-495） |
| 是否含其他 Agent 内容 | ✅ **是**（MCP / Plugin 权限框架） |

### 3.2 处理结论

**暂不提交。**

理由：
1. 该文件是**项目必需源码**，最终必须纳入 Git（否则 API 无法导入）
2. 但其内容同时包含 Foundation 与并行 Agent 的成果，**无法只提交局部**
   （Git 无法提交"文件的一部分"，而拆成 patch 会导致中间状态不可导入）
3. 按用户决策：保留现场，等待与 Codex 的交付合并方案

**后续处理建议**：待 Codex 工作验收后，将整个 `security.py` 作为一次
「API 安全模块纳入版本控制」的独立提交，commit message 注明包含的各方成果。

---

## 4. 测试实际结果

### 4.1 Foundation 五项专项（并行运行）

```
.venv/bin/python -m pytest test_f1_factory_doctor.py test_f2_factory_repair.py \
    test_f3_factory_uninstall.py test_f4_startup_lifecycle.py \
    test_f5_version_consistency.py -q
→ 4 failed, 129 passed in 61.56s
```

### 4.2 失败归因（重要）

4 个失败全部在 `test_f3_factory_uninstall.py`：

```
test_dry_run_deletes_nothing
test_real_install_then_uninstall
test_uninstall_second_time_rejected
test_cli_full_cycle
```

**单独运行 F-3 复测**：

```
.venv/bin/python -m pytest scripts/test_f3_factory_uninstall.py -q -p no:randomly
→ 23 passed in 40.23s
```

**归因：并发资源竞争，非代码缺陷。**

这 4 个用例都依赖 `wheel_path` fixture（`pip wheel` 构建），
多个测试文件并行时会同时构建 wheel，互相干扰导致超时或产物竞争。

- ✅ 不属于 Foundation 本次提交引入的问题
- ✅ 不属于其他 Agent 工作导致的问题
- ✅ 属于测试夹具的并发隔离不足

**建议后续修复**：给 `wheel_path` fixture 加文件锁或改为串行构建缓存。

### 4.3 全量基线（本轮未重跑）

本轮之前 F-4 验收时全量结果为 **1351 passed / 0 failed**。
本轮仅做 Git 操作，未改动任何源码，故未重跑全量。

---

## 5. 提交记录

### Commit 1 — `b7039a26`

```
feat(foundation): F-1~F-4 服务实现（Doctor/Repair/Uninstall/Lifecycle）
```

| 文件 | 行数 |
|---|---|
| `services/foundation/__init__.py` | +44 |
| `services/foundation/diagnose.py` | +769 |
| `services/foundation/lifecycle.py` | +553 |
| `services/foundation/repair.py` | +602 |
| `services/foundation/uninstall.py` | +686 |
| **合计** | **+2654** |

### Commit 2 — `596f737b`

```
test(foundation): F-1~F-5 专项测试（130 项）
```

| 文件 | 行数 |
|---|---|
| `test_f1_factory_doctor.py` | +456 |
| `test_f2_factory_repair.py` | +482 |
| `test_f3_factory_uninstall.py` | +420 |
| `test_f4_startup_lifecycle.py` | +408 |
| `test_f5_version_consistency.py` | +187 |
| **合计** | **+1953** |

### Commit 3 — `47ab4ad9`

```
docs(foundation): F-1~F-5 验收报告
```

| 文件 | 行数 |
|---|---|
| F1 / F2 / F3 / F4 / F5 报告 | +2186 |

**三个提交合计：+6793 行，15 个文件，0 删除。**

---

## 6. 未提交文件清单及归属

### 6.1 Foundation 相关但未提交（6 个）

| 文件 | 未提交原因 |
|---|---|
| `apps/cli/main.py` | 与 1787 行他人改动混合 |
| `apps/api/main.py` | 与 858 行他人改动混合 |
| `apps/api/security.py` | 整文件含他人成果，无法局部提交 |
| `apps/cli/registry.py` | 含他域命令登记 |
| `scripts/install.sh` | 含其他安装改动 |
| `docs/ssot/architecture.md` | SSoT 文档，含他域变更 |

### 6.2 其他 Agent 工作（保持原样）

工作区剩余 **269 modified + 108 untracked**，包括：

- MCP 相关：`mcp_installer.py` / `mcp_runtime.py` / `mcp_session_manager.py` / `apps/api/mcp_*.py`
- LLM 路由：`providers/adapters/direct.py` / `capability_contract.py` / `discovery.py` / `management.py`
- Plugin：`apps/api/plugins.py` / `plugin_manifests.py`
- 其他测试：约 50 个 `test_*.py`
- 其他文档：约 40 份 audit / product 文档

**全部未触碰。**

---

## 7. 其他 Agent 工作保护

| 保护项 | 状态 |
|---|---|
| 未执行 `git add .` | ✅ 全部显式路径 |
| 未执行 reset/clean/checkout/restore/stash | ✅ |
| 未修改任何非 Foundation 文件 | ✅ |
| 未提交他人未验收代码 | ✅（通过排除混合文件） |
| staged diff 逐项核对 | ✅ 每 commit 前检查 |

**验证**：modified 数从 269 → 269（未变），
untracked 从 123 → 108（正好减少 15 个已提交文件）。

---

## 8. 生产环境保护

| 项 | 值 |
|---|---|
| `~/.factory/models.json` | `bb99897d` 未变 |
| `~/.factory/providers.json` | `0208c5fe` 未变 |
| `~/.factory/.env` | `122e1bb6` 未变 |
| `~/factory-venv` | **未安装、未升级、未修改** |
| 已安装版本 | 1.4.0（仍是 11-22 的 wheel） |
| 生产服务 | 未启动、未停止 |
| install.sh 执行 | **未执行** |

---

## 9. 当前 HEAD 与远端关系

```
HEAD: 47ab4ad9 (local main)
远端: origin/main = 1b436056
状态: ahead 3 commits（未 push）
```

**未执行 push**（按任务约束）。

---

## 10. 未解决问题及后续事项

### P1 — 混合文件拆分（阻塞完整同步）

| 问题 | 影响 | 建议 |
|---|---|---|
| `apps/cli/main.py` 3.6% Foundation | 新命令（repair/uninstall/stop/restart）未进版本控制 | 待 Codex 交付验收后整体提交，或用 `git add -p` 分块 |
| `apps/api/main.py` 1.4% Foundation | 新路由未进版本控制 | 同上 |
| `apps/api/security.py` 未跟踪 | **API 当前无法从干净 checkout 启动** | 需最先解决 |

### P2 — 测试夹具并发隔离

`test_f3_factory_uninstall.py` 的 `wheel_path` fixture 在多文件并行时竞争。
建议加文件锁或模块级缓存。

### P3 — 生产部署（下一步独立阶段）

`~/factory-venv` 仍是 11-22 的旧 wheel（1.4.0，**不含 F-1~F-4 的任何命令**）。
需重新运行 `scripts/install.sh` 才能使用新能力。

**本轮明确不执行安装。**

---

## 11. 逐条对照任务要求

| 要求 | 状态 |
|---|---|
| 获取工作区快照 | ✅ §1 |
| 核实 Foundation 文件归属 | ✅ §2 |
| 处理 security.py 归属 | ✅ §3（结论：暂不提交） |
| 不覆盖其他 Agent 工作 | ✅ §7 |
| 提交前检查 staged diff | ✅ 每次提交前核对 |
| 不使用 `git add .` | ✅ |
| 运行专项测试 | ✅ §4（发现并发竞争问题） |
| 提交边界清晰 | ✅ 3 个 commit 各司其职 |
| **未 push** | ✅ |
| **未安装/升级** | ✅ |
| **未改生产数据** | ✅ §8 |

---

## 12. 最终状态

```
Foundation P0 已进入 Git:  15 个文件 / 3 个 commit / +6793 行
混合文件待拆分:            6 个（含 security.py）
其他 Agent 工作:           完全保留（269 modified + 108 untracked）
生产环境:                  未触碰
远端:                      未 push（ahead 3）
```

**五项验收成果的"独立部分"已固化，"接线部分"因文件混合而暂缓。
需要拆分方案或等待并行工作验收后才能完成完整同步。**
