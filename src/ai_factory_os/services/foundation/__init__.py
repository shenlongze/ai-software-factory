"""AI Factory OS — Foundation 领域服务。

本包承载**安装、基础生命周期与发布管理**能力。

## 能力矩阵

| 能力 | 阶段 | 模块 |
|---|---|---|
| Diagnose（诊断） | F-1 ✅ | `diagnose.py` |
| Repair（修复） | F-2 ✅ | `repair.py` |
| Uninstall（卸载） | F-3 ✅ | `uninstall.py` |
| Lifecycle（启停） | F-4 ✅ | `lifecycle.py` |
| Release（发布清单） | P1 / T-03 ✅ | `release.py` |

## 边界

★ Doctor 绝不能偷偷变成 Repair：所有检查函数都是只读的，
发现问题只返回 `remediation` 建议，由用户决定是否执行。

★ ReleaseService 只**读取与校验**：不下载、不安装、不验签（R2 未裁决）。
"""

from __future__ import annotations

from .diagnose import (
    FAIL,
    PASS,
    SKIPPED,
    UNKNOWN,
    WARN,
    DiagnosticResult,
    Doctor,
    exit_code,
    summarize,
)
from .release_manifest import (
    FetchResult,
    GitHubReleaseSource,
    LocalDirSource,
    ReleaseService,
    ReleaseSource,
    VerifyResult,
    find_artifact_path,
)

__all__ = [
    "FAIL",
    "PASS",
    "SKIPPED",
    "UNKNOWN",
    "WARN",
    "DiagnosticResult",
    "Doctor",
    "exit_code",
    "summarize",
    # ---- Foundation P1 / T-03: Release Manifest ----
    "FetchResult",
    "GitHubReleaseSource",
    "LocalDirSource",
    "ReleaseService",
    "ReleaseSource",
    "VerifyResult",
    "find_artifact_path",
]
