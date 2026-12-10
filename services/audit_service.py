"""Immutable audit trail, CERT-In 180-day ICT security logging, and idempotency support."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import timedelta
from typing import Any

from peerquad.config import (
    CLOUD_REGION,
    ICT_LOG_RETENTION_DAYS,
    ntp_utc_iso,
    ntp_utc_now,
)
from peerquad.services.crypto_service import hash_ip, scrub_json


def record_audit(
    conn: sqlite3.Connection,
    *,
    actor_id: str,
    actor_role: str,
    action: str,
    entity_type: str,
    entity_id: str,
    from_state: str | None = None,
    to_state: str | None = None,
    metadata: dict[str, Any] | None = None,
    ip_address: str = "127.0.0.1",
) -> str:
    """Write an immutable row to audit_logs with NIC/NPL-synced UTC timestamp and scrubbed PII."""
    audit_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
    now_iso = ntp_utc_iso()
    conn.execute(
        """
        INSERT INTO audit_logs (
            id, actor_id, actor_role, action, entity_type, entity_id,
            from_state, to_state, metadata_json, ntp_synced_utc, ip_hash, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            audit_id,
            actor_id,
            actor_role,
            action,
            entity_type,
            entity_id,
            from_state,
            to_state,
            scrub_json(metadata or {}),
            now_iso,
            hash_ip(ip_address),
            now_iso,
        ),
    )
    return audit_id


def record_ict_log(
    conn: sqlite3.Connection,
    *,
    event_type: str,
    actor_id: str | None,
    route: str,
    status_code: int,
    details: dict[str, Any] | None = None,
) -> str:
    """Write a 180-day WORM ICT security log in the India cloud region."""
    log_id = f"ICT-{uuid.uuid4().hex[:12].upper()}"
    now = ntp_utc_now()
    retain_until = (now + timedelta(days=ICT_LOG_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        """
        INSERT INTO ict_security_logs (
            id, event_type, actor_id, route, status_code,
            details_json, region, retain_until_utc, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            log_id,
            event_type,
            actor_id,
            route,
            status_code,
            scrub_json(details or {}),
            CLOUD_REGION,
            retain_until,
            now_iso,
        ),
    )
    return log_id


def get_idempotent_response(
    conn: sqlite3.Connection, *, key: str, endpoint: str, actor_id: str
) -> tuple[int, dict[str, Any]] | None:
    """Return cached idempotent response if key was already processed."""
    row = conn.execute(
        """
        SELECT response_status, response_body
        FROM idempotency_keys
        WHERE key = ? AND endpoint = ? AND actor_id = ?
        """,
        (key, endpoint, actor_id),
    ).fetchone()
    if row is None:
        return None
    return int(row["response_status"]), json.loads(row["response_body"])


def save_idempotent_response(
    conn: sqlite3.Connection,
    *,
    key: str,
    endpoint: str,
    actor_id: str,
    status_code: int,
    body: dict[str, Any],
) -> None:
    """Persist idempotency result inside the same DB transaction."""
    conn.execute(
        """
        INSERT INTO idempotency_keys (key, endpoint, actor_id, response_status, response_body, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (key, endpoint, actor_id, status_code, json.dumps(body, ensure_ascii=False), ntp_utc_iso()),
    )
