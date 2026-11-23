"""AI Factory OS — Foundation 领域服务。

本包承载**安装与基础生命周期**相关的只读诊断能力（F-1 Doctor）。

## 边界

只做 Diagnose（诊断），不含修复：

| 能力 | 状态 |
|---|---|
| Diagnose | ✅ 本包 `diagnose.py` |
| Repair | ❌ 未实现（必须独立命令 + 白名单 + 备份） |
| Reset | ❌ 未实现（删除数据，需强授权） |
| Uninstall | ❌ 未实现 |

★ Doctor 绝不能偷偷变成 Repair：所有检查函数都是只读的，
发现问题只返回 `remediation` 建议，由用户决定是否执行。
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
]
