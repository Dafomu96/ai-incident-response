"""
graph/checkpointer.py: checkpointer selection.

- development: MemorySaver (in memory, lost on restart).
- production:  SqliteSaver on disk, so an incident paused waiting for human
  approval survives a restart and resumes from the same step.
"""
from __future__ import annotations

import os
import sqlite3


def get_checkpointer():
    env = os.getenv("ENVIRONMENT", "development")
    if env == "production":
        from langgraph.checkpoint.sqlite import SqliteSaver

        path = os.getenv("CHECKPOINT_DB_PATH", "./checkpoints.db")
        return SqliteSaver(sqlite3.connect(path, check_same_thread=False))

    from langgraph.checkpoint.memory import MemorySaver

    return MemorySaver()
