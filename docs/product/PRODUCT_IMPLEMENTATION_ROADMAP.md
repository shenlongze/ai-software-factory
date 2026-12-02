# PRODUCT IMPLEMENTATION ROADMAP — 产品实施路线

> 建立：2026-11-21 · 基线 `1b436056`
> 原则：**按关键路径推进，不平行堆未完成模块**。每一步必须有"用户可见结果 + 可验证证据"。

---

## 1. 主链现状（一句话）

```
环境/安装 ✔ → 组织 ✔(部分) → 对话 ✔(真 LLM) → PRD ✔ → 分析产物 ◐(2/3)
          → 任务拆解 ✘(B1) → 派工 ◐ → 执行 ✘(B2) → 验证 ◐ → 产物 ◐ → 审批 ✔
          → 发布 ✘(无入口) → 观测 ✔
```

图例：✔ 可用 · ◐ 部分 · ✘ 阻断

**断点定位**：在"分析产物第③环（架构设计）"与"任务拆解"之间。

---

## 2. 已完成的实施（本轮）

### 2.1 B1 根因修复 — 请求超时不可配置

| 项 | 内容 |
|---|---|
| 用户可见变化 | 慢模型/大请求不再必然超时失败；provider 可配置 `timeout_s` |
| 入口 | `providers.json` → `providers.<id>.metadata.timeout_s` |
| 修改文件 | `control_plane.py`（+`timeout_s` 字段）· `kernel/cli.py`（传导）· `uxui.py`（`_is_timeout` 兜底） |
| 测试 | `scripts/test_b1_chain_step5_timeout.py` **9 passed** |
| 隔离 E2E | `/tmp/b1-verify`（独立 DB/会话/事件/catalog）chain 第⑤步 **product ✔ + ux_ui ✔** |
| 回归 | `test_p054` + `test_provider_extra_body` **35 passed** |

**为什么先做这个**：它是 B1 的**第一个真缺陷**（不是模型能力），且改动小、回归面窄、**直接解锁第⑤步前两环**（已实测）。

### 2.2 `--root` 假隔离修复（严重）

`_provider_registry()` 曾无参构造 `LLMControlPlane()` ⇒ 永远读 `~/.factory`。9 个调用点已全部传导 root。
测试：`scripts/test_root_isolation_provider.py` **5 passed**。

### 2.3 架构分节并发（B1 性能）

7 节从**串行**改为**并发**（默认 4，`FACTORY_ARCH_SECTION_CONCURRENCY` 可覆盖，=1 退回串行）。

| 实测（假 provider 固定延迟） | 结果 |
|---|---|
| 并发度 1 | 2.70s，峰值并发 1，调用 9 次 |
| 并发度 4 | **0.91s**，峰值并发 4，调用 9 次 |
| 提速 | **3.0×**（调用次数不变） |

按生产单节 65s 推算：1000–1600s → 约 **350–550s**。
测试：`scripts/test_b1_architect_concurrency.py` **7 passed**（含结果顺序、失败语义、重试次数不变）。

---

## 3. 下一项实际工作（唯一推荐）

> **2026-11-21 第四轮收尾**：
> - **Markdown 链接检查器**已实现并接入（VER-07），外部 URL 与本地分离、代码块内链接忽略。
> - **前端 syntax 判定收紧**：有 build/test 兜底才记 skipped，否则 unsupported（不假设通过）。
> - **生产项目承载能力调查完成**（只读）：机制齐备，缺仓库实体与数据。
> - 测试 **283 passed / 0 failed**（246 → 283，新增 37 项）。
>
> **六层事实状态**（本轮必须分清）：
> | 层 | 状态 |
> |---|---|
> | 代码已实现 | ✅ markdown_links / check_policy 收紧 / verification_service 四态聚合 |
> | 隔离环境已验证 | ✅ 文档项目 auto→文件+链接真检查；坏链接→FAIL 逐条可追溯 |
> | 安装版已验证 | ✅ wheel 装 factory-venv 后 `verification plan`/`create` 均正常 |
> | 生产环境已注册 | ✅ Runtime hermes-runtime（第三轮）|
> | 生产环境已执行 | ❌ **未执行**（未授权）|
> | 生产 Verification 已验证 | ❌ **未执行**（生产无任务树/无执行记录）|
>
> **本轮结束问题：生产环境是否已具备接入真实项目、建树、准备执行的完整条件？**
> **机制：是。数据：否。** 唯一实质阻断是 `demo_repo` 为空目录且非 git 仓库（B3-断点1）；
> 其余（Company 无名称、项目未归属、无任务树）均可由正式入口修复，但属写生产数据，需授权。
>
> **三层事实必须分清**（不许混说）：
> | 层 | 状态 |
> |---|---|
> | 隔离环境已验证执行 | ✅ EXR-001 SUCCESS（真实产物 + git `a09d410`） |
> | 生产 Runtime 已注册 | ✅ smoke SUCCESS |
> | 生产 Runtime 已执行任务 | ❌ **未执行**（本轮未获授权） |
> | Verification 已真实验证 | ✅ 隔离 root 落 ver-* + EVD-*，HTTP 正反例全过 |
>
> **下一个断点**：生产项目库仍是空壳（B3），生产任务执行需单独授权；
> 以及 markdown 链接检查器缺失、前端语言无独立 syntax 检查器。
> 这几项都要写生产数据或新增检查器 ⇒ 需项目所有者裁决。

### 3.0b 本轮（第三轮）新增与修复

| 项 | 结果 | 证据 |
|---|---|---|
| 生产 Runtime 注册 | ✅ | `~/.factory/runtimes/runtimes.json` 仅 1 条；Provider SHA 未变 |
| Runtime 三段验证 | ✅ | list(1) → resolve→`hermes-runtime` → test SUCCESS |
| HTTP 严格判定 | ✅ 修复 | `_extract_http_code`/`_http_verdict`；500(含假200)→FAIL 实测 |
| 确定性检查集 | ✅ 新增 | `check_policy` v1.0.0；Py auto→syntax+pytest PASS；TS→INCONCLUSIVE |
| 执行前可查 | ✅ | `verification plan` / `GET /api/verifications/plan` |
| 策略可追溯 | ✅ | `detail.policy`；`GET /api/verifications/policy` |
| 安装版 | ✅ 已更新 | wheel 含 check_policy + 新 verification_service |
| 测试 | ✅ | 246 passed / 0 failed |

### 3.0 本轮新增能力（2026-11-21）

| 项 | 结果 | 证据 |
|---|---|---|
| Runtime 注册 + 真实执行 | ✅ | EXR-001 SUCCESS；产物 npm install 54 包 / build exit 0 / `GET /health`→200 / git `a09d410` |
| 执行体工作目录 | ✅ 修复 | 原来 `subprocess` 不传 `cwd` ⇒ 产物落到仓库外 |
| 裁定 → 状态 | ✅ 修复 | `_verdict_of` 读不到对象形态；needs_decision 曾被记成"完成" |
| Verification 正式写入 | ✅ 新增 | `verification_service.create_verification`；CLI + API 共用；真实检查落 ver-*/EVD-* |
| completed ≠ verified | ✅ 分开 | `factory verification trace` 只读投影，不改 Task 节点（STEP10 §16） |
| 安装版 | ✅ 已更新 | wheel 1.3.50 装入 factory-venv；配置 SHA256 三项不变 |
| 测试 | ✅ | 208 passed / 0 failed（原 184 + 新增 24） |

### 3.1 架构环串行放大 —— 已修（分节并发，实测 3.0×）

~~问题：7 节串行，15–25 次 × 65 s ≈ 1000–1600 s~~

**已实施**：`architect._gen_sections_individually` 改为线程池并发（默认 4）。
实测：串行 2.70 s → 并发 0.91 s，调用次数不变（9 次）。
可用 `FACTORY_ARCH_SECTION_CONCURRENCY` 调整；=1 退回原串行。

### 3.2 下一步：换一个能稳定输出长 JSON 的模型

**为什么**：代码侧已无阻断。`b1-v1`~`v5` 五次 E2E 证明耗时与失败**全部来自模型**：
- 截断：`database_design` / `system_architecture` 第 1 次输出被切
- 契约缺失：`task_breakdown` 项缺 `_TASK_KEYS` 字段 ⇒ 整环 invalid

**验收标准**（换模型后一次跑通即算通过）：
- `factory chain "…" --project P` 退出码 0，无 `⚠ 架构分节 … 失败`
- `factory tasktree show <PLAN>` 列出 **≥ 5 个叶**（出处门修复后应恢复 8 叶）
- `factory tasktree todo <PLAN>` 可读

**不要做**：不要在契约校验里"补默认字段"绕过 —— 那等于替模型编内容，违反项目铁律。
缺字段就该重试或失败，这正是当前行为。

---

## 4. 之后的关键路径（按依赖顺序，不并行）

| 序 | 工作 | 依赖 | 解锁 |
|---|---|---|---|
| 4.1 | 注册 Runtime（B2） | B1 出树 | `run --plan` 可跑 |
| 4.2 | `run --plan` 首叶真执行 | 4.1 | B3 有数据 |
| 4.3 | 产物 ref 落地（E30） | 4.2 有产物 | ART-02 L1→L3 |
| 4.4 | 端到端可玩性验收（E33） | 4.2 | VER-03 L0→L2 |
| 4.5 | 视图口径归一（B4 / N-04） | 独立 | 5 个 pytest 转绿 |
| 4.6 | P-071/072 统一校验 | 独立 | MP-05 L1→L2 |
| 4.7 | Release CLI 入口（N-03） | 独立 | REL-01 L1→L3 |

**4.5 与 4.6 可与主线并行的理由**：它们不依赖 B1/B2，且**回归面已明确**（B4 只有 5 个断言；P-071/072 设计已 READY）。

---

## 5. 明确不做（本轮）

- 不重写 ADR / STEP10 冻结契约
- 不做大规模重构（R3 断环 62 边、R11 五件套 86 处）
- 不实现真并行执行（EXE-05，STEP10 明确未实现）
- 不构建 Desktop（B6，需前端产物）
- 不删除 `ProviderStore.save_default/get_default`（P-070 单独立项）
- 不合并 `PROVIDER_DEFAULTS["ollama"]` 与 `api_key_optional`（B3 裁决：DEFERRED）

---

## 6. 每轮工作的固定动作

1. 选一个**用户可见**能力
2. 确认唯一事实权威与真实调用链
3. 写完成标准
4. 最小改动实施
5. 补/改测试
6. 跑专项 + 回归
7. **隔离环境**（`--root`）端到端验证
8. 查持久化结果/事件/产物
9. 更新 `PRODUCT_CAPABILITY_LEDGER.md` + `PRODUCT_BLOCKERS.md`
10. 进入下一项

> 隔离铁律：只用 `factory --root <tmp>`。**`HOME=/tmp` 不足以隔离**（实测 DB/会话/事件仍读 HOME）；且 `factory` 只读命令也会写审计事件（ADR-0002）。

---

## 阶段：Model Capability Verification v1（2026-11-21 完成）

| 步骤 | 状态 |
|---|---|
| 查现有 Store / 测试入口 / 关联方式 | ✓ |
| 判定域边界与唯一事实权威 | ✓ 复用 ver-*/EVD-*，未新建 Store |
| 统一服务 `capability_verification.py` | ✓ |
| CLI + API 共用 | ✓ |
| chat / streaming / tool_calling 真实打通 | ✓ 隔离 root + 安装版均 PASS |
| 失败留证 | ✓ 实测 2 次中途失败均落了 ver-* + EVD-* |
| 绑定 provider/model/capability/版本/指纹 | ✓ |
| 过期处理 | ✓ 改配置 ⇒ PASS 降回 UNKNOWN（已实测） |
| 隔离 root 真实调用 | ✓ |
| 安装版更新与验证 | ✓ |
| 三项文档更新 | ✓ |

**下一步（按价值排序）**

1. **生产首个能力验证**（一条命令，但需写生产记录的授权）—— 让生产 `verified` 层不再是 UNKNOWN。
2. **接入 `/v1/models` 发现**（N-14）—— 补 `discovered` 层，验证本地声明与 provider 真实清单是否一致。
3. **结构化输出能力验证**（N-15）—— 覆盖依赖 JSON Schema 的内部场景。
4. **验证结果接入 `model test`** —— `model test` 成功时应自动落一条 verification，避免两套口径。

---

## 阶段：Capability Verification v1.1（2026-11-21 完成）

| 步骤 | 状态 |
|---|---|
| 生产首个能力验证（N-16） | ✓ 6 条有效记录，SHA 未变 |
| Structured Output（N-15） | ✓ 三能力严格分离 + 独立 Schema 校验器 |
| model test / verify 边界 | ✓ 明确分工，test 不落记录 |
| 全量测试 | ✓ 444 passed / 0 failed |
| 安装版更新 | ✓ wheel 1,735,310，隔离 root 真实验证通过 |
| 三项文档 | ✓ |

**实测关键结论**

- DeepSeek **无 json_schema**（400 unavailable）；json_object 需 prompt 含 "json"。
- 套件升版会让旧验证记录过期 —— 本轮生产 3 条 v1.0.0 记录已正确标记过期，
  随后用 v1.1.0 重验得到 6 条有效记录。**这证明过期机制真的在工作**。

**下一步（按价值排序）**

1. **授权补登记 `deepseek-flash` 到生产 models.json**（N-16/N-18）——
   否则 `model capabilities` 在生产永远报"模型不存在"，验证记录存在却查不到。
2. **`/v1/models` 发现**（N-14，仍挂起）—— 补 discovered 层。
3. **结构化输出降级方案**（N-17）—— 既然 DeepSeek 无 json_schema，
   需明确内部 Agent/Skill 走 "prompt + 事后 Schema 校验" 的 fallback 策略，并落证。

---

## 阶段：Model Registry 一致性（N-16 / N-18，2026-11-21 代码完成 / 生产待授权）

| 步骤 | 状态 |
|---|---|
| 调用链调查（7 个读取者，代码证据） | ✓ |
| SSOT 裁决（未改变既有裁决） | ✓ |
| 修复 register 覆盖语义 | ✓ |
| 修复 CLI 空列表传参 | ✓ |
| consistency 双向缺口 | ✓ |
| 禁止静默改挂 Provider | ✓ |
| 隔离验证（20 项） | ✓ |
| 安装版更新 | ✓ wheel 1,736,560 |
| 生产修复 | **未执行**（本轮禁止） |

### 生产迁移步骤（待授权后执行）

1. 备份：`cp ~/.factory/models.json ~/.factory/models.json.bak-$(date +%Y%m%d)`
2. 记录修复前 SHA（当前 `9e42058d...0e320`）
3. 一条命令：
   ```
   factory model register deepseek-flash --provider deepseek \
     --capabilities chat,code,reasoning,tool_use --context-window 1048576
   ```
4. 验证：
   ```
   factory model capabilities deepseek-flash          # 应显示历史 verified
   factory model verifications --provider deepseek --model deepseek-flash
   ```
5. **不回滚需求**：注册是纯新增，不影响调用。若必须回滚，用备份文件还原。

**影响范围**：只新增 `models.json` 一个条目。不碰 providers.json / catalog.json / .env，
不碰 Verification / Evidence，不改 Provider 配置。

### 剩余（下一阶段）

1. `qwen3.5:9b`（ollama-local）同样缺元数据 —— 同步授权即可一并解决。
2. 5 个 orphan 模型：要么加进 providers.json.models 启用，要么删掉。
   这涉及运行时行为变更，需产品裁决。
3. `/v1/models` 发现（N-14，仍挂起）。

---

## 阶段：Provider Model Discovery v1（N-14，2026-11-22 完成）

| 步骤 | 状态 |
|---|---|
| 现有组件调查（HTTP/凭据/存储/事件） | ✓ 复用 4 处，无重复建设 |
| Discovery 契约 + 错误矩阵（12 类） | ✓ |
| Store 裁决（观测文件，非 SSOT） | ✓ |
| CLI（discover / discovery list / discovery latest） | ✓ |
| API（3 条路由，与 CLI 同服务） | ✓ |
| 隔离测试（Mock HTTP Server，30 项） | ✓ |
| 安装版验证 | ✓ wheel 1,745,266 |
| 生产执行发现 | **未执行**（本轮禁止写 ~/.factory） |

**下一步**

1. 授权后在生产跑一次 `factory model discover --provider deepseek`（只写观察日志，
   不改任何配置），把 discovered 层补上 —— 这会让四态第一次在生产同时可见。
2. `qwen3.5:9b` 注册（待授权）。
3. 3 个孤儿模型（deepseek-chat / deepseek-reasoner / deepseek-v4-flash）：
   已确认 Provider 不提供，产品上可考虑保留（若未来 Provider 加回）或清理。

---

## 阶段：Routing P0（2026-11-22 完成）

| 项 | 状态 |
|---|---|
| N-20 声明校验（suggest + 显式） | ✓ |
| P-069 root 传递 + 去 anthropic 兜底 | ✓ |
| P-071 展示层四字段 | ✓ |
| 专项 27 / 回归 / 全量 540 | ✓ 0 failed |
| 安装版验证 | ✓ wheel 1,748,248 |
| 生产 SHA | ✓ 未变 |

**下一步唯一推荐**：修 R-01（Router 选的 model 未被执行侧采用）。
这是当前唯一会让"路由结论"和"真实调用"不一致的缺口，
且与 P-056 两条调用栈同源，需要先裁决"哪条栈是权威"。

---

## 阶段：R-01 统一路由决策（2026-11-22 完成）

| 步骤 | 状态 |
|---|---|
| Step 1 扩展 RouteDecision（保持纯 dataclass） | ✓ |
| Step 2 收敛 LLMRouter / select_decision 为一套逻辑 | ✓ |
| Step 3 接入 exec run / stream_chat / complete_text | ✓ |
| Step 4 Hermes 子进程注入（`-m` / `--provider` 正式 flag） | ✓ |
| Step 5 执行前校验 + decision_id 关联 | ✓ |
| Step 6 请求捕获证明实际 model | ✓ HTTP 体 {"model":"m-second"} |
| 专项 26 / 全量 566 | ✓ 0 failed |
| 安装版 | ✓ wheel 1,753,572 |

**遗留（明确不属本轮）**
- 执行期自动重试（Retry Policy）——独立立项
- R-02 空 fallback_chain 语义 —— 暂缓
- P-055 / P-068 —— `gateway.complete()` 仍无 extra_body（与 P-056 两栈收敛是**两件事**）

---

## 阶段：R-01 六层统一路由（2026-11-22 完成）

专项 `test_r01_six_layer_routing.py` **35 passed**；全量 **601 passed / 0 failed**；
Ruff 对本轮改动文件清零；wheel 1,759,192；安装版六层 + 端到端一致已验证。

遗留：执行期自动重试（独立立项）、R-02 空 chain、P-055/P-068（gateway extra_body）、P-056（两栈收敛）。
