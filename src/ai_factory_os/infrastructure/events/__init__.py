

# ── 原 factory-core/events/__init__.py（刀37 迁入）──
"""events — Event Logger (Observation Layer)。

对外出口 (phase1-plan §2): EventLogger / Event / EventType / EventStore / compute_metrics。
其余模块 (task/agent/skill/workflow...) 留空占位, Phase 3 再填充。
"""

from .logger import EventLogger
from .metrics import (
    AgentMetrics,
    Metrics,
    compute_metrics,
    metrics_by_agent,
    metrics_by_day,
    metrics_by_session,
)
from .store import EventStore
from .types import Event, EventType

__all__ = [
    "AgentMetrics",
    "Event",
    "EventLogger",
    "EventStore",
    "EventType",
    "Metrics",
    "compute_metrics",
    "metrics_by_agent",
    "metrics_by_day",
    "metrics_by_session",
]
