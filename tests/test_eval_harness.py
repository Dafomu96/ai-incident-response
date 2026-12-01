"""
tests/test_eval_harness.py: the evaluation harness measures the system, not its own bugs.

- Every test incident carries its own evidence (logs, metrics, commits, pods),
  so two incidents of the same service no longer share the same mock data.
- Scoring accepts the same cause in other words, and keeps the strict metric.
- Groq calls retry with backoff, so a rate limit doesn't fail an incident.
No LLM calls.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from evals.metrics import keyword_overlap_score, top1_accuracy

DATASET = json.loads(
    (Path(__file__).parent.parent / "evals" / "datasets" / "historical_incidents.json").read_text()
)
BY_ID = {inc["alert_id"]: inc for inc in DATASET}


# ── Per-incident evidence ──────────────────────────────────────────────────────

class TestDatasetEvidence:
    @pytest.mark.parametrize("incident", DATASET, ids=[i["alert_id"] for i in DATASET])
    def test_every_incident_has_its_own_evidence(self, incident):
        evidence = incident["evidence"]
        for key in ("logs", "metrics", "commits", "pods"):
            assert evidence[key].strip(), f"{incident['alert_id']} has no {key}"

    def test_same_service_incidents_get_different_evidence(self):
        """hist-001 and hist-008 are both payment-service but different failures."""
        assert BY_ID["hist-001"]["alert"]["service"] == BY_ID["hist-008"]["alert"]["service"]
        assert BY_ID["hist-001"]["evidence"]["logs"] != BY_ID["hist-008"]["evidence"]["logs"]
        assert "ConnectionPool" not in BY_ID["hist-008"]["evidence"]["logs"]
        assert "SSLHandshakeException" in BY_ID["hist-008"]["evidence"]["logs"]

    def test_no_incident_gets_the_old_generic_pod_status(self):
        """The old K8s mock reported postgres NotReady for every incident."""
        for inc in DATASET:
            assert "Liveness probe failed" not in inc["evidence"]["pods"]


class TestDataCollectorUsesEvidence:
    def test_evidence_replaces_tool_calls(self, monkeypatch):
        import agents.data_collector as dc

        async def _boom(*a, **k):
            raise AssertionError("tools must not be called when evidence is given")

        for name in ("fetch_logs", "fetch_metrics", "fetch_recent_commits", "fetch_pod_status"):
            monkeypatch.setattr(dc, name, _boom)

        ev = BY_ID["hist-008"]["evidence"]
        out = dc.data_collector_node({"alert": SimpleNamespace(service="payment-service"), "evidence": ev})
        assert out == {
            "collected_logs": ev["logs"],
            "collected_metrics": ev["metrics"],
            "recent_commits": ev["commits"],
            "k8s_pod_status": ev["pods"],
        }

    def test_eval_runner_passes_the_evidence(self):
        from evals.run_evals import run_single_eval

        class _FakeGraph:
            def __init__(self):
                self.state = None

            def invoke(self, state, config):
                self.state = state
                return {}

            def get_state(self, config):
                return SimpleNamespace(next=())

        graph = _FakeGraph()
        run_single_eval(graph, BY_ID["hist-008"], verbose=False)
        assert graph.state["evidence"] == BY_ID["hist-008"]["evidence"]


# ── Scoring ────────────────────────────────────────────────────────────────────

SSL_KEYWORDS = BY_ID["hist-008"]["ground_truth"]["root_cause_keywords"]
POOL_KEYWORDS = BY_ID["hist-001"]["ground_truth"]["root_cause_keywords"]


class TestScoring:
    def test_same_cause_in_other_words_counts(self):
        hypothesis = "Upstream PSP TLS cert expiry breaks the checkout flow"
        assert not top1_accuracy(hypothesis, SSL_KEYWORDS, strict=True)
        assert top1_accuracy(hypothesis, SSL_KEYWORDS)

    def test_wrong_cause_still_fails(self):
        hypothesis = "Database connection pool exhausted after a driver bump"
        assert not top1_accuracy(hypothesis, SSL_KEYWORDS)
        assert not top1_accuracy(hypothesis, SSL_KEYWORDS, strict=True)

    def test_strict_metric_is_the_original_literal_match(self):
        hypothesis = "Postgres connection pool exhausted by a slow query"
        assert keyword_overlap_score(hypothesis, POOL_KEYWORDS, strict=True) == pytest.approx(3 / 5)

    def test_whole_words_only(self):
        """'db' inside 'feedback' must not count as 'database'."""
        assert keyword_overlap_score("user feedback loop", ["database"]) == 0.0

    def test_plurals_count(self):
        assert keyword_overlap_score("unassigned shards on a failed node", ["shard", "node"]) == 1.0


# ── Retries on rate limits ─────────────────────────────────────────────────────

class TestGroqRetries:
    @pytest.mark.parametrize("module", [
        "agents.monitor_triage",
        "agents.diagnostic_reasoner",
        "agents.remediation_planner",
        "agents.postmortem_writer",
    ])
    def test_every_agent_retries_with_backoff(self, module, monkeypatch):
        import importlib
        import langchain_groq
        from agents.llm_config import GROQ_MAX_RETRIES

        captured = {}

        class _FakeChatGroq:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            def with_structured_output(self, schema):
                return self

        monkeypatch.setattr(langchain_groq, "ChatGroq", _FakeChatGroq)
        importlib.import_module(module)._get_llm()
        assert captured["max_retries"] == GROQ_MAX_RETRIES >= 5
