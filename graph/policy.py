"""
graph/policy.py: deterministic risk policy for remediation actions.

The Remediation Planner (LLM) proposes actions and labels them LOW or HIGH.
This module decides in code what can actually run, so a wrong label from the
LLM can never make a dangerous command auto-executable:

- BLOCKED: destructive commands. Never executed, not even with approval.
- LOW: a short allowlist of reversible commands. Executed without approval.
- HIGH: everything else. Executed only after a human approves it in Slack.

The LLM can make an action stricter (label a LOW command as HIGH) but never
looser: the effective risk is the strictest of the LLM label and the policy.
"""
from __future__ import annotations

import re
from enum import Enum

from schemas.remediation import ActionRisk, RemediationPlan

_NAME = r"[a-z0-9]([-a-z0-9]*[a-z0-9])?"
_NS = rf"( (-n|--namespace) {_NAME})?"

# Reversible commands that may run without approval.
LOW_RISK_PATTERNS: list[re.Pattern[str]] = [
    re.compile(rf"^kubectl rollout restart deployment/{_NAME}{_NS}$"),
    re.compile(rf"^kubectl scale deployment/{_NAME} --replicas=([1-9]|10){_NS}$"),
]

# Destructive commands that are never executed by the system.
BLOCKED_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bkubectl\s+delete\s+(namespace|ns|pvc|pv|deployment|statefulset|secret)\b"),
    re.compile(r"\bdrop\s+(table|database|schema)\b", re.IGNORECASE),
    re.compile(r"\btruncate\b", re.IGNORECASE),
    re.compile(r"\brm\s+-rf?\b"),
    re.compile(r"\bflushall\b", re.IGNORECASE),
]


class PolicyDecision(str, Enum):
    LOW = "low"
    HIGH = "high"
    BLOCKED = "blocked"


def classify_command(command: str) -> PolicyDecision:
    """Classify a single command. Anything not explicitly allowed is HIGH."""
    cmd = " ".join(command.strip().split())
    if any(p.search(cmd) for p in BLOCKED_PATTERNS):
        return PolicyDecision.BLOCKED
    if any(p.match(cmd) for p in LOW_RISK_PATTERNS):
        return PolicyDecision.LOW
    return PolicyDecision.HIGH


def enforce_policy(plan: RemediationPlan) -> tuple[RemediationPlan, list[str]]:
    """
    Recompute auto_executable and requires_approval in code, ignoring the
    lists the LLM produced. Returns the enforced plan and the blocked action_ids.
    """
    auto: list[str] = []
    approval: list[str] = []
    blocked: list[str] = []

    for action in plan.actions:
        decision = classify_command(action.command)
        if decision is PolicyDecision.BLOCKED:
            blocked.append(action.action_id)
            continue
        if decision is PolicyDecision.LOW and action.risk == ActionRisk.LOW:
            auto.append(action.action_id)
        else:
            # Policy says HIGH, or the LLM was stricter than the policy.
            action.risk = ActionRisk.HIGH
            approval.append(action.action_id)

    known = {a.action_id for a in plan.actions}
    order = [a for a in plan.execution_order if a in known]
    order += [a.action_id for a in plan.actions if a.action_id not in order]

    enforced = plan.model_copy(
        update={
            "auto_executable": auto,
            "requires_approval": approval,
            "execution_order": order,
        }
    )
    return enforced, blocked
