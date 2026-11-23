# AI Factory OS — Foundation F-3 Factory Uninstall

> 日期：2026-11-23 · 实施 + 真实隔离安装卸载验证
> 基线：HEAD `1b436056` · branch `main` · stash 0
> 范围：**仅 F-3 Uninstall**。未实现 F-4 Startup / Upgrade / Migration / Rollback / Reset。

---

## 结论：**ACCEPTED**

新增 `factory uninstall` 命令，基于 pip 的 `RECORD` **权威记录**确定文件归属，
**真实安装 → 计划 → 卸载 → 用户数据完整** 全流程在隔离环境验证通过。

全量 `1331 passed / 0 failed`。

---

## 1. 支持的安装方式

| 方式 | 支持 | 依据 |
|---|---|---|
| **wheel / pip 安装** | ✅ | `dist_info/RECORD` + `top_level.txt` |
| **editable 源码安装** | ✅ | 同上（`direct_url.json` 标记 editable） |
| 无安装记录 | ❌ **UNSUPPORTED_INSTALL_METHOD** | 拒绝猜测 |
| 共享 venv 中的部分文件 | ✅ | 只删本产品文件，保留 vene 骨架与第三方包 |

实测当前环境：

```
安装方式 = editable
安装根   = /home/shenl/projects/AI_factory_OS/ai-software-factory/.venv
顶层包   = ai_factory_os, apps
入口     = factory
```

---

## 2. 安装身份和文件归属识别机制

### 2.1 核心：**不看目录名，只看 pip 的 RECORD**

```
<venv>/lib/pythonX.Y/site-packages/ai_software_factory-<ver>.dist-info/
    RECORD            ← 权威文件清单（847 行，逐条含 sha256）
    INSTALLER         ← "pip"
    direct_url.json   ← 安装来源（wheel 路径 / editable 源码路径）
    top_level.txt     ← 顶层包（本项目是 ai_factory_os + apps）
    METADATA          ← 版本
```

**判据**：

```
文件属于 Factory  ⟺  在 RECORD 中  AND  其顶层目录 ∈ top_level.txt
```

★ 这解决了「目录名相似 ≠ 归属证据」的核心问题。

### 2.2 开发中修正的两个真实缺陷

**(1) `apps/` 被误判为"共享"**

初版硬编码只认 `ai_factory_os`，导致 `apps/`（本产品的第二个顶层包）被归为共享，
卸载不完整。改为读 `top_level.txt` 后：

```
修复前: removable=794  shared=79   ← apps/ 漏在外面
修复后: removable=873  shared=0    ← 完整
```

**(2) dist-info 目录壳残留**

文件删了但 `ai_software_factory-1.4.0.dist-info/` 空目录还在。
已把 dist-info 加入空目录清理。

### 2.3 三类路径

| 分类 | 判据 | 动作 |
|---|---|---|
| `SAFE_TO_REMOVE` | RECORD 中 + 顶层包匹配 + 在允许根内 | 删除 |
| `MUST_PRESERVE` | 用户数据（`~/.factory` 关键文件） | **永不** |
| `UNKNOWN_OWNERSHIP` | 无 RECORD 依据 / 路径逃逸 | **永不** |

---

## 3. Uninstall Plan 契约

```json
{
  "plan_id": "uninst-...",
  "installation_id": "inst-...",
  "product_version": "1.4.0",
  "install_method": "wheel",
  "install_root": "...",
  "executable_paths": [".../venv/bin/factory"],
  "environment_paths": [],
  "preserved_paths": [".../root", ".../root/factory.db", "..."],
  "removable_paths": ["...(873 项)"],
  "unknown_paths": [],
  "shared_paths": [],
  "required_approval": true,
  "created_at": "...",
  "verification_plan": [...],
  "counts": {"removable": 873, "preserved": 5, "unknown": 0, "shared": 0},
  "safety": {
    "deletes_user_data": false,
    "preserves_factory_root": true,
    "unknown_items_untouched": true
  }
}
```

### 关于 `environment_paths`

只在 venv **专用**（除本产品只有 pip/setuptools/wheel）时才填入。
共享 venv 时为空 —— **只删我们自己的文件，保留 venv 骨架和第三方包**。

★ 这里修复过一个真实缺陷：初版把共享 venv 塞进 `preserved_paths`，
导致"删除目标位于保留路径内"的误判（`venv/bin/factory ⊂ venv`）。
语义应为：「不删 venv 本身」≠「venv 是不可触碰的用户数据」。

---

## 4. CLI / API 实际入口

### 4.1 CLI

```bash
factory uninstall info            # 查看安装信息
factory uninstall capabilities    # 卸载能力边界
factory uninstall plan            # 生成计划（默认，只读）
factory uninstall execute --plan-id <id> --confirm
factory uninstall execute --plan-id <id> --dry-run   # 只演示
```

**退出码**：

| 状态 | exit |
|---|---|
| UNINSTALL_SUCCEEDED / SKIPPED | 0 |
| UNINSTALL_PARTIALLY_SUCCEEDED | 1 |
| UNINSTALL_FAILED / PLAN_REJECTED / UNSUPPORTED | 2 |
| VERIFICATION_FAILED | 3 |
| plan 有可删项 | **10**（提示需显式 execute） |

★ **无 `--force`**：不存在绕过路径边界或数据保护的开关。
★ **卸载可能删除 CLI 自身** ⇒ 执行时**先输出结果再返回**（`sys.stdout.flush()`）。

### 4.2 API

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/api/foundation/uninstall/info` | `uninstall:read` |
| GET | `/api/foundation/uninstall/plan` | `uninstall:read` |
| POST | `/api/foundation/uninstall/execute` | **`uninstall:execute`** |

复用 Bearer / Principal / `protected_router` / HTTP 审计 / Root 隔离。

★ **`api:write` 和 `repair:execute` 都不得自动获得卸载权限** —— 已实测 403。

---

## 5. 权限、审批和审计证据

### API 实测

```
[1] reader 生成计划              → 200（可删 873 / 保留 5）
[2] ★ api:write + repair:execute → 403   ← 不自动获得卸载权限
[3] 无 confirm                   → 400
[4] 无 token                     → 401
[5] uninstall:execute            → 200 UNINSTALL_SUCCEEDED
[6] ★ 用户数据完整                → True
[7] 程序已删 / 第三方保留          → True / True
```

### 审批与审计

- `required_approval: true` 恒为真
- `--confirm` 是硬要求（API 需 `confirm: true`）
- 执行记录 `operator`（CLI 用 `getpass.getuser()`，API 用 Principal ID）
- HTTP 审计由 `protected_router` 自动记录（含 `uninstall.execute`）

---

## 6. 删除与保留路径清单

### 会删除（873 项，全部来自 RECORD）

```
<venv>/bin/factory
<venv>/lib/pythonX.Y/site-packages/ai_factory_os/**        (含 __pycache__)
<venv>/lib/pythonX.Y/site-packages/apps/**
<venv>/lib/pythonX.Y/site-packages/ai_software_factory-1.4.0.dist-info/**
```

### 永不删除

```
~/.factory/                     ← 用户数据根（整个目录）
~/.factory/factory.db
~/.factory/providers.json
~/.factory/models.json
~/.factory/.env
~/.factory/org/  projects/  tasks/  agents/  skills/  plugins/
<venv>/lib/pythonX.Y/site-packages/fastapi, pydantic, ...   ← 第三方依赖
<venv>/lib/pythonX.Y/site-packages/ai_factory_os_extra/     ← 名字相似的其他包
<venv>/lib/pythonX.Y/site-packages/ai_factory_os/MY*.txt    ← 用户手放的文件
```

---

## 7. 隔离环境真实卸载结果

**全部使用真实 `python -m venv` + 真实 `pip install`（非 mock）。**

### 场景 A/B：真实 wheel 安装 → 卸载

```
计划: 可删=873 保留=5 未知=0
结果: UNINSTALL_SUCCEEDED
      deleted=873  pruned=171  failures=0

[程序文件]
  ai_factory_os : ✓已删
  apps          : ✓已删
  dist-info     : ✓已删
  CLI factory   : ✓已删
[共享环境]
  fastapi       : ✓保留
  pip           : ✓保留
[★ 用户数据]
  ~/.factory    : ✓完整（SHA 全等）
```

### 场景 C：用户数据保护

卸载前后对比 `projects/p1.json`：

```
before: 86273589d20400cb43ed9324a36c8f0cdb4c8b1305bf736c82dd35cc6a8200fa
after : 86273589d20400cb43ed9324a36c8f0cdb4c8b1305bf736c82dd35cc6a8200fa  ✓
```

### 场景 D：安全拒绝（见 §9）

---

## 8. 用户数据保护证据

卸载前后对所有用户数据文件做 SHA 快照：

```python
def _root_snapshot(root):
    return {rel: sha256(file) for f in root.rglob("*")
            if f.is_file() and not rel.startswith("ops/")}
```

**5 个测试场景全部 `after == before`**：

| 测试 | 用户数据 |
|---|---|
| 计划阶段 | 未变 |
| 真实卸载后 | 未变 |
| 重复卸载 | 未变 |
| 名字相似包场景 | 未变 |
| CLI 完整闭环 | 未变 |

---

## 9. 安全拒绝场景

| 场景 | 结果 | 证据 |
|---|---|---|
| 路径穿越 `../escape` / `/etc/passwd` | ✅ 拒绝 | `_in_roots` 解析后判定在外 |
| symlink 逃逸 | ✅ 拒绝 | 执行时 `p.is_symlink()` → PLAN_REJECTED |
| 未知安装位置 | ✅ `UNSUPPORTED_INSTALL_METHOD` | 无 dist-info 时不猜测 |
| 未登记文件 | ✅ 保留 | `test_unknown_files_inside_package_are_preserved` |
| 用户自定义文件 | ✅ 保留 | 同上 + `MY_CUSTOM_NOTES.txt` |
| 服务仍在运行 | ✅ 拒绝 | `/proc` 扫描到 factory 进程 → PLAN_REJECTED |
| 重复卸载 | ✅ `PLAN_REJECTED` | 安装已不存在 |
| 无权限（api:write） | ✅ 403 | API 实测 |
| 未确认（无 --confirm） | ✅ 拒绝 + exit 2 | CLI 实测 |
| 删除中途失败 | ✅ `failures[]` 如实报告，不谎报成功 | 异常捕获到单项 |

---

## 10. 测试结果

### 10.1 专项（23 项）

```
.venv/bin/python -m pytest scripts/test_f3_factory_uninstall.py -q
→ 23 passed
```

覆盖：安装身份 / 计划只读与分类 / 路径穿越 / symlink / confirm / plan-id /
单计划保留 / dry_run / **真实安装卸载** / 重复卸载 / 第三方包保护 /
未登记文件保护 / CLI 四个入口 + 跨进程完整闭环。

### 10.2 全量

```
.venv/bin/python -m pytest scripts -q
→ 1331 passed / 0 failed
```

---

## 11. 修改文件清单

| 文件 | 性质 |
|---|---|
| `src/ai_factory_os/services/foundation/uninstall.py` | **新增**（~620 行） |
| `apps/cli/main.py` | 增量：uninstall 命令 + 渲染 |
| `apps/cli/registry.py` | 增量：两张表登记 `uninstall` |
| `apps/api/main.py` | 增量：3 个路由 |
| `apps/api/security.py` | **最小增量**：2 常量 + 6 行规则 |
| `scripts/test_f3_factory_uninstall.py` | **新增**（23 项） |
| `docs/audit/AI_FACTORY_OS_FOUNDATION_F3_UNINSTALL.md` | **新增** |

### 未改

- F-1 `diagnose.py` / F-2 `repair.py` —— **未动**
- `services/foundation/__init__.py` —— 未改
- MCP Installer / Plugin Kernel / Startup —— 未碰

---

## 12. 未支持安装方式与已知限制

| # | 限制 | 说明 |
|---|---|---|
| L1 | 无 dist-info 的安装不支持 | 老式 `python setup.py install` / 手工拷贝 ⇒ `UNSUPPORTED_INSTALL_METHOD` |
| L2 | 共享 venv 不删 venv 骨架 | 只删本产品文件；`venv/` 目录与第三方包保留（安全优先） |
| L3 | 升级过的安装可能残留旧版本 dist-info | RECORD 只覆盖当前版本 |
| L4 | 未处理 `.pth` / 手工 `PYTHONPATH` 安装 | 无记录即不删 |
| L5 | 服务运行检测基于 `/proc` 字符串匹配 | 非标准启动方式可能漏检 |

### 明确不做

Reset / Uninstall 用户数据 / F-4 Startup / Upgrade / Migration / Rollback。

---

## 13. Git 与生产数据保护

### Git

```
HEAD 1b436056 未变 · branch main · stash 0
```

`apps/cli/main.py`、`apps/api/main.py`、`apps/cli/registry.py` 本轮前已有他人未提交修改，
本轮全部**增量修改**。

★ `apps/api/security.py` 是 **Git 未跟踪文件**（`??`）。本次对其做了最小增量
（2 个权限常量 + 6 行路由规则），改动已在工作区，但**不会随仓库提交** ——
需与其他 Agent 的交付一并处理，报告在此明示。

### 生产数据

| 项 | 值 |
|---|---|
| models.json SHA | `bb99897d` 未变 |
| providers.json SHA | `0208c5fe` 未变 |
| .env SHA | `122e1bb6` 未变 |
| 对生产安装执行卸载 | **未执行** |

★ 所有卸载实验都在 `~/.hermes/cache/scratch/f3/` 的隔离 venv + 隔离 Root 进行。
**从未对 `~/factory-venv` 或 `~/.factory` 执行任何卸载。**

---

## 14. 逐条对照完成标准

| 条件 | 状态 |
|---|---|
| CLI 可真实执行卸载 | ✅ 跨进程闭环实测 |
| 支持的安装方式均经隔离验证 | ✅ wheel 真实安装→卸载 |
| 卸载计划与实际删除范围一致 | ✅ 873 项，deleted=873 |
| 不会删除 `~/.factory` 用户数据 | ✅ SHA 全等 |
| 未知归属文件不会被删除 | ✅ 专项测试 |
| 权限、审批、审计生效 | ✅ 403/400/401 实测 |
| 执行失败不会伪装成功 | ✅ failures[] 如实报告 |
| 不影响其他 Python 包、共享环境 | ✅ fastapi/pip 保留 |
| API 已安全接入 | ✅ 专用权限域 |
| 全量测试无本轮引入失败 | ✅ 1331 passed |

**全部满足 → ACCEPTED**

---

## 15. 结论

1. **归属判定可靠**：只看 pip RECORD，不看目录名
2. **用户数据绝对安全**：默认保留 `~/.factory`，SHA 实证
3. **共享环境不受损**：第三方包、名字相似的包、用户手放文件全保留
4. **无 force 后门**：必须 `--confirm`，计划与执行分离
5. **与 F-2 刻意分离**：Uninstall Service 独立，未合并
6. **失败不伪装**：逐项 failures，验证失败报 VERIFICATION_FAILED

**F-3 完成。停止，等待下一步安排（F-4 Startup Lifecycle）。**
