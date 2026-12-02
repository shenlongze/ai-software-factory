# HISTORICAL AUDIT RECONCILIATION — 历史成果继承与对账

> 建立：2026-11-21 · 基线 `1b436056`
> 原则：**历史与实测冲突时两方并存**，不改写历史，不擅自裁决。

---

## 1. 继承来源清单

| # | 材料 | 位置 | 性质 | 可信度 |
|---|---|---|---|---|
| 1 | STEP10 冻结契约 | `docs/audit/product-system-baseline/STEP10_DOMAIN_FREEZE.md` | **现行最高约束**（D-1~D-10 人工批准 2026-09-02） | 高 |
| 2 | ADR-0039 | `docs/adr/0039-core-domain-contracts-and-ssot.md`（未跟踪） | **Proposed**，非批准架构 | 中 |
| 3 | 能力地图 | `docs/能力地图-做什么-查看什么-控制什么.md` | 用户视角实测 | 高 |
| 4 | 项目进度与交接 | `docs/项目进度与交接.md`（2026-10-13 快照） | 入口导航 | 中（已过期） |
| 5 | P0 产品可用性恢复 | `docs/audits/P0-PRODUCT-USABILITY-RECOVERY.md`（未跟踪） | A–F 验收 | 高（部分过期） |
| 6 | P0 Provider 一致性 | `docs/audits/P0-PROVIDER-CONSISTENCY-AND-REAL-LLM.md`（未跟踪） | Provider 链验收 | 高 |
| 7 | P-054 测试 | `scripts/test_p054_default_provider_ssot.py`（未跟踪） | 实施证据 | **实证（17 passed）** |
| 8 | 项目现状审计 | `/home/shenl/.hermes/cache/scratch/PROJECT-CURRENT-STATUS-AUDIT.md`（884 行，2026-11-20） | 最全面 | 高 |
| 9 | 16 域能力调查 | 会话 `local-1044493b…` | 领域盘点 | 中 |
| 10 | P-070/071/072 台账 | 同上会话 | 问题登记 | 中（**无仓库文件**） |

---

## 2. EVIDENCE NOT LOCATED（明确标记，不伪造）

| 项 | 搜索范围 | 结果 |
|---|---|---|
| **P-001 ~ P-069 总台账正文** | `docs/` 全量 md | 仅命中 1 处无关 `P-594`。**无权威文件** |
| **MU-CORE-04 Workforce 实施报告** | `docs/audit/` 261 份 md | **未定位到该编号文档** |
| **MU-CORE-05 Project SSOT 实施报告** | 同上 | **未定位** |
| Professional Role 实体 | `contracts/` `services/organization/` | 无实体；`ORG-04` 记 **UNKNOWN** |

> 这四项**不能因"找不到"就认定未完成**，也不能认定已完成。状态为 UNKNOWN/证据不足。

---

## 3. 冲突记录（两方并存，不裁决）

### 3.1 测试读数

| 来源 | 读数 |
|---|---|
| P0-Provider 报告（2026-11-20） | `3 failed / 84 passed`，verify `73/76` |
| P0-Usability 报告（2026-11-20） | `5 failed / 82 passed`（自述"与上轮一致"——**与上一行矛盾**） |
| 交接文档（2026-10-13） | `87 passed`（全绿） |
| **本轮实测（2026-11-21）** | **`5 failed / 125 passed`** |

**保留结论**：测试数在增长（125 > 87），但**门禁始终未全绿**。三份历史报告互相不一致，本轮实测为准，历史保留。

### 3.2 真实 LLM 可用性

| 来源 | 结论 |
|---|---|
| P0-Provider（2026-11-20） | **BLOCKED**——"环境中不存在任何 LLM 凭据（10 个变量全空）" |
| P0-Usability（2026-11-20） | **BLOCKED**——"8 个常见变量均为空" |
| **本轮实测（2026-11-21）** | **可用**——`ollama-local`（`qwen3.5:9b`）真实返回 `PONG`；`complete_text` 亦通；identity=`('qwen3.5:9b','ollama-local')` |

**保留结论**：历史 BLOCKED 是**当时环境事实**，已被后续配置改变（`providers.json` + `.env` 现存在）。**不得据此说历史报告错。**

### 3.3 生产数据规模

| 来源 | 读数 |
|---|---|
| 交接文档（2026-10-13） | 4 个项目 · 10 棵树 · 1093 叶（完成 96 = 8%）· 18,845 事件 |
| 现状审计（2026-11-20） | 2 个项目（repo 不存在）· 0 树 · 0 agent · 0 execution |
| **本轮实测** | 2 个项目（repo 仍不存在）· 0 树 · 0 叶 · 0 execution · 事件 288→346 |

**保留结论**：数据从"1093 叶"降到"0"，**原因未定位**（无删除记录）。标 **INCONCLUSIVE**，不推测。

### 3.4 事件数

| 来源 | 读数 |
|---|---|
| P0-Provider | `245 → 245`（自述"未污染"） |
| **本轮实测** | 起始 288 → 结束 346（**+58**） |

**原因**：ADR-0002 规定所有 CLI 行为发事件；本轮执行的 `status/provider list/doctor/dashboard` 等只读查询本身写事件。**这是系统设计行为**，新登记 `N-01`。

---

## 4. P 台账对账

| 编号 | 原始结论 | 本轮核实 | 状态 |
|---|---|---|---|
| P-054 | Provider 双源权威不明 | `fallback_chain[0]` 已为唯一权威（`control_plane.py:425`）；17 passed | **源码已实施**；正式安装验证未完成 |
| P-060 | 密钥解析两套 | 仍在（`resolve_api_key` / `streaming.load_env`） | OPEN |
| P-070 | `save_default/get_default` 遗留 | 仍在；零生产调用者 | OPEN（本轮不动） |
| P-071 | `enabled=False` 未尊重 | 仍在；`usability.py` 不存在 | OPEN（设计 READY） |
| P-072 | DISABLED 静默降级 | 仍在 | OPEN（同上） |

---

## 5. 重复问题映射（保留原编号，建立关联）

| 同一缺陷的不同视角 | 编号 |
|---|---|
| Provider Registry 多套 | 上手审计 C1（4 套）+ P-054 + P-071 |
| LLM 调用栈两条 | 上手审计 C2 + P-060 |
| 视图口径不一致 | 交接 E24 + 本轮 B4 的 5 个失败 + N-04 |
| 产物引用悬空 | E30 + 本轮 `file:///docs/ux_ui.json` 实测 |
| 架构串行放大 | **新发现**，未编号，归入 B1 剩余项 |

---

## 6. 本轮对历史结论的修正（附证据）

| 历史结论 | 本轮修正 | 证据 |
|---|---|---|
| "B1 可能是模型能力不足" | **不是**。是三处代码缺陷（超时不可配 / 不传导 / 兜底条件太窄） | 单节 64.6s 成功；修复后 product+ux_ui 均产出 |
| "chain 第⑤步整环失败" | 修复后**前两环通过**，第三环为性能结构问题 | `/tmp/b1-verify/chain.log` |
| "52 项能力" | **58 项** | 逐行加总（见 LEDGER §2） |
| "L0=1" | **L0=5** | `INS-04/EXE-05/VER-03/UI-04/CLI-03` |
