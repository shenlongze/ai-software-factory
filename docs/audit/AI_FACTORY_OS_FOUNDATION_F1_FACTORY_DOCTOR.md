# AI Factory OS — Foundation F-1 Factory Doctor

> 日期：2026-11-23 · 实施 + 隔离环境真实验证
> 基线：HEAD `1b436056` · branch `main` · stash 0
> 范围：**仅 F-1 Doctor**。未实现 Repair / Reset / Uninstall / Startup / Upgrade / Migration / Rollback。

---

## 结论：**ACCEPTED**

`factory doctor` 从"只看 LLM Provider"升级为覆盖 **F1-01 ~ F1-07 七大类、21 项检查**的
只读系统诊断。六个故障场景全部准确识别，且**每次诊断前后文件系统完全不变**。

全量 `1273 passed / 0 failed`。

---

## 1. 原有 Doctor 的实现与调用链

### 1.1 原实现（F-1 之前）

```
apps/cli/main.py:1609   args.command == "doctor"
   → cmd_provider_doctor(ctx, _NS(...))        # apps/cli/commands.py:4839
   → LLMControlPlane(root/providers.json).load()
   → 7 项检查：配置可读 / enabled provider / 每 provider 的 key + base_url / 降级链
   → 返回 {ok, checks[], summary, next}
   → _print_provider_setup("doctor", result)   # apps/cli/main.py:4881
```

**共 71 行，只查 Provider。** 不查 Python、Root、目录、数据库、依赖、服务、Plugin。

### 1.2 关键事实

- 原 `cmd_provider_doctor` 的检查是**真实**的（读真实 providers.json、真实环境变量）
- 但覆盖面只有 LLM 一层 —— 不是"环境体检"
- `docs` / `README` 却把它描述成"一键自检"，名不副实

---

## 2. 新增诊断检查项（21 项 / 7 类）

| ID | 类别 | 检查 | 失败后果 |
|---|---|---|---|
| F1-01-01 | 运行环境 | Python 版本 ≥3.12 | CRITICAL |
| F1-01-02 | | 解释器路径 | INFO |
| F1-01-03 | | 虚拟环境 | LOW |
| F1-01-04 | | 安装版本（可读性） | HIGH |
| F1-01-05 | | 必要依赖（pydantic/yaml/fastapi/uvicorn） | HIGH |
| F1-02-01 | Factory Root | Root 存在 | CRITICAL |
| F1-02-02 | | 5 个必备子目录 | MEDIUM |
| F1-02-03 | | 可读可写 + 权限位 | HIGH |
| F1-02-04 | | 软链接逃逸 | LOW |
| F1-03-01 | 配置 | providers.json 可解析 | HIGH |
| F1-03-02 | | models.json 可解析 | LOW |
| F1-03-10 | | 配置文件权限（.env 不应全局可读） | LOW |
| F1-04-01 | 数据 | factory.db 存在 | MEDIUM |
| F1-04-02 | | **数据库可读（mode=ro + integrity_check）** | CRITICAL |
| F1-04-03 | | **只读性自证（前后快照比对）** | CRITICAL |
| F1-04-04 | | JSON Store 可解析 | HIGH |
| F1-05-01 | 外部依赖 | Git（REQUIRED） | MEDIUM |
| F1-05-02 | | Node.js（OPTIONAL） | LOW → SKIPPED |
| F1-05-03 | | npm（OPTIONAL） | LOW → SKIPPED |
| F1-06-01 | 服务 | 端口监听（只探测，不认领） | INFO |
| F1-06-02 | | Factory 进程（/proc 扫描，不杀） | INFO |
| F1-07-01 | Plugin/MCP | Provider 配置有效性（不输出 key） | MEDIUM |
| F1-07-02 | | Plugin Kernel 注册表（只读） | INFO |
| F1-07-03 | | MCP 安装记录（**不启动** Server） | INFO |

> 表中 21 项为实际运行数；个别项在特定条件下追加（如 F1-02-01b）。

### 关键设计

**F1-04-03「只读性自证」** 是本轮的特殊设计：Doctor 自己验证自己没写盘。
它在检查数据库前后各取一次快照（SHA256/mtime/size + WAL/SHM 存在性），
不一致就报 CRITICAL —— 让"只读"从承诺变成**可验证事实**。

---

## 3. 统一诊断结果契约

```python
@dataclass
class DiagnosticResult:
    check_id: str        # F1-04-02
    category: str        # "F1-04 数据完整性"
    name: str            # "数据库可读"
    status: str          # PASS / WARN / FAIL / SKIPPED / UNKNOWN
    severity: str        # CRITICAL / HIGH / MEDIUM / LOW / INFO
    message: str         # 人话结论
    details: dict        # 结构化证据（已脱敏）
    remediation: str     # 建议操作（Doctor 不执行）
    checked_at: str      # ISO 时间
    duration_ms: float   # 耗时
```

### 摘要规则（确定性，无 LLM）

```
1. 有 CRITICAL/HIGH 的 FAIL  → overall = FAIL
2. 有任何 FAIL               → overall = FAIL
3. 有任何 WARN               → overall = WARN
4. 有 UNKNOWN 且无 FAIL/WARN → overall = UNKNOWN
5. 其余（全 PASS/SKIPPED）   → overall = PASS
```

**退出码契约**：

| overall | exit |
|---|---|
| PASS | 0 |
| WARN | 1 |
| FAIL | 2 |
| UNKNOWN / 空 | 3 |

★ UNKNOWN 与 WARN 分开：UNKNOWN 是"信息不全，不下结论"，不应被当成"有问题"。

---

## 4. CLI 实际运行证据

### 4.1 空 Root（未初始化，真实执行）

```
$ factory --root /tmp/f1-xxx doctor

  F1-05 外部依赖
    ✓ Git（版本控制/项目分析）       已安装: /usr/bin/git
    ✓ Node.js（MCP Server 需要） 已安装: .../node
    ✓ npm（MCP Server 安装需要） 已安装: .../npm
  F1-06 运行服务
    ✓ 端口 8011              未监听
    ✓ Factory 进程           未发现
  F1-07 Plugin / MCP
    – Plugin Kernel        插件注册表不存在（未注册任何插件）
    – MCP Server           未安装任何 MCP Server

  总结: WARN — 3 项警告
    共 21 项: 通过 15 · 警告 3 · 失败 0 · 跳过 3 · 无法检查 0
    退出码: 1 (0=正常 1=警告 2=失败 3=无法完成)

  说明: 本命令**只诊断不修复**。
```

★ **未创建任何目录**（Root 依旧不存在）。

### 4.2 `--json`

```json
{
  "root": "...",
  "generated_at": "2026-11-23T07:31:36+00:00",
  "readonly": true,
  "results": [{"check_id":"F1-01-01","status":"PASS",...}],
  "summary": {...},
  "exit_code": 1
}
```

### 4.3 新增参数

| 参数 | 作用 |
|---|---|
| `--json` | 机器可读（既有） |
| `--category/-c F1-04` | 只查某类（可重复） |
| `--port N` | 服务检查端口 |
| `--verbose/-v` | 显示 details |
| `--provider-only` | **回到 F-1 之前的语义**（只看 Provider） |

★ **向后兼容**：原 `_print_provider_setup` 输出路径保持不变，
只是默认行为升级；`--provider-only` 可完全回到旧行为。

---

## 5. API 接入情况

### 5.1 已接入（复用现有安全架构）

```python
@protected_router.get("/api/foundation/diagnose")
def foundation_diagnose(category: str | None = None, port: int = 8011): ...
```

**复用，非新建**：

| 机制 | 复用方式 |
|---|---|
| 认证 | `protected_router` 的 `require_principal_for_route`（Bearer） |
| 授权 | `security.authorization_rule` 对 GET 默认返回 `api:read` —— **无需改 security.py** |
| Root 隔离 | `_root()` → `current_api_config().root`，与 CLI 同一契约 |
| 审计 | protected_router 自带的 HTTP 审计 |

★ **未修改 `apps/api/security.py`**（Codex 负责的文件）。

### 5.2 实测

```
GET /api/foundation/diagnose          → 200  overall=WARN total=21 readonly=True
GET /api/foundation/diagnose?category=F1-01 → 只返回 F1-01 类
GET /api/foundation/diagnose  (无 token)    → 401
```

★ 路径是 `/api/foundation/diagnose`（非 `/api/v1/`）—— 与现有 `protected_router`
其他路由（`/api/llm/providers` 等）的约定一致。

---

## 6. 隔离环境故障注入结果

六个场景，全部真实执行（非 mock）：

| 场景 | overall | fail | warn | exit | 只读 |
|---|---|---|---|---|---|
| 健康 | WARN | 0 | 2 | 1 | ✅ |
| Root 不存在 | FAIL | 1 | 0 | 2 | ✅（未创建） |
| db 损坏 | FAIL | 1 | 2 | 2 | ✅ |
| db 缺失 | WARN | 0 | 3 | 1 | ✅ |
| 配置损坏 | **FAIL** | **2** | 1 | 2 | ✅ |
| 目录缺失 | WARN | 0 | 3 | 1 | ✅ |

「健康」场景仍有 WARN 是因为隔离环境缺 API key（真实结论，非误报）。

数据库损坏的报错是**明确结论**而非异常堆栈：

```
[FAIL] [CRITICAL] 数据库可读: 数据库损坏: file is not a database
       → 该文件不是有效的 SQLite 数据库；从备份恢复，或确认路径是否正确
```

---

## 7. 只读性验证

### 7.1 方法

对每个场景在 `Doctor.run()` 前后做**完整快照**：

```python
{ 相对路径: (sha256[:16], mtime_ns, size) }   # 所有文件
+ 目录清单
+ 显式检查 factory.db-wal / factory.db-shm 是否存在
```

### 7.2 结果

**五个场景（healthy / no_db / corrupt_db / corrupt_json / missing_dirs）全部 `after == before`。**

另加两条专项验证：

- `test_diagnose_on_missing_root_creates_nothing`：Root 不存在时**不创建**
- `test_mcp_check_does_not_start_server`：`ps` 前后 MCP 进程数不增加

### 7.3 SQLite 只读方式

使用 **`file:...?mode=ro` URI**，并实测验证零副作用：

```
前: ('187786a09a18', 1795418988925769191, 8192, ['t.db'])
后: ('187786a09a18', 1795418988925769191, 8192, ['t.db'])
不变: True
```

★ 普通 `sqlite3.connect()` 在库不存在时会**创建文件**，WAL 模式库会生成 `-wal`/`-shm`
—— 那都是写操作。必须用 `mode=ro`。

---

## 8. 敏感信息脱敏证据

### 8.1 机制

```python
_SENSITIVE = ("key","token","secret","password","passwd","credential",
              "private","api_key","apikey","auth","cookie","session")
# 命中的键，其值整体替换为 "<redacted>" / "<empty>"
```

### 8.2 实测

```
[脱敏验证]
  key_status 可见: {'p1': 'set'}          ← 状态可见（诊断信息保留）
  含 sk-TOPSECRET: False                  ← 密钥值不泄漏
  含 REALKEY 明文值: False
API 响应含 SECRET_KEY_X: False
```

### 8.3 开发中发现并修复的缺陷

首版 `_redact` 把 `key_status` 这个**键名**整体脱敏了（因为含 "key"），
导致 `{"p1": "set"}` 变成 `"<redacted>"` —— **诊断信息反而丢了**。

修复：增加白名单

```python
_NOT_SECRET_KEYS = ("key_status","has_key","key_present","key_source",
                    "key_required","keys_missing","missing_keys")
```

白名单内的键**递归处理但不整体替换** —— 值仍是状态标记，
而真正的密钥值（如 `.env` 内容）依旧被拦。

---

## 9. 测试结果

### 9.1 专项（40 项，新增）

```
.venv/bin/python -m pytest scripts/test_f1_factory_doctor.py -q
→ 40 passed
```

覆盖任务要求的 20 项场景，包括：
契约字段 / 摘要规则（6 项）/ 健康环境 / Root 四类故障 / 配置三类故障 /
数据四类故障 / **只读性 5 场景参数化** / 只读性自证 / 外部依赖 / 服务不启进程 /
Plugin-MCP 不启 Server / **脱敏 3 项** / 无副作用 / category 过滤 / 自身异常不吞。

### 9.2 全量

```
.venv/bin/python -m pytest scripts -q
→ 1273 passed / 0 failed
```

### 9.3 开发中触发的真实回归（已修）

首次全量出现 `1 failed`：

```
FAILED scripts/smoke_chain_links.py::test_classification_green
AssertionError: R20 清单不一致（1 项 ✗）
```

根因链条（守卫在正确履职）：

1. 我新建 `src/.../services/foundation/` 但**缺 `__init__.py`**
   → `R20: services/foundation: 有 1 个 .py 但缺 __init__.py（半成品目录 —— 伪包）`
2. 补 `__init__.py` 后 → `R20: services: 目录有但清单无 ['foundation']`
3. 按 SSoT 要求登记到 `docs/ssot/architecture.md` 服务域清单（11 → 12）
4. R20 / R23 全绿

**这不是放宽断言，是补全实现** —— 守卫发现得对，我按规范补齐了。

---

## 10. 修改文件清单

| 文件 | 性质 | 说明 |
|---|---|---|
| `src/ai_factory_os/services/foundation/diagnose.py` | **新增** | 诊断核心（~700 行） |
| `src/ai_factory_os/services/foundation/__init__.py` | **新增** | 包导出 + 边界说明 |
| `apps/cli/main.py` | 增量修改 | doctor 参数扩展 + 分派 + `_print_diagnose` |
| `apps/api/main.py` | 增量修改 | 新增 `GET /api/foundation/diagnose` |
| `docs/ssot/architecture.md` | 增量修改 | 服务域清单 11 → 12（登记 foundation） |
| `scripts/test_f1_factory_doctor.py` | **新增** | 40 项专项 |
| `docs/audit/AI_FACTORY_OS_FOUNDATION_F1_FACTORY_DOCTOR.md` | **新增** | 本报告 |

### 明确未改

- `apps/api/security.py` —— **未动**（GET 默认 `api:read` 已够用，Codex 负责）
- `cmd_provider_doctor` —— **未动**（`--provider-only` 仍走它，原行为完整保留）
- `_print_provider_setup` —— **未动**
- F-5 的 `scripts/install.sh` —— **未动**
- MCP Installer / Plugin Kernel / Startup / Repair / Uninstall —— **未碰**

---

## 11. 未完成项与风险

### 未完成（明确不做）

| 项 | 说明 |
|---|---|
| Repair | 任务禁止，未实现 |
| Reset | 任务禁止，未实现 |
| Uninstall | 任务禁止，未实现 |
| Startup 生命周期 | 任务禁止，未实现 |

### 风险

| # | 风险 | 等级 | 说明 |
|---|---|---|---|
| R1 | `F1-06-02` 进程扫描用 `/proc` 字符串匹配 | 低 | 可能漏报/误报非标准启动方式；已标注"不代表 Factory 进程" |
| R2 | `F1-04-04` JSON Store 只扫 4 个目录 | 低 | `org/`、`projects/` 等未扫（避免大范围 IO） |
| R3 | 外部依赖只检查"命令存在" | 低 | 不校验版本下限（Node/npm 版本矩阵未定义） |
| R4 | 诊断耗时随文件数增长 | 低 | JSON Store 扫描是 O(文件数)；当前量级无感 |
| R5 | API 路径 `/api/foundation/diagnose` 非 `/api/v1/` | 低 | 与 `protected_router` 其他路由一致，但与 `mcp` 系列不一致——历史约定不统一，非本轮引入 |

### UNVERIFIED

| 项 | 原因 |
|---|---|
| macOS / 非 WSL 环境 | 当前只有 Linux |
| 多 Uvicorn worker 下的并发诊断 | 未构造 |
| 超大 Root（数万文件）性能 | 未测 |

---

## 12. Git 与生产数据保护

### Git

```
HEAD 1b436056 未变 · branch main · stash 0
修改前: modified 268 / untracked 110
修改后: modified 268 / untracked 113
```

三个被改文件（`apps/cli/main.py`、`apps/api/main.py`、`docs/ssot/architecture.md`）
在本轮之前**已带其他 Agent 的未提交修改**，本轮均为**增量修改**，未覆盖原有内容。

未执行：commit / push / reset / clean / stash / checkout / restore / 批量格式化。

### 生产 `~/.factory`

| 项 | 值 |
|---|---|
| models.json SHA | `bb99897d` 未变 |
| providers.json SHA | `0208c5fe` 未变 |
| .env SHA | `122e1bb6` 未变 |
| factory.db | 未打开写模式；未产生 WAL/SHM |
| 生产环境执行诊断 | **未执行**（全部在隔离 Root） |

★ 本轮**从未**对生产 `~/.factory` 运行 `factory doctor` 或任何诊断。
所有验证均在 `~/.hermes/cache/scratch/f1*/` 下的隔离 Root 进行。

---

## 13. 逐条对照完成标准

| 条件 | 状态 |
|---|---|
| Doctor 真正覆盖 Factory 基础环境，而非只有 Provider | ✅ 7 类 21 项 |
| 检查项能发现真实故障 | ✅ 6 场景全部识别 |
| 正常和异常环境均有真实验证 | ✅ 健康 + 5 故障 |
| CLI 可用 | ✅ 人类可读 + JSON + 退出码 |
| API 按现有安全架构接入 | ✅ protected_router + api:read，未改 security.py |
| 只读契约经过验证 | ✅ 前后快照全等 + 自证项 |
| 敏感信息不会泄露 | ✅ 3 项脱敏测试 + 实测 |
| 没有修改生产数据 | ✅ 三个 SHA 未变 |
| 没有覆盖其他 Agent 的工作 | ✅ 全部增量修改 |

**全部满足 → ACCEPTED**

---

## 14. 结论

1. **Doctor 已是真正的系统诊断**：运行环境 / Root / 配置 / 数据 / 依赖 / 服务 / Plugin-MCP
2. **只读是可验证事实**：每场景前后快照全等，且有 F1-04-03 自证项
3. **CLI 与 API 用同一服务**：`services/foundation/diagnose.py::Doctor`，无第二套实现
4. **Diagnose ≠ Repair**：所有 `remediation` 只是文字建议，无任何自动修复
5. **向后兼容**：`--provider-only` 保留旧行为，原输出函数未改

**F-1 完成。停止，等待下一步安排。**
