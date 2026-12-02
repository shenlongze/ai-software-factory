

# ── 原 factory-core/agents/__init__.py（刀39 迁入）──
"""agents — Agent + Skill Registry (Phase 3B: 身份管理 + 能力目录 + JSON 持久化 + Event 集成)。

对外出口 (phase3b-status.md): Agent / AgentStatus / Skill / AgentRegistry / SkillRegistry /
AgentStore / SkillStore + 内置技能目录 (BUILTIN_SKILLS)。
"""

from .registry import (
    AgentExistsError,
    AgentNotFoundError,
    AgentRegistry,
    AgentRegistryError,
    SkillExistsError,
    SkillNotFoundError,
    SkillRegistry,
    SkillRegistryError,
)
from .skills import BUILTIN_SKILLS, builtin_skill, builtin_skill_ids
from .store import AgentStore, CorruptStoreError, RegistryStoreError, SkillStore
from .types import Agent, AgentStatus, Skill

__all__ = [
    "BUILTIN_SKILLS",
    "Agent",
    "AgentExistsError",
    "AgentNotFoundError",
    "AgentRegistry",
    "AgentRegistryError",
    "AgentStatus",
    "AgentStore",
    "CorruptStoreError",
    "RegistryStoreError",
    "Skill",
    "SkillExistsError",
    "SkillNotFoundError",
    "SkillRegistry",
    "SkillRegistryError",
    "SkillStore",
    "builtin_skill",
    "builtin_skill_ids",
]
