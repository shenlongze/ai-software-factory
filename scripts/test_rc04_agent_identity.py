"""RC-04: Agent Identity projection must read the real Agent Registry."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.plugins.agents.registry import AgentRegistry
from ai_factory_os.plugins.agents.store import AgentStore, CorruptStoreError
from ai_factory_os.plugins.agents.types import Agent
from ai_factory_os.services.organization import identity


def _register(root: Path, agent_id: str, name: str, role: str = "developer") -> Agent:
    registry = AgentRegistry(AgentStore(root / "agents"))
    agent, _ = registry.register(Agent(id=agent_id, name=name, role=role))
    return agent


def _identities_file(root: Path) -> Path:
    return root / "identity" / "identities.json"


def test_registry_uses_authoritative_agent_module() -> None:
    assert identity.AgentRegistry is AgentRegistry
    assert identity.AgentRegistry.__module__ == "ai_factory_os.plugins.agents.registry"


def test_projects_real_agent_name_and_stable_identity(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _register(root, "A-001", "Alice Agent")

    first = identity.project_agent(root, "A-001")
    second = identity.project_agent(root, "A-001")

    assert first["identity_type"] == "agent"
    assert first["profile_ref"] == "agent:A-001"
    assert first["display_name"] == "Alice Agent"
    assert first["identity_id"] == second["identity_id"]
    assert identity.get_identity(root, first["identity_id"]) == first
    assert len(identity.list_identities(root, identity_type="agent")) == 1


def test_agent_id_and_display_name_resolve_to_same_identity(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _register(root, "A-002", "Bob Agent")
    rec = identity.project_agent(root, "A-002")

    assert identity.resolve_actor_identity(root, "A-002") == rec["identity_id"]
    assert identity.resolve_actor_identity(root, "Bob Agent") == rec["identity_id"]


def test_missing_registry_falls_back_to_agent_id(tmp_path: Path) -> None:
    root = tmp_path / "root"

    rec = identity.project_agent(root, "A-404")

    assert rec["profile_ref"] == "agent:A-404"
    assert rec["display_name"] == "A-404"
    assert _identities_file(root).is_file()


def test_missing_agent_record_falls_back_without_mutating_agent_store(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _register(root, "A-001", "Alice Agent")
    before = (root / "agents" / "agents.json").read_bytes()

    rec = identity.project_agent(root, "A-999")

    assert rec["display_name"] == "A-999"
    assert (root / "agents" / "agents.json").read_bytes() == before


def test_explicit_display_name_overrides_registry_name(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _register(root, "A-003", "Registry Name")

    rec = identity.project_agent(root, "A-003", display_name="Presentation Name")

    assert rec["display_name"] == "Presentation Name"


def test_corrupt_registry_raises_and_does_not_create_identity(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "agents").mkdir(parents=True)
    (root / "agents" / "agents.json").write_text("{not-json", encoding="utf-8")

    with pytest.raises(CorruptStoreError):
        identity.project_agent(root, "A-005")

    assert not _identities_file(root).exists()


def test_registry_import_failure_is_not_swallowed(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "root"

    def broken_registry(*args, **kwargs):
        raise ImportError("simulated registry import failure")

    monkeypatch.setattr(identity, "AgentRegistry", broken_registry)

    with pytest.raises(ImportError, match="simulated registry import failure"):
        identity.project_agent(root, "A-006")

    assert not _identities_file(root).exists()


def test_custom_agents_file_path_is_supported(tmp_path: Path) -> None:
    root = tmp_path / "root"
    custom = tmp_path / "custom" / "agents"
    AgentRegistry(AgentStore(custom)).register(
        Agent(id="A-007", name="Custom File Agent", role="tester")
    )

    rec = identity.project_agent(root, "A-007", agents_file=custom / "agents.json")

    assert rec["display_name"] == "Custom File Agent"


def test_blank_agents_file_uses_default_root_store(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _register(root, "A-010", "Default Store Agent")

    rec = identity.project_agent(root, "A-010", agents_file="")

    assert rec["display_name"] == "Default Store Agent"


def test_existing_agent_store_instance_is_read_only(tmp_path: Path) -> None:
    root = tmp_path / "root"
    store = AgentStore(root / "agents")
    AgentRegistry(store).register(Agent(id="A-008", name="Store Agent", role="pm"))
    before = store.path.read_bytes()

    rec = identity.project_agent(root, "A-008", agents_file=store)

    assert rec["display_name"] == "Store Agent"
    assert store.path.read_bytes() == before


def test_blank_agent_id_is_rejected_without_persistence(tmp_path: Path) -> None:
    root = tmp_path / "root"

    with pytest.raises(ValueError, match="agent_id"):
        identity.project_agent(root, "   ")

    assert not _identities_file(root).exists()


def test_non_agents_json_file_name_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    wrong = tmp_path / "store" / "other.json"
    wrong.parent.mkdir(parents=True)
    wrong.write_text(json.dumps({"A-1": {}}), encoding="utf-8")

    with pytest.raises(ValueError, match="agents.json"):
        identity.project_agent(root, "A-1", agents_file=wrong)

    assert not _identities_file(root).exists()
