"""SQLiteCheckpointStore — Durable checkpoint storage.

Replaces file-based JSON checkpoints with SQLite-backed persistence.
Supports interrupt/resume from any completed node.
"""

from __future__ import annotations
import json
import sqlite3
import time
from threading import Lock
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


_initialization = Lock()


class SQLiteCheckpointStore:
    """SQLite-backed checkpoint store for durable execution."""

    def __init__(self, db_path: str = ".sop_checkpoints.db"):
        self._db_path = Path(db_path)
        self._conn: Optional[sqlite3.Connection] = None
        # Simultaneous first opens can conflict while upgrading the journal.
        # Keep retries confined to schema setup, before any task executes.
        with _initialization:
            deadline = time.monotonic() + 5
            while True:
                try:
                    self._connect()
                    break
                except sqlite3.OperationalError as exc:
                    self.close()
                    if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.025)

    def _connect(self) -> None:
        self._conn = sqlite3.connect(str(self._db_path))
        if self._conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS checkpoints (
                session_id TEXT PRIMARY KEY,
                current_node_idx INTEGER NOT NULL DEFAULT 0,
                completed_nodes TEXT NOT NULL DEFAULT '[]',
                context TEXT NOT NULL DEFAULT '{}',
                retry_count INTEGER NOT NULL DEFAULT 0,
                escalate_level INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS node_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                node_name TEXT NOT NULL,
                output TEXT,
                error TEXT,
                duration_ms INTEGER,
                timestamp TEXT NOT NULL
            )
        """)
        self._conn.commit()

    def pending_approvals(self, *, scope: str | None = None) -> Dict[str, str]:
        """Only report checkpoints that still need a decision."""
        rows = self._conn.execute(
            "SELECT session_id, json_extract(context, '$._approval.node') FROM checkpoints "
            "WHERE json_extract(context, '$._approval.state') = 'pending' "
            "AND json_extract(context, '$._scope') IS ?", (scope,)
        )
        return dict(rows)

    def decide(self, session_id: str, decision: str, *, scope: str | None = None,
               answer: str | None = None) -> Optional[str]:
        """Atomically record the first decision, including across processes."""
        if decision not in {"approved", "rejected"}:
            raise ValueError("Invalid approval decision")
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            saved = self.load(session_id)
            approval = saved["context"].get("_approval") if saved else None
            if (not approval or approval.get("state") != "pending"
                    or saved["context"].get("_scope") != scope):
                return None
            if decision == "approved" and saved["context"].get("_effect") and answer is None:
                raise ValueError("Check the external result, then supply a human answer or reject")
            if answer is not None:
                if (decision != "approved" or not saved["context"].get("_takeover")
                        or not isinstance(answer, str) or not answer.strip() or len(answer) > 102400):
                    raise ValueError("A human answer is only valid for a failed step awaiting takeover")
                saved["context"]["_answer"] = answer.strip()
            approval["state"] = decision
            self.save(session_id, saved)
            return approval["node"]

    def consume_approval(self, session_id: str, node: str, index: int, *, scope: str | None = None) -> bool:
        """Claim the approval once, before invoking the provider."""
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            saved = self.load(session_id)
            if not saved or saved["current_node_idx"] != index or saved["context"].get("_scope") != scope:
                return False
            if saved["context"].get("_approval") != {"node": node, "state": "approved"}:
                return False
            del saved["context"]["_approval"]
            saved["context"].pop("_answer", None)
            self.save(session_id, saved)
            return True

    def save(self, session_id: str, checkpoint: dict) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self._conn.execute("""
            INSERT INTO checkpoints (session_id, current_node_idx, completed_nodes,
                                     context, retry_count, escalate_level, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                current_node_idx=excluded.current_node_idx,
                completed_nodes=excluded.completed_nodes,
                context=excluded.context,
                retry_count=excluded.retry_count,
                escalate_level=excluded.escalate_level,
                updated_at=excluded.updated_at
        """, (
            session_id,
            checkpoint.get("current_node_idx", 0),
            json.dumps(checkpoint.get("completed_nodes", [])),
            json.dumps(checkpoint.get("context", {})),
            checkpoint.get("retry_count", 0),
            checkpoint.get("escalate_level", 0),
            now, now
        ))
        self._conn.commit()

    def load(self, session_id: str) -> Optional[dict]:
        row = self._conn.execute(
            "SELECT * FROM checkpoints WHERE session_id = ?", (session_id,)
        ).fetchone()
        if not row:
            return None
        return {
            "session_id": row[0],
            "current_node_idx": row[1],
            "completed_nodes": json.loads(row[2]),
            "context": json.loads(row[3]),
            "retry_count": row[4],
            "escalate_level": row[5],
            "created_at": row[6],
            "updated_at": row[7],
        }

    def list_sessions(self) -> List[dict]:
        rows = self._conn.execute(
            "SELECT session_id, current_node_idx, updated_at FROM checkpoints ORDER BY updated_at DESC"
        ).fetchall()
        return [
            {"session_id": r[0], "current_node_idx": r[1], "updated_at": r[2]}
            for r in rows
        ]

    def save_node_result(self, session_id: str, node_name: str,
                         output: str = "", error: str = "",
                         duration_ms: int = 0) -> None:
        self._conn.execute("""
            INSERT INTO node_results (session_id, node_name, output, error,
                                      duration_ms, timestamp)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (session_id, node_name, output, error, duration_ms,
              datetime.now(timezone.utc).isoformat()))
        self._conn.commit()

    def get_node_results(self, session_id: str) -> List[dict]:
        rows = self._conn.execute(
            "SELECT node_name, output, error, duration_ms, timestamp FROM node_results "
            "WHERE session_id = ? ORDER BY id", (session_id,)
        ).fetchall()
        return [
            {"node_name": r[0], "output": r[1], "error": r[2],
             "duration_ms": r[3], "timestamp": r[4]}
            for r in rows
        ]

    def delete(self, session_id: str) -> None:
        self._conn.execute("DELETE FROM checkpoints WHERE session_id = ?", (session_id,))
        self._conn.execute("DELETE FROM node_results WHERE session_id = ?", (session_id,))
        self._conn.commit()

    def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None
