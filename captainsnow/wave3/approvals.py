"""Durable SQLite-backed approval store with bounded TTL and atomic exactly-once claims."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, Optional
import uuid


class ApprovalError(RuntimeError):
    """Base error for approval store operations."""


class ApprovalExpiredError(ApprovalError):
    """Raised when an approval has passed its TTL."""


class ApprovalReplayError(ApprovalError):
    """Raised when an approval has already been claimed."""


class ApprovalDigestMismatchError(ApprovalError):
    """Raised when action or payload digest does not match the approved record."""


def canonical_digest(payload: Dict[str, Any]) -> str:
    """Compute deterministic SHA-256 digest of a JSON-serializable payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ApprovalStore:
    """SQLite-backed approval store enforcing 5-60 min TTL and atomic exactly-once claims."""

    MIN_TTL_SECONDS = 300
    MAX_TTL_SECONDS = 3600

    def __init__(self, db_path: Path, default_ttl_seconds: int = 1800) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.default_ttl_seconds = self._clamp_ttl(default_ttl_seconds)
        self._init_db()

    @classmethod
    def _clamp_ttl(cls, ttl_seconds: Optional[int]) -> int:
        if ttl_seconds is None:
            return 1800
        return max(cls.MIN_TTL_SECONDS, min(cls.MAX_TTL_SECONDS, int(ttl_seconds)))

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    action TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    approver TEXT,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    claimed_at REAL,
                    status TEXT NOT NULL
                )
                """
            )

    def request_approval(
        self,
        action: str,
        payload: Dict[str, Any],
        actor: str,
        ttl_seconds: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        ttl = self._clamp_ttl(ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds)
        approval_id = uuid.uuid4().hex
        digest = canonical_digest(payload)
        expires_at = ts + ttl
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO approvals (
                    approval_id, action, payload_digest, actor, approver,
                    created_at, expires_at, claimed_at, status
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, NULL, 'pending')
                """,
                (approval_id, action, digest, actor, ts, expires_at),
            )
        return {
            "approval_id": approval_id,
            "action": action,
            "payload_digest": digest,
            "actor": actor,
            "created_at": ts,
            "expires_at": expires_at,
            "status": "pending",
        }

    def approve(self, approval_id: str, approver: str, now: Optional[float] = None) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise ApprovalError(f"Unknown approval_id: {approval_id}")
            if ts > float(row["expires_at"]):
                conn.execute("UPDATE approvals SET status = 'expired' WHERE approval_id = ?", (approval_id,))
                conn.execute("COMMIT")
                raise ApprovalExpiredError(f"Approval {approval_id} expired before approval")
            if row["status"] != "pending":
                conn.execute("ROLLBACK")
                raise ApprovalError(f"Approval {approval_id} is in status '{row['status']}', expected 'pending'")
            conn.execute(
                "UPDATE approvals SET status = 'approved', approver = ? WHERE approval_id = ?",
                (approver, approval_id),
            )
            conn.execute("COMMIT")
            updated = dict(conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone())
        return updated

    def claim_once(
        self,
        approval_id: str,
        action: str,
        payload: Dict[str, Any],
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        digest = canonical_digest(payload)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise ApprovalError(f"Unknown approval_id: {approval_id}")
            if row["status"] == "claimed":
                conn.execute("ROLLBACK")
                raise ApprovalReplayError(f"Approval {approval_id} already claimed")
            if ts > float(row["expires_at"]):
                conn.execute("UPDATE approvals SET status = 'expired' WHERE approval_id = ?", (approval_id,))
                conn.execute("COMMIT")
                raise ApprovalExpiredError(f"Approval {approval_id} expired")
            if row["status"] != "approved":
                conn.execute("ROLLBACK")
                raise ApprovalError(f"Approval {approval_id} is '{row['status']}', not 'approved'")
            if row["action"] != action or row["payload_digest"] != digest:
                conn.execute("ROLLBACK")
                raise ApprovalDigestMismatchError(
                    f"Action or payload digest mismatch for approval {approval_id}"
                )
            conn.execute(
                "UPDATE approvals SET status = 'claimed', claimed_at = ? WHERE approval_id = ?",
                (ts, approval_id),
            )
            conn.execute("COMMIT")
            claimed = dict(conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone())
        return claimed
