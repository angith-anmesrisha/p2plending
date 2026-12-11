"""Dual Bank-Operated Escrow Orchestrator (LENDERS_ESCROW & BORROWERS_ESCROW) and T+1 settlement engine."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from peerquad.config import T_PLUS_1_SECONDS, ntp_utc_iso, ntp_utc_now
from peerquad.db.schema import ensure_schema_migrations
from peerquad.services.audit_service import record_audit
from peerquad.services.ledger_service import LedgerPosting, post_double_entry


class EscrowComplianceError(ValueError):
    """Raised on escrow segregation breach, missing disbursal gate, or invalid T+1 state."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


ALLOWED_ESCROW_DIRECTIONS = {
    "LENDERS_ESCROW": {"INBOUND_FUNDING", "OUTBOUND_DISBURSAL", "T1_REFUND"},
    "BORROWERS_ESCROW": {"INBOUND_REPAYMENT", "OUTBOUND_PAYOUT"},
}


def validate_escrow_segregation(escrow_account_type: str, direction: str) -> None:
    """Physically block cross-escrow mixing (e.g., LENDERS_ESCROW cannot pay repayments)."""
    if escrow_account_type not in ALLOWED_ESCROW_DIRECTIONS:
        raise EscrowComplianceError("INVALID_ESCROW_ACCOUNT", f"Unknown escrow account: {escrow_account_type}")
    if direction not in ALLOWED_ESCROW_DIRECTIONS[escrow_account_type]:
        raise EscrowComplianceError(
            "ESCROW_SEGREGATION_VIOLATION",
            f"RBI Hard Segregation Breach: {escrow_account_type} cannot execute {direction}.",
            422,
        )


def fund_lenders_escrow(
    conn: sqlite3.Connection,
    *,
    loan_request_id: str,
    actor_id: str,
    actor_role: str,
    idempotency_key: str,
    funded_at_override: str | None = None,
) -> dict:
    """
    Just-in-time funding: Only after loan is fully matched AND all parties e-signed,
    lender funds move into bank-operated LENDERS_ESCROW with a strict T+1 deadline.
    """
    loan = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_request_id,)).fetchone()
    if loan is None:
        raise EscrowComplianceError("LOAN_NOT_FOUND", "Loan request not found.", 404)
    if loan["status"] != "ESIGNED" or not loan["all_parties_esigned_at"]:
        raise EscrowComplianceError(
            "ESIGN_REQUIRED_BEFORE_ESCROW",
            "Just-in-time rule: Match and collect all-party e-Signatures before funding LENDERS_ESCROW.",
            422,
        )

    matches = conn.execute(
        "SELECT * FROM loan_matches WHERE loan_request_id = ? AND status = 'MATCHED'",
        (loan_request_id,),
    ).fetchall()
    if not matches:
        raise EscrowComplianceError("NO_MATCHES", "No active matches found to fund.", 422)

    now = datetime.fromisoformat(funded_at_override.replace("Z", "+00:00")) if funded_at_override else ntp_utc_now()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    t1_deadline = (now + timedelta(seconds=T_PLUS_1_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    instructions = []
    for m in matches:
        validate_escrow_segregation("LENDERS_ESCROW", "INBOUND_FUNDING")
        inst_id = f"ESC-{uuid.uuid4().hex[:10].upper()}"
        utr = f"UTRIN{uuid.uuid4().hex[:10].upper()}"
        trustee_ref = f"TRST-{uuid.uuid4().hex[:8].upper()}"
        conn.execute(
            """
            INSERT INTO escrow_instructions (
                id, loan_request_id, match_id, escrow_account_type, direction,
                amount_paise, status, escrow_funded_at, settled_at, t1_deadline_at,
                bank_utr_ref, trustee_ref, idempotency_key, created_at
            ) VALUES (?, ?, ?, 'LENDERS_ESCROW', 'INBOUND_FUNDING', ?, 'PENDING', ?, NULL, ?, ?, ?, ?, ?)
            """,
            (
                inst_id,
                loan_request_id,
                m["id"],
                int(m["slice_paise"]),
                now_iso,
                t1_deadline,
                utr,
                trustee_ref,
                f"{idempotency_key}:{m['id']}",
                now_iso,
            ),
        )
        post_double_entry(
            conn,
            idempotency_key=f"{idempotency_key}:{m['id']}",
            loan_request_id=loan_request_id,
            postings=[
                LedgerPosting(
                    account_code="BANK_LENDERS_ESCROW",
                    entry_type="DEBIT",
                    amount_paise=int(m["slice_paise"]),
                    narration=f"Just-in-time lender funding into LENDERS_ESCROW for {loan_request_id}",
                ),
                LedgerPosting(
                    account_code=f"LENDER_ESCROW_LIABILITY:{m['lender_id']}",
                    entry_type="CREDIT",
                    amount_paise=int(m["slice_paise"]),
                    narration=f"Trustee escrow liability awaiting T+1 disbursal ({m['id']})",
                ),
            ],
        )
        conn.execute("UPDATE loan_matches SET status = 'ESCROW_FUNDED' WHERE id = ?", (m["id"],))
        instructions.append(inst_id)

    conn.execute(
        "UPDATE loan_requests SET status = 'ESCROW_FUNDED', escrow_funded_at = ? WHERE id = ?",
        (now_iso, loan_request_id),
    )
    record_audit(
        conn,
        actor_id=actor_id,
        actor_role=actor_role,
        action="LENDERS_ESCROW_FUNDED",
        entity_type="LOAN_REQUEST",
        entity_id=loan_request_id,
        from_state="ESIGNED",
        to_state="ESCROW_FUNDED",
        metadata={"instruction_ids": instructions, "t1_deadline_at": t1_deadline},
    )
    return {
        "loan_request_id": loan_request_id,
        "status": "ESCROW_FUNDED",
        "escrow_funded_at": now_iso,
        "t1_deadline_at": t1_deadline,
        "instruction_ids": instructions,
    }


def verify_disbursal_hard_gates(conn: sqlite3.Connection, loan: sqlite3.Row) -> None:
    """Enforce mandatory RBI disbursal gates: lender_approved_at, all_parties_esigned_at, risk declaration."""
    if not loan["lender_approved_at"]:
        raise EscrowComplianceError(
            "DISBURSAL_GATE_LENDER_APPROVAL",
            "Disbursal blocked: lender_approved_at is missing.",
            422,
        )
    if not loan["all_parties_esigned_at"]:
        raise EscrowComplianceError(
            "DISBURSAL_GATE_ESIGN",
            "Disbursal blocked: all_parties_esigned_at is missing.",
            422,
        )
    if loan["status"] != "ESCROW_FUNDED":
        raise EscrowComplianceError(
            "DISBURSAL_GATE_ESCROW",
            f"Disbursal blocked: loan must be ESCROW_FUNDED (current: {loan['status']}).",
            422,
        )
    unsigned_lenders = conn.execute(
        """
        SELECT u.id FROM loan_matches lm
        JOIN users u ON u.id = lm.lender_id
        WHERE lm.loan_request_id = ? AND lm.status = 'ESCROW_FUNDED'
          AND u.risk_declaration_signed_at IS NULL
        """,
        (loan["id"],),
    ).fetchall()
    if unsigned_lenders:
        raise EscrowComplianceError(
            "DISBURSAL_GATE_RISK_DECLARATION",
            "Disbursal blocked: participating lender has not signed the mandatory risk declaration.",
            422,
        )


def disburse_from_lenders_escrow(
    conn: sqlite3.Connection,
    *,
    loan_request_id: str,
    actor_id: str,
    actor_role: str,
    idempotency_key: str,
) -> dict:
    """Settle LENDERS_ESCROW -> Borrower bank account + fixed upfront platform fee, creating repayment schedule."""
    ensure_schema_migrations(conn)
    loan = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_request_id,)).fetchone()
    if loan is None:
        raise EscrowComplianceError("LOAN_NOT_FOUND", "Loan request not found.", 404)

    verify_disbursal_hard_gates(conn, loan)
    validate_escrow_segregation("LENDERS_ESCROW", "OUTBOUND_DISBURSAL")

    now = ntp_utc_now()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    cooling_off_iso = (now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    due_dt = now + timedelta(days=int(loan["tenure_days"]))
    due_iso = due_dt.date().isoformat()

    principal = int(loan["principal_paise"])
    fee = int(loan["platform_fee_paise"])
    interest = int(loan["interest_paise"])
    total_repayment = int(loan["total_repayment_paise"])
    net_to_borrower = principal

    matches = conn.execute(
        "SELECT * FROM loan_matches WHERE loan_request_id = ? AND status = 'ESCROW_FUNDED'",
        (loan_request_id,),
    ).fetchall()

    # Settle pending inbound instructions in LENDERS_ESCROW
    conn.execute(
        """
        UPDATE escrow_instructions
        SET status = 'SETTLED', settled_at = ?
        WHERE loan_request_id = ? AND escrow_account_type = 'LENDERS_ESCROW'
          AND direction = 'INBOUND_FUNDING' AND status = 'PENDING'
        """,
        (now_iso, loan_request_id),
    )

    inst_id = f"ESC-{uuid.uuid4().hex[:10].upper()}"
    conn.execute(
        """
        INSERT INTO escrow_instructions (
            id, loan_request_id, match_id, escrow_account_type, direction,
            amount_paise, status, escrow_funded_at, settled_at, t1_deadline_at,
            bank_utr_ref, trustee_ref, idempotency_key, created_at
        ) VALUES (?, ?, NULL, 'LENDERS_ESCROW', 'OUTBOUND_DISBURSAL', ?, 'SETTLED', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            inst_id,
            loan_request_id,
            principal,
            loan["escrow_funded_at"],
            now_iso,
            (now + timedelta(seconds=T_PLUS_1_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            f"UTROUT{uuid.uuid4().hex[:10].upper()}",
            f"TRST-{uuid.uuid4().hex[:8].upper()}",
            idempotency_key,
            now_iso,
        ),
    )

    # Double-entry postings: clear lender escrow liabilities, move cash from LENDERS_ESCROW,
    # record principal receivable, upfront fixed platform fee receivable, and interest receivable.
    postings = [
        LedgerPosting(
            account_code="BANK_LENDERS_ESCROW",
            entry_type="CREDIT",
            amount_paise=principal,
            narration=f"Disbursement paid out of LENDERS_ESCROW for {loan_request_id}",
        ),
    ]
    for m in matches:
        postings.append(
            LedgerPosting(
                account_code=f"LENDER_ESCROW_LIABILITY:{m['lender_id']}",
                entry_type="DEBIT",
                amount_paise=int(m["slice_paise"]),
                narration=f"Release lender commitment into active loan {loan_request_id}",
            )
        )
        postings.append(
            LedgerPosting(
                account_code=f"LENDER_LOAN_ASSET:{m['lender_id']}",
                entry_type="DEBIT",
                amount_paise=int(m["slice_paise"]),
                narration=f"Lender principal asset on {loan_request_id}",
            )
        )
        postings.append(
            LedgerPosting(
                account_code=f"BORROWER_BANK_DISBURSAL:{loan['borrower_id']}",
                entry_type="CREDIT",
                amount_paise=int(m["slice_paise"]),
                narration=f"Borrower bank credit from match {m['id']}",
            )
        )

    if fee > 0:
        postings.extend(
            [
                LedgerPosting(
                    account_code=f"FEE_RECEIVABLE:{loan_request_id}",
                    entry_type="DEBIT",
                    amount_paise=fee,
                    narration=f"Fixed upfront 3% facilitation fee disclosed pre-contract on {loan_request_id}",
                ),
                LedgerPosting(
                    account_code="PLATFORM_FEE_REVENUE",
                    entry_type="CREDIT",
                    amount_paise=fee,
                    narration=f"Upfront fixed platform fee revenue (unlinked to repayment) on {loan_request_id}",
                ),
            ]
        )

    post_double_entry(
        conn,
        idempotency_key=idempotency_key,
        loan_request_id=loan_request_id,
        postings=postings,
    )

    conn.execute("UPDATE loan_matches SET status = 'DISBURSED' WHERE loan_request_id = ?", (loan_request_id,))
    conn.execute(
        """
        UPDATE loan_requests
        SET status = 'DISBURSED', disbursed_at = ?, cooling_off_expires_at = ?, due_date = ?
        WHERE id = ?
        """,
        (now_iso, cooling_off_iso, due_iso, loan_request_id),
    )

    # Create repayment installment(s) with UPI Intent Link
    inst_count = max(1, int(loan["installment_count"]) if "installment_count" in loan.keys() else 1)
    total_days = int(loan["tenure_days"])
    rem_prin, rem_int, rem_fee = principal, interest, fee
    created_installments = []
    first_upi_uri = ""

    for n in range(1, inst_count + 1):
        if n == inst_count:
            i_prin, i_int, i_fee = rem_prin, rem_int, rem_fee
            step_days = total_days
        else:
            i_prin = principal // inst_count
            i_int = interest // inst_count
            i_fee = fee // inst_count
            rem_prin -= i_prin
            rem_int -= i_int
            rem_fee -= i_fee
            step_days = max(15, (total_days * n) // inst_count)

        i_total = i_prin + i_int + i_fee
        i_due_iso = (now + timedelta(days=step_days)).date().isoformat()
        inst_rep_id = f"REP-{uuid.uuid4().hex[:10].upper()}"
        rupees_str = f"{i_total // 100}.{i_total % 100:02d}"
        upi_uri = (
            f"upi://pay?pa=borrowers.escrow@sahyognbfcp2p.in&pn=Sahyog%20Borrowers%20Escrow"
            f"&tr={loan_request_id}-{n}&tn=PeerQuad%20EMI%20{n}%20{loan_request_id}&am={rupees_str}&cu=INR"
        )
        if not first_upi_uri:
            first_upi_uri = upi_uri
        conn.execute(
            """
            INSERT INTO repayment_installments (
                id, loan_request_id, installment_no, due_date,
                principal_paise, interest_paise, fee_paise, total_paise,
                paid_paise, reminder_stage, status, upi_intent_uri, paid_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'NONE', 'SCHEDULED', ?, NULL)
            """,
            (
                inst_rep_id,
                loan_request_id,
                n,
                i_due_iso,
                i_prin,
                i_int,
                i_fee,
                i_total,
                upi_uri,
            ),
        )
        created_installments.append({"id": inst_rep_id, "installment_no": n, "due_date": i_due_iso, "total_paise": i_total})

    record_audit(
        conn,
        actor_id=actor_id,
        actor_role=actor_role,
        action="LOAN_DISBURSED",
        entity_type="LOAN_REQUEST",
        entity_id=loan_request_id,
        from_state="ESCROW_FUNDED",
        to_state="DISBURSED",
        metadata={
            "net_disbursed_paise": net_to_borrower,
            "fixed_fee_paise": fee,
            "cooling_off_expires_at": cooling_off_iso,
            "due_date": due_iso,
            "installment_count": inst_count,
            "disbursal_instruction_id": inst_id,
        },
    )
    return {
        "loan_request_id": loan_request_id,
        "status": "DISBURSED",
        "disbursed_at": now_iso,
        "cooling_off_expires_at": cooling_off_iso,
        "due_date": due_iso,
        "installment_count": inst_count,
        "installments": created_installments,
        "upi_intent_uri": first_upi_uri,
    }


def sweep_t1_expiries(conn: sqlite3.Connection, *, as_of_utc: str | None = None, actor_id: str = "SYSTEM_T1_WORKER") -> dict:
    """
    Detect any unsettled escrow instruction older than T+1 bank working day.
    Flags instruction as T1_EXPIRED_FLAGGED and executes automated T1_REFUND back to lender.
    """
    ref_dt = datetime.fromisoformat(as_of_utc.replace("Z", "+00:00")) if as_of_utc else ntp_utc_now()
    ref_iso = ref_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    expired_rows = conn.execute(
        """
        SELECT * FROM escrow_instructions
        WHERE status = 'PENDING' AND t1_deadline_at < ?
        """,
        (ref_iso,),
    ).fetchall()

    flagged_ids: list[str] = []
    refunded_ids: list[str] = []

    for row in expired_rows:
        conn.execute(
            "UPDATE escrow_instructions SET status = 'T1_EXPIRED_FLAGGED' WHERE id = ?",
            (row["id"],),
        )
        flagged_ids.append(row["id"])

        if row["escrow_account_type"] == "LENDERS_ESCROW" and row["direction"] == "INBOUND_FUNDING":
            validate_escrow_segregation("LENDERS_ESCROW", "T1_REFUND")
            match = conn.execute("SELECT * FROM loan_matches WHERE id = ?", (row["match_id"],)).fetchone()
            lender_id = match["lender_id"] if match else "UNKNOWN_LENDER"
            refund_id = f"ESC-{uuid.uuid4().hex[:10].upper()}"
            idem = f"T1-REFUND:{row['id']}"
            conn.execute(
                """
                INSERT INTO escrow_instructions (
                    id, loan_request_id, match_id, escrow_account_type, direction,
                    amount_paise, status, escrow_funded_at, settled_at, t1_deadline_at,
                    bank_utr_ref, trustee_ref, idempotency_key, created_at
                ) VALUES (?, ?, ?, 'LENDERS_ESCROW', 'T1_REFUND', ?, 'REFUNDED', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    refund_id,
                    row["loan_request_id"],
                    row["match_id"],
                    int(row["amount_paise"]),
                    row["escrow_funded_at"],
                    ref_iso,
                    row["t1_deadline_at"],
                    f"UTRREF{uuid.uuid4().hex[:9].upper()}",
                    f"TRST-{uuid.uuid4().hex[:8].upper()}",
                    idem,
                    ref_iso,
                ),
            )
            post_double_entry(
                conn,
                idempotency_key=idem,
                loan_request_id=row["loan_request_id"],
                postings=[
                    LedgerPosting(
                        account_code=f"LENDER_ESCROW_LIABILITY:{lender_id}",
                        entry_type="DEBIT",
                        amount_paise=int(row["amount_paise"]),
                        narration=f"Automated T+1 cutoff refund to verified lender bank ({row['id']})",
                    ),
                    LedgerPosting(
                        account_code="BANK_LENDERS_ESCROW",
                        entry_type="CREDIT",
                        amount_paise=int(row["amount_paise"]),
                        narration=f"T+1 escrow refund payout from LENDERS_ESCROW ({refund_id})",
                    ),
                ],
            )
            if match:
                conn.execute("UPDATE loan_matches SET status = 'REFUNDED' WHERE id = ?", (match["id"],))
            conn.execute(
                "UPDATE loan_requests SET status = 'REFUNDED' WHERE id = ? AND status IN ('MATCHED', 'ESIGNED', 'ESCROW_FUNDED')",
                (row["loan_request_id"],),
            )
            refunded_ids.append(refund_id)
            record_audit(
                conn,
                actor_id=actor_id,
                actor_role="SYSTEM",
                action="T1_ESCROW_AUTO_REFUND",
                entity_type="ESCROW_INSTRUCTION",
                entity_id=row["id"],
                from_state="PENDING",
                to_state="REFUNDED",
                metadata={"refund_instruction_id": refund_id, "amount_paise": int(row["amount_paise"])},
            )

    return {
        "checked_at_utc": ref_iso,
        "expired_flagged_count": len(flagged_ids),
        "flagged_instruction_ids": flagged_ids,
        "auto_refunded_ids": refunded_ids,
    }