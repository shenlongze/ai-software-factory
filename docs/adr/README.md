# docs/adr — 目录导流 (STEP11.3, 2026-09-02)

> 本目录大部分是**历史 ADR** (T4),不代表当前系统。
> **例外（现行）**：`0037-root-layout-decision.md`（2026-09-14 已接受 · 根布局定案）
> 与 `0038-api-layer-retirement.md`（2026-09-15 已接受 · API 层退役）—— 这两份**是当前裁决**，
> 引用时不要标 Historical。

## 当前系统 Truth
```
docs/ssot/architecture.md                     ← 架构 SSoT v0.3（2026-09-15, 状态: 生效）
docs/adr/0037-root-layout-decision.md         ← 根布局定案
docs/adr/0038-api-layer-retirement.md         ← API 层退役
docs/adr/0039-core-domain-contracts-and-ssot.md ← 核心领域契约与 SSOT 裁决（2026-11-21, 待审阅）
docs/00-index/CURRENT_SYSTEM_TRUTH.md
docs/audit/product-system-baseline/STEP10_DOMAIN_FREEZE.md
```

> ⚠️ **导航债（2026-09-15 实测）**：`docs/00-index/CURRENT_SYSTEM_TRUTH.md` 最后改动 09-02,
> 其"运行时 = console(Web/会话/编排) + org + exec"与"12 Domain"**已被 09-14/09-15 的架构改造
> 取代**（CLI 成为地基、API 层退役、域清单变更）。当前判断请以 `docs/ssot/architecture.md` 为准;
> 该文件待重写。
