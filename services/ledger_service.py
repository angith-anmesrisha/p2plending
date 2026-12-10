"""Append-only double-entry ledger service using integer paise."""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass

from peerquad.config import ntp_utc_iso


@dataclass(frozen=True)
class LedgerPosting:
    account_code: str
    entry_type: str  # 'DEBIT' or 'CREDIT'
    amount_paise: int
    narration: str


def post_double_entry(
    conn: sqlite3.Connection,
    *,
    idempotency_key: str,
    loan_request_id: str | None,
    postings: list[LedgerPosting],
    transaction_id: str | None = None,
) -> str:
    """
    Insert balanced DEBIT and CREDIT rows into ledger_entries inside an active transaction.
    Enforces: integer paise > 0 and SUM(DEBIT) == SUM(CREDIT).
    """
    if not idempotency_key:
        raise ValueError("idempotency_key is mandatory for all ledger postings.")
    if len(postings) < 2:
        raise ValueError("Double-entry posting requires at least 2 legs.")

    total_debits = 0
    total_credits = 0
    for p in postings:
        if not isinstance(p.amount_paise, int) or isinstance(p.amount_paise, bool) or p.amount_paise <= 0:
            raise ValueError(f"Invalid integer paise amount: {p.amount_paise}")
        if p.entry_type == "DEBIT":
            total_debits += p.amount_paise
        elif p.entry_type == "CREDIT":
            total_credits += p.amount_paise
        else:
            raise ValueError(f"Invalid entry_type: {p.entry_type}")

    if total_debits != total_credits:
        raise ValueError(
            f"Unbalanced ledger transaction rejected: debits={total_debits} != credits={total_credits}"
        )

    tx_id = transaction_id or f"TXN-{uuid.uuid4().hex[:12].upper()}"
    now_iso = ntp_utc_iso()

    for p in postings:
        entry_id = f"LED-{uuid.uuid4().hex[:12].upper()}"
        conn.execute(
            """
            INSERT INTO ledger_entries (
                id, transaction_id, idempotency_key, loan_request_id,
                account_code, entry_type, amount_paise, narration, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                tx_id,
                idempotency_key,
                loan_request_id,
                p.account_code,
                p.entry_type,
                p.amount_paise,
                p.narration,
                now_iso,
            ),
        )
    return tx_id


def get_ledger_integrity_summary(conn: sqlite3.Connection) -> dict:
    """Compute global debit vs credit totals and net escrow balances from ledger_entries."""
    totals = conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN entry_type = 'DEBIT' THEN amount_paise ELSE 0 END), 0) AS total_debits,
            COALESCE(SUM(CASE WHEN entry_type = 'CREDIT' THEN amount_paise ELSE 0 END), 0) AS total_credits,
            COUNT(*) AS entry_count
        FROM ledger_entries
        """
    ).fetchone()

    def _net_asset_balance(account_code: str) -> int:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN entry_type = 'DEBIT' THEN amount_paise ELSE 0 END), 0)
                - COALESCE(SUM(CASE WHEN entry_type = 'CREDIT' THEN amount_paise ELSE 0 END), 0) AS bal
            FROM ledger_entries
            WHERE account_code = ?
            """,
            (account_code,),
        ).fetchone()
        return int(row["bal"])

    trial_rows = conn.execute(
        "SELECT account_code, total_debits_paise, total_credits_paise FROM v_ledger_trial_balance ORDER BY account_code"
    ).fetchall()

    total_debits = int(totals["total_debits"])
    total_credits = int(totals["total_credits"])
    return {
        "total_debits_paise": total_debits,
        "total_credits_paise": total_credits,
        "imbalance_paise": total_debits - total_credits,
        "is_zero_sum": total_debits == total_credits,
        "entry_count": int(totals["entry_count"]),
        "lenders_escrow_balance_paise": _net_asset_balance("BANK_LENDERS_ESCROW"),
        "borrowers_escrow_balance_paise": _net_asset_balance("BANK_BORROWERS_ESCROW"),
        "trial_balance": [dict(r) for r in trial_rows],
    }
