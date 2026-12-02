"""Approval status contract repair regressions (T2-C-05 Approval Contract).

All scenarios use isolated pytest temporary roots.  No CLI/API command is run
and production ``~/.factory`` is never touched.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.contracts.governance import (
    GateState,
    is_approved_gate_state,
    is_pending_gate_state,
    normalize_gate_state,
)
from ai_factory_os.services.delivery import release_service as release_svc
from ai_factory_os.services.governance import service as governance_service
from ai_factory_os.services.governance.gates import check_governance
from ai_factory_os.services.governance.rules import normalize_decision
from ai_factory_os.services.governance.store import ApprovalRecord, ApprovalStore
from ai_factory_os.services.metrics import control_tower
from ai_factory_os.services.operations import rollback_service as rollback_svc
from ai_factory_os.services.organization import artifact_lifecycle as artifact_svc

NON_APPROVED = (
    "pending",
    "PENDING",
    "rejected",
    "REJECTED",
    "expired",
    "EXPIRED",
    "revoked",
    "REVOKED",
    "denied",
    "DENIED",
    "unknown",
    "",
    None,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _save_approval(
    root: Path,
    *,
    approval_id: str = "APR-TEST",
    run_id: str,
    decision: Any = "approved",
    artifact_ids: list[str] | None = None,
) -> ApprovalRecord:
    rec = ApprovalRecord(
        id=approval_id,
        request_id=run_id,
        subject_id=run_id,
        decision=decision,
        artifact_ids=list(artifact_ids or []),
        decided_by="human-approver",
        created_at="2026-11-22T00:00:00+00:00",
        decided_at="2026-11-22T00:01:00+00:00",
    )
    ApprovalStore(root / "governance").save(rec)
    return rec


def _seed_run(root: Path, run_id: str, artifact_ids: list[str]) -> None:
    _write_json(root / "workflows" / "runs" / f"{run_id}.json", {
        "run_id": run_id,
        "state": "COMPLETED",
        "project_id": "P-TEST",
        "artifacts": list(artifact_ids),
    })
    _write_json(root / "evaluations" / f"{run_id}.json", {"status": "COMPLETED"})


def _release_fixture(root: Path, decision: Any) -> tuple[str, str, str]:
    run_id = "PRUN-RELEASE"
    art = artifact_svc.create_artifact(
        root, artifact_type="code_change", patch_text="", producer="approval-contract-test")
    aid = art["artifact_id"]
    _seed_run(root, run_id, [aid])
    _save_approval(root, run_id=run_id, decision=decision, artifact_ids=[aid])
    rel = release_svc.create(root, run_id)
    return rel["release_id"], run_id, aid


def _rollback_fixture(root: Path, decision: Any) -> str:
    run_id = "PRUN-ROLLBACK"
    art = artifact_svc.create_artifact(
        root, artifact_type="code_change", patch_text="", producer="approval-contract-test")
    aid = art["artifact_id"]
    _seed_run(root, run_id, [aid])
    release_id = "rel-target"
    _write_json(root / "releases" / "releases.json", [{
        "release_id": release_id,
        "production_run_id": run_id,
        "project_id": "P-TEST",
        "artifact_ids": [aid],
        "verification_ids": [],
        "evaluation_ids": [],
        "approval_ids": [],
        "state": "RELEASED",
        "created_at": "2026-11-22T00:00:00+00:00",
        "started_at": "2026-11-22T00:00:00+00:00",
        "completed_at": "2026-11-22T00:01:00+00:00",
        "failure_reason": "",
        "history": [],
        "evidence": [{"type": "test_fixture"}],
        "verification_attempts": [],
    }])
    _save_approval(root, run_id=run_id, decision=decision, artifact_ids=[aid])
    rb = rollback_svc.create(root, release_id)
    return rb["rollback_id"]


def _approved_artifact(root: Path, approval_id: str = "APR-ARTIFACT") -> str:
    art = artifact_svc.create_artifact(
        root, artifact_type="code_change", patch_text="", producer="approval-contract-test")
    aid = art["artifact_id"]
    artifact_svc.transition_artifact(root, aid, "STAGED", actor="test")
    artifact_svc.transition_artifact(root, aid, "REVIEWED", actor="test")
    artifact_svc.approve_artifact(root, aid, approved_by="test")
    art = artifact_svc.get_artifact(root, aid)
    assert art is not None
    art["approval_ids"] = [approval_id]
    artifact_svc._write_artifact(root, art)
    return aid


def _approval_hook(root: Path, approval_id: str) -> dict[str, Any] | None:
    rec = ApprovalStore(root / "governance").get(approval_id)
    return rec.to_dict() if rec is not None else None


# ------------------------------------------------------------------ contract

@pytest.mark.parametrize("raw", ["approved", "APPROVED", " Approved "])
def test_gate_state_normalizes_known_approved_case_variants(raw: str) -> None:
    assert normalize_gate_state(raw) is GateState.APPROVED
    assert is_approved_gate_state(raw)


@pytest.mark.parametrize("raw", NON_APPROVED)
def test_gate_state_never_promotes_non_approved_values(raw: Any) -> None:
    assert not is_approved_gate_state(raw)


def test_gate_state_missing_and_illegal_types_fail_closed() -> None:
    assert normalize_gate_state(None) is None
    assert normalize_gate_state(1) is None
    assert normalize_gate_state(object()) is None
    assert normalize_gate_state("") is None
    assert normalize_gate_state("approved-ish") is None


def test_decision_alias_maps_to_canonical_lowercase() -> None:
    assert normalize_decision("APPROVE") == "approved"
    assert normalize_decision("DENY") == "rejected"
    assert normalize_decision("expired") is None


def test_historical_uppercase_pending_is_still_pending() -> None:
    assert is_pending_gate_state("PENDING")
    assert not is_approved_gate_state("PENDING")


# --------------------------------------------------------------- governance

@pytest.mark.parametrize(
    ("decision", "expected_kind"),
    [
        ("pending", "approval"),
        ("PENDING", "approval"),
        ("approved", "allow"),
        ("APPROVED", "allow"),
        ("rejected", "deny"),
        ("REJECTED", "deny"),
        ("expired", "deny"),
        ("revoked", "deny"),
        ("unknown", "deny"),
        ("", "deny"),
    ],
)
def test_approval_gate_check_is_fail_closed(
    tmp_path: Path, decision: str, expected_kind: str,
) -> None:
    root = tmp_path / "root"
    _save_approval(root, run_id="RUN-GATE", decision=decision)
    gate = governance_service.ApprovalGate(ApprovalStore(root / "governance"))
    verdict = gate.check({"approval_id": "APR-TEST"})
    assert verdict.kind.value == expected_kind
    assert verdict.allowed is (expected_kind == "allow")


def test_decide_accepts_legacy_uppercase_pending_and_writes_canonical_value(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    _save_approval(root, run_id="RUN-DECIDE", decision="PENDING")
    gate = governance_service.ApprovalGate(ApprovalStore(root / "governance"))
    rec = gate.decide("APR-TEST", "APPROVE", decided_by="human")
    assert rec.decision == "approved"
    assert rec.history[-1]["from"] == "pending"
    assert rec.history[-1]["to"] == "approved"


def test_approval_list_filter_is_case_insensitive(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _save_approval(root, approval_id="APR-LOWER", run_id="R1", decision="approved")
    _save_approval(root, approval_id="APR-UPPER", run_id="R2", decision="APPROVED")
    _save_approval(root, approval_id="APR-PENDING", run_id="R3", decision="pending")
    gate = governance_service.ApprovalGate(ApprovalStore(root / "governance"))
    assert {r.id for r in gate.list("APPROVED")} == {"APR-LOWER", "APR-UPPER"}
    assert gate.list("expired") == []


@pytest.mark.parametrize("decision", ["approved", "APPROVED"])
def test_check_governance_accepts_both_cases_and_exposes_approval_id(
    tmp_path: Path, decision: str,
) -> None:
    root = tmp_path / "root"
    run_id = "PRUN-GATE"
    _seed_run(root, run_id, [])
    _save_approval(root, run_id=run_id, decision=decision)
    result = check_governance(root, run_id, action="release")
    assert result["allowed"] is True
    assert result["approval"]["approval_id"] == "APR-TEST"
    assert result["approval"]["id"] == "APR-TEST"


@pytest.mark.parametrize("decision", NON_APPROVED)
def test_check_governance_blocks_every_non_approved_state(
    tmp_path: Path, decision: Any,
) -> None:
    root = tmp_path / "root"
    run_id = "PRUN-GATE-BLOCK"
    _seed_run(root, run_id, [])
    _save_approval(root, run_id=run_id, decision=decision)
    result = check_governance(root, run_id, action="release")
    assert result["allowed"] is False
    assert "approval" in result["missing"]


# --------------------------------------------------------------- release gate

@pytest.mark.parametrize("decision", ["approved", "APPROVED"])
def test_release_execute_accepts_canonical_and_legacy_approved(
    tmp_path: Path, decision: str,
) -> None:
    root = tmp_path / f"root-{decision.lower()}"
    release_id, _, _ = _release_fixture(root, decision)
    gate = release_svc.check(root, release_id)
    assert gate["allowed"] is True, gate
    result = release_svc.execute(root, release_id)
    assert result.get("failed") is not True, result
    assert result["release"]["state"] == "RELEASED"


@pytest.mark.parametrize("decision", NON_APPROVED)
def test_release_gate_blocks_non_approved_states_without_crashing(
    tmp_path: Path, decision: Any,
) -> None:
    root = tmp_path / f"root-{str(decision).lower() or 'missing'}"
    release_id, _, _ = _release_fixture(root, decision)
    gate = release_svc.check(root, release_id)
    assert gate["allowed"] is False
    assert "approval" in gate["missing"]
    result = release_svc.execute(root, release_id)
    assert result["blocked"] is True
    assert result["release"]["state"] == "BLOCKED"


# -------------------------------------------------------------- rollback gate

@pytest.mark.parametrize("decision", ["approved", "APPROVED"])
def test_rollback_execute_accepts_canonical_and_legacy_approved(
    tmp_path: Path, decision: str,
) -> None:
    root = tmp_path / f"root-{decision.lower()}"
    rollback_id = _rollback_fixture(root, decision)
    gate = rollback_svc.check(root, rollback_id)
    assert gate["allowed"] is True, gate
    result = rollback_svc.execute(root, rollback_id)
    assert result.get("failed") is not True, result
    assert result["rollback"]["state"] == "ROLLED_BACK"


@pytest.mark.parametrize("decision", NON_APPROVED)
def test_rollback_gate_blocks_non_approved_states_without_crashing(
    tmp_path: Path, decision: Any,
) -> None:
    root = tmp_path / f"root-{str(decision).lower() or 'missing'}"
    rollback_id = _rollback_fixture(root, decision)
    gate = rollback_svc.check(root, rollback_id)
    assert gate["allowed"] is False
    assert "approval" in gate["missing"]
    result = rollback_svc.execute(root, rollback_id)
    assert result["blocked"] is True
    assert result["rollback"]["state"] == "BLOCKED"


# -------------------------------------------------------- artifact apply gate

@pytest.mark.parametrize("decision", ["approved", "APPROVED"])
def test_artifact_apply_accepts_canonical_and_legacy_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str,
) -> None:
    root = tmp_path / f"root-{decision.lower()}"
    aid = _approved_artifact(root)
    _save_approval(root, approval_id="APR-ARTIFACT", run_id="RUN-ART", decision=decision)
    monkeypatch.setitem(artifact_svc._hooks, "get_approval", _approval_hook)
    applied = artifact_svc.apply_artifact(root, aid, workspace_dir=root / "workspace")
    assert applied["state"] == "APPLIED"
    assert "APR-ARTIFACT" in applied["approval_ids"]


@pytest.mark.parametrize("decision", NON_APPROVED)
def test_artifact_apply_fails_closed_for_non_approved_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: Any,
) -> None:
    root = tmp_path / f"root-{str(decision).lower() or 'missing'}"
    aid = _approved_artifact(root)
    _save_approval(root, approval_id="APR-ARTIFACT", run_id="RUN-ART", decision=decision)
    monkeypatch.setitem(artifact_svc._hooks, "get_approval", _approval_hook)
    with pytest.raises(artifact_svc.ArtifactError):
        artifact_svc.apply_artifact(root, aid, workspace_dir=root / "workspace")
    assert artifact_svc.get_artifact(root, aid)["state"] == "APPROVED"


def test_artifact_apply_missing_decision_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    aid = _approved_artifact(root)
    monkeypatch.setitem(artifact_svc._hooks, "get_approval", lambda _root, _aid: {"id": _aid})
    with pytest.raises(artifact_svc.ArtifactError):
        artifact_svc.apply_artifact(root, aid, workspace_dir=root / "workspace")
    assert artifact_svc.get_artifact(root, aid)["state"] == "APPROVED"


# -------------------------------------------------------------- other consumers

def test_control_tower_counts_canonical_pending_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "root"
    rows = [
        {"approval_id": "lower", "decision": "pending"},
        {"approval_id": "upper", "decision": "PENDING"},
        {"approval_id": "approved", "decision": "approved"},
        {"approval_id": "unknown", "decision": "expired"},
    ]
    monkeypatch.setitem(control_tower._hooks, "approvals", lambda _root: rows)
    result = control_tower.governance_pending(root)
    assert result["pending_approvals"] == 2
    assert {item["approval_id"] for item in result["items"]} == {"lower", "upper"}
