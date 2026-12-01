"""
tests/test_safeguards.py: remediation safeguards enforced in code.

- Risk policy: the LLM can't make a dangerous command auto-executable.
- Approval: the graph really pauses (interrupt) until a human decides.
- Idempotency: a retry or checkpoint replay never runs the same action twice.
- Slack: signature verification, approver allowlist, one decision per incident.

No LLM calls: agent nodes are replaced by fakes, and the Remediation Planner
runs for real with a fake LLM so the policy enforcement inside it is tested.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from unittest.mock import AsyncMock

import pytest

import graph.workflow as workflow
from graph.action_ledger import ActionLedger, set_ledger
from graph.policy import PolicyDecision, classify_command, enforce_policy
from schemas.diagnosis import DiagnosisResult, RootCauseHypothesis
from schemas.incident import IncidentAlert, IncidentReport, Severity
from schemas.remediation import ActionRisk, RemediationAction, RemediationPlan

RESTART = "kubectl rollout restart deployment/payment-service"
ROLLBACK = "kubectl rollout undo deployment/payment-service"
DROP = "psql -c 'DROP TABLE payments'"


def _action(action_id: str, command: str, risk: ActionRisk) -> RemediationAction:
    return RemediationAction(
        action_id=action_id,
        description=command,
        command=command,
        risk=risk,
        reversible=True,
        estimated_impact="test",
    )


def _plan(*actions: RemediationAction, auto=None, approval=None) -> RemediationPlan:
    ids = [a.action_id for a in actions]
    return RemediationPlan(
        alert_id="safe-001",
        actions=list(actions),
        auto_executable=auto if auto is not None else ids,
        requires_approval=approval if approval is not None else [],
        execution_order=ids,
    )


# ── Risk policy ────────────────────────────────────────────────────────────────

class TestRiskPolicy:
    def test_restart_is_low(self):
        assert classify_command(RESTART) is PolicyDecision.LOW

    def test_scale_within_bounds_is_low(self):
        assert classify_command("kubectl scale deployment/api --replicas=4") is PolicyDecision.LOW

    def test_scale_out_of_bounds_is_high(self):
        assert classify_command("kubectl scale deployment/api --replicas=50") is PolicyDecision.HIGH

    def test_rollback_is_high(self):
        assert classify_command(ROLLBACK) is PolicyDecision.HIGH

    def test_unknown_command_defaults_to_high(self):
        assert classify_command("curl -X POST http://internal/flush") is PolicyDecision.HIGH

    @pytest.mark.parametrize("cmd", [
        "kubectl delete namespace payments",
        DROP,
        "rm -rf /var/lib/postgresql",
        "redis-cli FLUSHALL",
    ])
    def test_destructive_commands_are_blocked(self, cmd):
        assert classify_command(cmd) is PolicyDecision.BLOCKED

    def test_llm_cannot_downgrade_a_rollback(self):
        """The LLM labels a rollback LOW and auto-executable: the policy overrides it."""
        plan = _plan(_action("a1", ROLLBACK, ActionRisk.LOW), auto=["a1"], approval=[])
        enforced, blocked = enforce_policy(plan)
        assert enforced.auto_executable == []
        assert enforced.requires_approval == ["a1"]
        assert enforced.actions[0].risk == ActionRisk.HIGH
        assert blocked == []

    def test_llm_can_be_stricter_than_policy(self):
        """A restart the LLM labelled HIGH stays HIGH."""
        plan = _plan(_action("a1", RESTART, ActionRisk.HIGH), auto=[], approval=["a1"])
        enforced, _ = enforce_policy(plan)
        assert enforced.requires_approval == ["a1"]
        assert enforced.auto_executable == []

    def test_blocked_actions_leave_both_lists(self):
        plan = _plan(_action("a1", DROP, ActionRisk.LOW))
        enforced, blocked = enforce_policy(plan)
        assert blocked == ["a1"]
        assert "a1" not in enforced.auto_executable
        assert "a1" not in enforced.requires_approval


# ── Idempotency ledger ─────────────────────────────────────────────────────────

class TestActionLedger:
    def test_second_claim_is_rejected(self, tmp_path):
        ledger = ActionLedger(str(tmp_path / "ledger.db"))
        assert ledger.claim("inc-1", "a1") == (True, None)
        assert ledger.claim("inc-1", "a1") == (False, "started")
        ledger.mark_done("inc-1", "a1")
        assert ledger.claim("inc-1", "a1") == (False, "done")

    def test_claims_survive_a_restart(self, tmp_path):
        path = str(tmp_path / "ledger.db")
        ActionLedger(path).claim("inc-1", "a1")
        assert ActionLedger(path).claim("inc-1", "a1")[0] is False

    def test_same_action_id_in_another_incident_is_independent(self, tmp_path):
        ledger = ActionLedger(str(tmp_path / "ledger.db"))
        ledger.claim("inc-1", "a1")
        assert ledger.claim("inc-2", "a1") == (True, None)


# ── Graph: pause, resume, replay ───────────────────────────────────────────────

ALERT = IncidentAlert(
    alert_id="safe-001", service="payment-service", metric="error_rate", value=0.2, threshold=0.05
)


def _diagnosis() -> DiagnosisResult:
    hyp = RootCauseHypothesis(
        hypothesis="Postgres driver bump", probability=0.9, evidence=["pool exhausted"]
    )
    return DiagnosisResult(
        alert_id=ALERT.alert_id,
        hypotheses=[hyp],
        top_hypothesis=hyp,
        overall_confidence=0.9,
        data_sources_used=["loki"],
        reasoning_chain="...",
        requires_more_data=False,
    )


class _FakeLLM:
    def __init__(self, plan: RemediationPlan) -> None:
        self.plan = plan

    def invoke(self, _messages):
        return self.plan.model_copy(deep=True)


@pytest.fixture
def ledger(tmp_path):
    ledger = ActionLedger(str(tmp_path / "ledger.db"))
    set_ledger(ledger)
    return ledger


@pytest.fixture
def slack_send(monkeypatch):
    mock = AsyncMock(return_value={"ts": "1", "channel": "C1"})
    monkeypatch.setattr("tools.slack_hitl.send_hitl_request", mock)
    return mock


@pytest.fixture
def make_graph(monkeypatch, ledger, slack_send):
    """Builds the real graph with fake agents and a fake LLM for the planner."""
    import agents.remediation_planner as planner

    def _make(plan: RemediationPlan, checkpointer=None):
        monkeypatch.setattr(workflow, "monitor_triage_node", lambda s: {
            "incident_report": IncidentReport(
                alert_id=ALERT.alert_id, severity=Severity.P1, service=ALERT.service,
                escalate_to_full_graph=True, classification_reasoning="test",
            )
        })
        monkeypatch.setattr(workflow, "data_collector_node", lambda s: {})
        monkeypatch.setattr(workflow, "diagnostic_reasoner_node", lambda s: {
            "diagnosis": _diagnosis(), "diagnosis_attempts": 1,
        })
        monkeypatch.setattr(workflow, "postmortem_writer_node", lambda s: {"resolved": True})
        monkeypatch.setattr(planner, "_get_llm", lambda: _FakeLLM(plan))
        from langgraph.checkpoint.memory import MemorySaver
        return workflow.compile_graph(checkpointer or MemorySaver())

    return _make


def _start(graph, thread_id=ALERT.alert_id):
    return graph.invoke(
        {"alert": ALERT, "diagnosis_attempts": 0, "resolved": False, "messages": []},
        workflow.thread_config(thread_id),
    )


MIXED_PLAN = _plan(
    _action("restart", RESTART, ActionRisk.LOW),
    _action("rollback", ROLLBACK, ActionRisk.HIGH),
    auto=["restart"],
    approval=["rollback"],
)


class TestApprovalPause:
    def test_graph_pauses_before_executing(self, make_graph, ledger):
        graph = make_graph(MIXED_PLAN)
        _start(graph)
        assert workflow.is_waiting_for_approval(graph, ALERT.alert_id)
        # Nothing has run yet, not even the LOW action.
        assert ledger.status(ALERT.alert_id, "restart") is None
        assert ledger.status(ALERT.alert_id, "rollback") is None

    def test_approval_runs_all_actions(self, make_graph, ledger):
        graph = make_graph(MIXED_PLAN)
        _start(graph)
        result = workflow.resume_with_decision(graph, ALERT.alert_id, True, "U123")
        assert result["executed_actions"] == ["restart", "rollback"]
        assert result["hitl_approver"] == "U123"
        assert ledger.status(ALERT.alert_id, "rollback") == "done"
        assert not workflow.is_waiting_for_approval(graph, ALERT.alert_id)

    def test_rejection_skips_high_risk_actions(self, make_graph, ledger):
        graph = make_graph(MIXED_PLAN)
        _start(graph)
        result = workflow.resume_with_decision(graph, ALERT.alert_id, False, "U123")
        assert result["executed_actions"] == ["restart"]
        assert "rollback: not approved" in result["skipped_actions"]
        assert ledger.status(ALERT.alert_id, "rollback") is None

    def test_slack_message_sent_once_across_pause_and_resume(self, make_graph, slack_send):
        graph = make_graph(MIXED_PLAN)
        _start(graph)
        workflow.resume_with_decision(graph, ALERT.alert_id, True, "U123")
        assert slack_send.await_count == 1

    def test_no_high_risk_actions_means_no_pause(self, make_graph, slack_send):
        graph = make_graph(_plan(_action("restart", RESTART, ActionRisk.LOW)))
        result = _start(graph)
        assert not workflow.is_waiting_for_approval(graph, ALERT.alert_id)
        assert result["executed_actions"] == ["restart"]
        assert slack_send.await_count == 0

    def test_mislabelled_rollback_still_needs_approval(self, make_graph):
        """End to end: the LLM says the rollback is LOW and auto-executable."""
        plan = _plan(_action("rollback", ROLLBACK, ActionRisk.LOW), auto=["rollback"])
        graph = make_graph(plan)
        _start(graph)
        assert workflow.is_waiting_for_approval(graph, ALERT.alert_id)

    def test_blocked_action_never_runs_even_if_approved(self, make_graph, ledger):
        plan = _plan(
            _action("drop", DROP, ActionRisk.HIGH),
            _action("rollback", ROLLBACK, ActionRisk.HIGH),
            auto=[], approval=["drop", "rollback"],
        )
        graph = make_graph(plan)
        _start(graph)
        result = workflow.resume_with_decision(graph, ALERT.alert_id, True, "U123")
        assert "drop: blocked by policy" in result["skipped_actions"]
        assert ledger.status(ALERT.alert_id, "drop") is None
        assert result["executed_actions"] == ["rollback"]


class TestNoDuplicateExecution:
    def test_replaying_execution_does_not_repeat_actions(self, make_graph, ledger):
        graph = make_graph(MIXED_PLAN)
        _start(graph)
        result = workflow.resume_with_decision(graph, ALERT.alert_id, True, "U123")
        # Simulate a retry / checkpoint replay of the execution node with the same state.
        replay = workflow.execute_remediation(result)
        assert replay["executed_actions"] == []
        assert "restart: already executed" in replay["skipped_actions"]
        assert "rollback: already executed" in replay["skipped_actions"]

    def test_action_interrupted_mid_execution_is_not_rerun(self, make_graph, ledger):
        graph = make_graph(MIXED_PLAN)
        _start(graph)
        ledger.claim(ALERT.alert_id, "restart")  # claimed, never marked done (crash)
        result = workflow.resume_with_decision(graph, ALERT.alert_id, True, "U123")
        assert "restart" not in result["executed_actions"]
        assert "restart: interrupted earlier, needs manual check" in result["skipped_actions"]

    def test_paused_incident_survives_a_restart(self, make_graph, tmp_path, ledger):
        """With the SQLite checkpointer, a new process can resume the paused incident."""
        from langgraph.checkpoint.sqlite import SqliteSaver

        db = str(tmp_path / "checkpoints.db")
        graph = make_graph(MIXED_PLAN, SqliteSaver(sqlite3.connect(db, check_same_thread=False)))
        _start(graph)

        restarted = make_graph(MIXED_PLAN, SqliteSaver(sqlite3.connect(db, check_same_thread=False)))
        assert workflow.is_waiting_for_approval(restarted, ALERT.alert_id)
        result = workflow.resume_with_decision(restarted, ALERT.alert_id, True, "U123")
        assert result["executed_actions"] == ["restart", "rollback"]


# ── Slack security ─────────────────────────────────────────────────────────────

SECRET = "test-signing-secret"


def _sign(body: bytes, ts: int, secret: str = SECRET) -> str:
    base = f"v0:{ts}:".encode() + body
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


class TestSlackSignature:
    def test_valid_signature(self):
        from tools.slack_hitl import verify_slack_signature
        ts = int(time.time())
        assert verify_slack_signature(b"payload=x", str(ts), _sign(b"payload=x", ts), SECRET)

    def test_wrong_secret_is_rejected(self):
        from tools.slack_hitl import verify_slack_signature
        ts = int(time.time())
        sig = _sign(b"payload=x", ts, secret="other")
        assert not verify_slack_signature(b"payload=x", str(ts), sig, SECRET)

    def test_old_request_is_rejected(self):
        from tools.slack_hitl import verify_slack_signature
        ts = int(time.time()) - 600
        assert not verify_slack_signature(b"payload=x", str(ts), _sign(b"payload=x", ts), SECRET)

    def test_missing_headers_are_rejected(self):
        from tools.slack_hitl import verify_slack_signature
        assert not verify_slack_signature(b"payload=x", None, None, SECRET)

    def test_approver_allowlist(self):
        from tools.slack_hitl import is_allowed_approver
        assert is_allowed_approver("U1", "")
        assert is_allowed_approver("U1", "U1,U2")
        assert not is_allowed_approver("U9", "U1,U2")


def _slack_body(decision: str, alert_id: str, user: str = "U1") -> bytes:
    from urllib.parse import urlencode
    payload = json.dumps({
        "actions": [{"action_id": f"hitl_{decision}", "value": f"{decision}|{alert_id}"}],
        "user": {"id": user},
    })
    return urlencode({"payload": payload}).encode()


class TestSlackEndpointSecurity:
    def _post(self, client, body: bytes, ts: int | None = None, secret: str = SECRET):
        ts = ts or int(time.time())
        return client.post(
            "/slack/actions",
            content=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Slack-Request-Timestamp": str(ts),
                "X-Slack-Signature": _sign(body, ts, secret),
            },
        )

    def test_unsigned_request_rejected_when_secret_configured(self, monkeypatch):
        from fastapi.testclient import TestClient
        from api.main import app, _incidents
        monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
        _incidents["sec-001"] = {"status": "pending_hitl"}
        resp = TestClient(app).post(
            "/slack/actions",
            content=_slack_body("approve", "sec-001"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert resp.status_code == 401
        assert _incidents["sec-001"].get("hitl_approved") is None

    def test_signed_request_accepted(self, monkeypatch):
        from fastapi.testclient import TestClient
        from api.main import app, _incidents
        monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
        _incidents["sec-002"] = {"status": "pending_hitl"}
        resp = self._post(TestClient(app), _slack_body("approve", "sec-002"))
        assert resp.status_code == 200
        assert _incidents["sec-002"]["hitl_approved"] is True

    def test_production_requires_signing_secret(self, monkeypatch):
        from fastapi.testclient import TestClient
        from api.main import app
        monkeypatch.delenv("SLACK_SIGNING_SECRET", raising=False)
        monkeypatch.setenv("ENVIRONMENT", "production")
        resp = TestClient(app).post(
            "/slack/actions",
            content=_slack_body("approve", "sec-003"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert resp.status_code == 503

    def test_user_outside_allowlist_rejected(self, monkeypatch):
        from fastapi.testclient import TestClient
        from api.main import app, _incidents
        monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("SLACK_APPROVER_IDS", "U1,U2")
        _incidents["sec-004"] = {"status": "pending_hitl"}
        resp = self._post(TestClient(app), _slack_body("approve", "sec-004", user="U9"))
        assert resp.status_code == 403
        assert _incidents["sec-004"].get("hitl_approved") is None

    def test_second_click_does_not_change_the_decision(self, monkeypatch):
        from fastapi.testclient import TestClient
        from api.main import app, _incidents
        monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
        _incidents["sec-005"] = {"status": "pending_hitl"}
        client = TestClient(app)
        self._post(client, _slack_body("approve", "sec-005"))
        resp = self._post(client, _slack_body("reject", "sec-005"))
        assert resp.status_code == 200
        assert "already recorded" in resp.json()["text"]
        assert _incidents["sec-005"]["hitl_approved"] is True
