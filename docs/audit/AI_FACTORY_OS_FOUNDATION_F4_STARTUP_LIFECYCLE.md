# AI Factory OS — Foundation F-4 Startup Lifecycle

> 日期：2026-11-23 · 实施 + 真实进程验证
> 基线：HEAD `1b436056` · branch `main` · stash 0
> 范围：**仅 F-4**。未实现 Upgrade / Migration / Rollback / Reset。

---

## 结论：**ACCEPTED**

`factory start --serve --daemon` / `stop` / `restart` / `status --service`
构成完整服务生命周期。进程身份由 **(pid, starttime, root, port) 四元组**校验，
实测**不会误杀**外来进程、其他 Root 或 PID 重用。

全量 `1351 passed / 0 failed`。

---

## 1. 生命周期架构

```
┌─────────────────────────┐   ┌─────────────────────────┐
│  CLI (factory start/    │   │  API (POST /foundation/ │
│       stop/restart/     │   │       service/start|stop│
│       status --service) │   │       /restart)         │
└───────────┬─────────────┘   └───────────┬─────────────┘
            └──────────────┬──────────────┘
                           ▼
        ┌──────────────────────────────────────┐
        │  LifecycleService (唯一实现)          │
        │  start / stop / restart / status      │
        │  verify_identity / health / port      │
        └──────────────┬───────────────────────┘
                       ▼
        ┌──────────────────────────────────────┐
        │  <root>/ops/service/service.json     │
        │  <root>/ops/service/service.log      │
        └──────────────────────────────────────┘
```

**CLI 与 API 共用同一个 `LifecycleService`**，不存在第二套 PID/进程控制逻辑。

---

## 2. CLI / API 入口

### CLI

```bash
factory start --serve --daemon --port 8011   # 后台启动
factory status --service                     # 查状态（只读）
factory stop [--timeout 15]                  # 安全停止
factory restart [--port 8011]                # 安全重启
```

| 命令 | 退出码 |
|---|---|
| start | 0=OK/ALREADY_RUNNING，2=其他 |
| stop | 0=OK/ALREADY_STOPPED，2=其他 |
| restart | 0=成功，2=失败 |
| status --service | 0=RUNNING/STOPPED，1=其他 |

★ **保留原有前台 `factory start --serve`**（不加 `--daemon` 时行为完全不变）。

### API

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/api/foundation/service/status` | `service:read` |
| POST | `/api/foundation/service/start` | `service:manage` |
| POST | `/api/foundation/service/stop` | `service:manage` |
| POST | `/api/foundation/service/restart` | `service:manage` |

★ **`api:write` 不自动获得 `service:manage`** —— 已实测 403。

---

## 3. 状态机与状态转换

```
STOPPED ──start──► STARTING ──health ok──► RUNNING
                       │                     │
                       └──fail──► FAILED     ├──health fail──► UNHEALTHY
                                             └──stop──► STOPPING ──► STOPPED

UNKNOWN = 无法确认归属（PID 被重用 / 指向外来进程 / 状态文件损坏）
```

### 状态判定顺序（必须结合真实进程 + HTTP）

| 情形 | 判定 |
|---|---|
| 无状态文件 + 端口空闲 | `STOPPED` |
| 无状态文件 + 端口被占 | `UNKNOWN`（**不认领**为 Factory） |
| 有状态 + 进程不存在/僵尸 | `STOPPED`（`stale_state=True`） |
| 有状态 + **身份不符** | `UNKNOWN`（`owned=False`） |
| 身份正确 + health ok | `RUNNING` |
| 身份正确 + health 失败 | `UNHEALTHY` |

★ **绝不**只看 PID 文件、只看端口、只看 health 返回 200。

---

## 4. PID 和进程身份契约

这是本轮最重要的安全边界。**PID 文件不是身份的唯一依据。**

```python
@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    starttime: str   # /proc/<pid>/stat 第 22 字段 —— 防 PID 重用
    root: str        # 防跨 Root 误杀
    port: int
```

### 四重校验（`verify_identity`）

```python
state, starttime = /proc/<pid>/stat
1. 进程存在且非僵尸          （state 不 Z/X）
2. starttime 完全一致        （★ 防 PID 重用）
3. cmdline 含 "factory"      （★ 防别的程序占了这个 PID）
4. cmdline 含预期的 --root   （★ 防跨 Root 误杀）
```

**任一项不符 ⇒ 返回 False ⇒ 调用方拒绝操作，绝不 kill。**

### 实测证据

```
[1] PID 不存在         → status=STOPPED，stop=ALREADY_STOPPED
[2] PID=外来进程       → status=UNKNOWN, owned=False
                        stop=REFUSED（"命令行不含 factory"）
                        本进程存活=True  ✓
[3] starttime 不符     → verify=False（"进程已被重用"）
                        stop=REFUSED
                        本进程存活=True  ✓
[4] 端口被其他应用占用  → start=PORT_IN_USE
                        （拒绝启动，也不 kill 占用者）
```

---

## 5. Root 隔离机制

```
<root>/ops/service/service.json    ← 每个 Root 独立
<root>/ops/service/service.log
```

**不是全局固定路径**（如 `/var/run/factory.pid`），因此多 Root 天然隔离。

### 实测

```
Root A start → pid=558238 port=18911
Root B start → pid=558242 port=18912
两个 PID 不同: True
状态文件独立: A=<...>/rootA/ops/service/service.json
              B=<...>/rootB/ops/service/service.json

停 Root A → OK
Root A status: STOPPED
★ Root B status: RUNNING（不受影响）✓
Root B health: True
```

---

## 6. Start / Stop / Restart / Status 真实行为

### Start

```python
1. status() 已有健康服务？  → ALREADY_RUNNING
2. 端口被占用（非我们）？    → PORT_IN_USE（拒绝，不 kill）
3. uvicorn 可用？           → 否则 START_FAILED
4. Popen(start_new_session=True)  ← 独立会话，父进程退出不影响
5. 立刻读 /proc/<pid>/stat 记下 starttime  ← 防 PID 重用
6. 轮询 health（默认 20s）
7. 进程提前退出 / 超时 ⇒ _cleanup_failed() 杀掉**本次创建的**进程 + 清状态
```

### Stop

```python
1. 无状态        → ALREADY_STOPPED（幂等）
2. verify_identity 失败
   ├─ 进程不存在 → 清理残留状态，ALREADY_STOPPED
   └─ 身份不符   → REFUSED（绝不 kill）
3. SIGTERM → 等 15s
4. 超时后**再验一次身份**才 SIGKILL，并写 .osig 记录原因
5. 验证进程退出 + 端口释放
6. 清理本服务的 PID/状态文件
```

### Restart

```python
Stop → 检查 status==STOPPED 且端口已释放 → Start → 验证健康
Stop 失败 ⇒ 不继续 Start，如实报告
```

实测：

```
factory restart: OK  (RUNNING)
  PID 变了（旧进程已退出，非孤儿）
```

### Status

**只读**：不建目录、不启动服务、不改配置。实测：

```python
assert not svc.state_dir.exists()
svc.status()
assert not svc.state_dir.exists()   # ✓ 仍未创建
```

---

## 7. 权限与审计证据

### 权限分离（API 实测）

```
[1] reader 查询状态              → 200
[2] ★ api:write 启动             → 403   ← 不自动获得 service:manage
[3] 无 token                     → 401
[4] service:manage 启动          → 200 OK pid=558655
[5] 状态                         → RUNNING
[6] 停止                         → 200 OK
[7] 停止后状态                   → STOPPED
```

### 审计

- 生命周期操作经 `protected_router` 自动写入 HTTP 审计
- 强制终止（SIGKILL）会在 `<root>/ops/service/service.osig` 写一条记录
- 状态文件记录 `instance_id`、`started_at`，可追溯

---

## 8. 真实进程测试结果

全部使用**真实 Popen 进程 + 真实 uvicorn HTTP 服务**，非 Mock。

```
=== 场景 A：完整生命周期 ===
[1] 初始 status: STOPPED
[2] start: OK | RUNNING | pid=558114 | starttime=60379914
[3] status: RUNNING | health=True
[4] 重复 start: ALREADY_RUNNING（无新进程）
[6] stop: OK | forced=False | port_released=True
    进程存活: False
[7] 再次 stop: ALREADY_STOPPED
[8] 再次 status: STOPPED
```

```
=== 场景 B：重复启动 ===
重复 start → ALREADY_RUNNING，同一 PID，状态文件只有 1 个
```

```
=== 场景 C：多 Root 隔离 ===
见 §5
```

```
=== 场景 D：PID 安全 ===
见 §4
```

---

## 9. 多 Root 隔离证据

见 §5 实测输出。关键结论：
- 两 Root 的 PID / 端口 / 状态文件全独立
- 停 A 后 B 仍 `RUNNING` 且 `health=True`

---

## 10. PID 误判和误杀防护

| 防护 | 机制 | 实测 |
|---|---|---|
| PID 重用 | starttime 精确比对 | ✅ REFUSED，本进程存活 |
| 外来进程 | cmdline 必须含 `factory` | ✅ REFUSED，本进程存活 |
| 跨 Root | cmdline 必须含预期 `--root` | ✅ 校验失败 |
| 端口被占 | 不认领、不 kill | ✅ PORT_IN_USE |
| 残留 PID 文件 | 进程不存在 → 清理状态，不 kill | ✅ ALREADY_STOPPED |
| SIGKILL 前的最后确认 | 超时后**再验一次身份** | ✅ 代码路径 |
| 无 `pkill` | 全程只用 `os.kill(具体pid)` | ✅ |

---

## 11. 孤儿进程检查

| 场景 | 结果 |
|---|---|
| 正常 stop | 进程真正退出（`is_process_alive=False`） |
| 启动失败 | `_cleanup_failed()` 清理本次进程 + 清状态 |
| 启动超时 | 同上，端口不残留 |
| restart | 旧 PID 已死，新 PID 不同 |
| 重复 start | 不产生第二个进程 |

测试 fixture 的 teardown 也只调用受保护的 `stop()`，**不对裸 PID 动手**。

---

## 12. 测试结果

### 12.1 专项（20 项）

```
.venv/bin/python -m pytest scripts/test_f4_startup_lifecycle.py -q
→ 20 passed in 9.14s
```

覆盖：完整生命周期 / 幂等 / 重启 / **stale PID** / **外来进程拒绝** /
**PID 重用检测** / **跨 Root 拒绝** / 端口占用 / **仅端口不算运行** /
多 Root 隔离 / 状态文件位置 / 启动失败清理 / 超时清理 /
从未启动时 stop / 无孤儿 / CLI 三个入口 + 跨进程闭环 / status 只读。

### 12.2 开发中发现的真实缺陷（重要）

首轮测试卡在第 8 个用例，进程被 `SIGKILL`（exit 137）。

根因在**测试 fixture 的 teardown**：

```python
st = s._load_state()
if st and st.pid and is_process_alive(st.pid):
    os.kill(st.pid, 9)      # ← 无身份校验！
```

而 `test_pid_reuse_detected_by_starttime` 故意把 **pytest 自己的 PID**
写进状态文件模拟 PID 重用 —— teardown 无差别 kill 就把测试进程自己杀了。

**修复**：teardown 只调用受 `verify_identity` 保护的 `stop()`。

★ 这个缺陷恰好印证了本任务的核心要求：**「不得根据 PID 直接 kill」**。
连测试代码都不能对裸 PID 下手。

### 12.3 全量

```
.venv/bin/python -m pytest scripts -q
→ 1351 passed / 0 failed
```

---

## 13. 修改文件清单

| 文件 | 性质 |
|---|---|
| `src/ai_factory_os/services/foundation/lifecycle.py` | **新增**（~560 行） |
| `apps/cli/main.py` | 增量：`start --daemon` + `stop` + `restart` + `status --service` + 渲染 |
| `apps/cli/registry.py` | 增量：两张表登记 `stop` / `restart` |
| `apps/api/main.py` | 增量：4 个路由 |
| `apps/api/security.py` | **最小增量**：2 常量 + 8 行规则 |
| `scripts/test_f4_startup_lifecycle.py` | **新增**（20 项） |
| `docs/audit/AI_FACTORY_OS_FOUNDATION_F4_STARTUP_LIFECYCLE.md` | **新增** |

### 未改

- F-1 `diagnose.py` / F-2 `repair.py` / F-3 `uninstall.py` —— **未动**
- 原有前台 `factory start --serve`（无 `--daemon`）—— **行为不变**
- MCP Installer / Plugin Kernel —— 未碰

---

## 14. 已知限制

| # | 限制 | 说明 |
|---|---|---|
| L1 | 单进程服务（`workers=1`） | 与 `MCPSessionManager` 的部署边界一致；多 worker 未支持 |
| L2 | 无跨机器/跨容器管理 | 仅本机 `/proc` |
| L3 | 无自动重启（supervisor） | 进程崩溃后需手动 `start`；不做看门狗（属 F-4 之后的增强） |
| L4 | 窗口期内 PID 可能被复用 | `verify_identity` 已覆盖，但"校验通过后被复用"的极端竞态无法完全消除（OS 层面限制） |
| L5 | 服务日志无轮转 | `<root>/ops/service/service.log` 持续追加 |

### 明确不做

Upgrade / Migration / Rollback / Reset / Uninstall 用户数据 / MCP 子进程管理。

---

## 15. Git 与生产数据保护

### Git

```
HEAD 1b436056 未变 · branch main · stash 0
```

三个改动的 app 文件本轮前已有他人未提交修改，全部**增量修改**。

★ `apps/api/security.py` 仍是 **Git 未跟踪文件**（`??`）—— 本轮继续最小增量
（2 常量 + 8 行），改动在工作区但不随仓库提交，需与其他 Agent 交付一并处理。

### 生产数据

| 项 | 值 |
|---|---|
| models.json / providers.json / .env SHA | `bb99897d` / `0208c5fe` / `122e1bb6` 未变 |
| 生产服务 | **未启动、未停止** |
| 生产 PID 文件 | 未创建、未删除 |

★ 所有测试使用 `~/.hermes/cache/scratch/f4/` 的隔离 Root + 18900-19300 段端口。

---

## 16. 逐条对照完成标准

| 条件 | 状态 |
|---|---|
| Start/Stop/Restart/Status 均有真实实现 | ✅ |
| PID 文件不作为唯一身份依据 | ✅ 四元组校验 |
| 不误杀其他应用或其他 Root 的进程 | ✅ 实测 REFUSED，进程存活 |
| 重复操作幂等 | ✅ ALREADY_RUNNING / ALREADY_STOPPED |
| 多 Root 隔离有效 | ✅ 实测停 A 不影响 B |
| 失败路径不留孤儿进程 | ✅ 启动失败/超时均清理 |
| CLI 和 API 共用统一生命周期服务 | ✅ 同一个 `LifecycleService` |
| 权限与审计有效 | ✅ service:read / service:manage 分离 |
| Status 真正只读 | ✅ 不建目录、不改文件 |
| 真实隔离环境完整生命周期通过 | ✅ 真实进程 + 真实 HTTP |
| 全量测试无本轮引入的失败 | ✅ 1351 passed |
| 生产数据未改变 | ✅ 三个 SHA 未变 |

**全部满足 → ACCEPTED**

---

## 17. Foundation P0 状态

| 任务 | 结论 |
|---|---|
| F-5 版本事实源统一 | **ACCEPTED** |
| F-1 Factory Doctor | **ACCEPTED** |
| F-2 Factory Repair | **ACCEPTED** |
| F-3 Factory Uninstall | **ACCEPTED** |
| F-4 Startup Lifecycle | **ACCEPTED**（本轮） |

### 已完成能力

- 版本单一事实源、只读系统诊断（21 项）、确定性修复（1 个 Action）、
  安全卸载（RECORD 归属）、服务生命周期（start/stop/restart/status）

### 未完成（明确不做）

- Upgrade / Migration / Rollback / Reset
- 数据备份与恢复
- MCP Server 进程管理
- 服务自动重启（看门狗）

**F-4 完成，Foundation P0 全部收口。停止，等待下一步安排。**
