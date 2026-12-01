"""
graph/action_ledger.py: idempotency ledger for remediation actions.

Before an action runs, it is claimed in a persistent SQLite table keyed by
(alert_id, action_id). If the graph is retried or resumed from a checkpoint,
the claim already exists and the action is not run a second time.

Status values:
- started: claimed, execution in progress (or the process died mid-execution)
- done:    executed successfully

An action found in "started" on a retry is NOT re-run automatically: we can't
know whether it took effect, so it is reported for a manual check instead.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone


class ActionLedger:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or os.getenv("ACTION_LEDGER_PATH", "./action_ledger.db")
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS remediation_actions (
                    alert_id   TEXT NOT NULL,
                    action_id  TEXT NOT NULL,
                    status     TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (alert_id, action_id)
                )
                """
            )

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def claim(self, alert_id: str, action_id: str) -> tuple[bool, str | None]:
        """
        Try to claim an action before executing it.
        Returns (True, None) if this caller owns it, or (False, existing_status).
        The PRIMARY KEY makes the claim atomic.
        """
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        "INSERT INTO remediation_actions VALUES (?, ?, 'started', ?)",
                        (alert_id, action_id, self._now()),
                    )
                return True, None
            except sqlite3.IntegrityError:
                row = self._conn.execute(
                    "SELECT status FROM remediation_actions WHERE alert_id=? AND action_id=?",
                    (alert_id, action_id),
                ).fetchone()
                return False, row[0] if row else None

    def mark_done(self, alert_id: str, action_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE remediation_actions SET status='done', updated_at=? "
                "WHERE alert_id=? AND action_id=?",
                (self._now(), alert_id, action_id),
            )

    def status(self, alert_id: str, action_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM remediation_actions WHERE alert_id=? AND action_id=?",
                (alert_id, action_id),
            ).fetchone()
        return row[0] if row else None


_ledger: ActionLedger | None = None


def get_ledger() -> ActionLedger:
    global _ledger
    if _ledger is None:
        _ledger = ActionLedger()
    return _ledger


def set_ledger(ledger: ActionLedger) -> None:
    """Swap the ledger (used by tests)."""
    global _ledger
    _ledger = ledger
