"""Loan origination, marketplace matching, e-Sign, cooling-off exit, autopay mandates, and pro-rata repayment servicing."""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from datetime import date, datetime, timedelta

from peerquad.config import (
    ALLOWED_TRANSITIONS,
    FIXED_PLATFORM_FEE_BPS,
    LOAN_PURPOSE_CATEGORIES,
    MIN_LENDER_SLICE_PAISE,
    PARTNER_NBFC_NAME,
    T_PLUS_1_SECONDS,
    ntp_utc_iso,
    ntp_utc_now,
)
from peerquad.db.schema import ensure_schema_migrations
from peerquad.services.audit_service import record_audit
from peerquad.services.compliance_service import validate_explicit_lender_consent
from peerquad.services.escrow_service import validate_escrow_segregation
from peerquad.services.ledger_service import LedgerPosting, post_double_entry
from peerquad.services.limits_service import (
    LimitViolationError,
    validate_loan_request_limits,
    validate_match_limits,
)
from peerquad.services.trust_score_service import GRADE_APR_BPS, calculate_campus_trust_score


def calculate_loan_pricing(principal_paise: int, tenure_days: int, apr_bps: int) -> dict:
    """
    Compute fixed upfront platform fee (3%), lender interest, and total repayment using integer paise only.
    Never uses float arithmetic for INR.
    """
    platform_fee_paise = (principal_paise * FIXED_PLATFORM_FEE_BPS) // 10_000
    interest_paise = (principal_paise * apr_bps * tenure_days + (10_000 * 365 // 2)) // (10_000 * 365)
    total_repayment_paise = principal_paise + platform_fee_paise + interest_paise
    return {
        "principal_paise": principal_paise,
        "tenure_days": tenure_days,
        "apr_bps": apr_bps,
        "platform_fee_paise": platform_fee_paise,
        "interest_paise": interest_paise,
        "total_repayment_paise": total_repayment_paise,
    }


def _transition_loan(conn: sqlite3.Connection, loan_id: str, from_state: str, to_state: str) -> None:
    if to_state not in ALLOWED_TRANSITIONS.get(from_state, set()):
        raise LimitViolationError(
            "INVALID_STATE_TRANSITION",
            f"Cannot transition loan {loan_id} from {from_state} to {to_state}.",
            422,
        )


def create_loan_request(
    conn: sqlite3.Connection,
    *,
    borrower_id: str,
    purpose_category: str,
    purpose_note: str,
    principal_paise: int,
    tenure_days: int,
    preferred_repayment_day: int = 5,
    installment_count: int = 1,
    ip_address: str = "127.0.0.1",
) -> dict:
    """Create a validated student micro-loan request with transparent upfront pricing."""
    ensure_schema_migrations(conn)
    clean_purpose = purpose_category.strip()
    clean_note = purpose_note.strip()
    if clean_purpose not in LOAN_PURPOSE_CATEGORIES:
        raise LimitViolationError(
            "INVALID_PURPOSE",
            f"Unsupported loan reason '{clean_purpose}'. Choose one of the listed campus categories or 'Other'.",
            400,
        )
    if clean_purpose == "Other" and len(clean_note) < 4:
        raise LimitViolationError(
            "OTHER_REASON_REQUIRED",
            "Please specify a clear description in the note when selecting 'Other'.",
            400,
        )

    inst_cnt = max(1, min(3, int(installment_count)))
    if inst_cnt > 1 and tenure_days < 45:
        raise LimitViolationError(
            "EMI_TENURE_TOO_SHORT",
            "Split EMI installments (2 or 3) require a tenure of at least 45 days.",
            422,
        )

    validate_loan_request_limits(
        conn,
        borrower_id=borrower_id,
        principal_paise=principal_paise,
        tenure_days=tenure_days,
    )
    profile = conn.execute("SELECT * FROM student_profiles WHERE user_id = ?", (borrower_id,)).fetchone()
    grade = profile["risk_grade"] if profile else "C"
    apr_bps = GRADE_APR_BPS.get(grade, 2100)
    pricing = calculate_loan_pricing(principal_paise, tenure_days, apr_bps)

    loan_id = f"LN-{uuid.uuid4().hex[:8].upper()}"
    now_iso = ntp_utc_iso()
    conn.execute(
        """
        INSERT INTO loan_requests (
            id, borrower_id, purpose_category, purpose_note,
            principal_paise, funded_paise, tenure_days, apr_bps,
            platform_fee_paise, interest_paise, total_repayment_paise,
            installment_count, preferred_repayment_day, status, created_at
        ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, 'REQUESTED', ?)
        """,
        (
            loan_id,
            borrower_id,
            clean_purpose,
            clean_note,
            pricing["principal_paise"],
            tenure_days,
            apr_bps,
            pricing["platform_fee_paise"],
            pricing["interest_paise"],
            pricing["total_repayment_paise"],
            inst_cnt,
            max(1, min(28, int(preferred_repayment_day))),
            now_iso,
        ),
    )
    record_audit(
        conn,
        actor_id=borrower_id,
        actor_role="BORROWER",
        action="LOAN_REQUEST_CREATED",
        entity_type="LOAN_REQUEST",
        entity_id=loan_id,
        from_state=None,
        to_state="REQUESTED",
        metadata={**pricing, "purpose_category": clean_purpose, "installment_count": inst_cnt},
        ip_address=ip_address,
    )
    return {"id": loan_id, "status": "REQUESTED", "installment_count": inst_cnt, **pricing}


def match_loan_slice(
    conn: sqlite3.Connection,
    *,
    lender_id: str,
    loan_request_id: str,
    slice_paise: int,
    ip_address: str = "127.0.0.1",
) -> dict:
    """Match a lender's explicit slice (min ₹1,000) to a specific borrower loan request under RBI Limits Engine."""
    loan = validate_match_limits(
        conn,
        lender_id=lender_id,
        loan_request_id=loan_request_id,
        slice_paise=slice_paise,
    )
    now_iso = ntp_utc_iso()
    match_id = f"MCH-{uuid.uuid4().hex[:8].upper()}"
    conn.execute(
        """
        INSERT INTO loan_matches (
            id, loan_request_id, lender_id, borrower_id, slice_paise,
            lender_approved_at, lender_esigned_at, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, NULL, 'MATCHED', ?)
        """,
        (
            match_id,
            loan_request_id,
            lender_id,
            loan["borrower_id"],
            slice_paise,
            now_iso,
            now_iso,
        ),
    )

    new_funded = int(loan["funded_paise"]) + slice_paise
    fully_funded = new_funded == int(loan["principal_paise"])
    new_status = "LENDER_APPROVED" if fully_funded else "MATCHED"
    _transition_loan(conn, loan_request_id, loan["status"], new_status)

    conn.execute(
        """
        UPDATE loan_requests
        SET funded_paise = ?,
            status = ?,
            lender_approved_at = CASE WHEN ? THEN ? ELSE lender_approved_at END
        WHERE id = ?
        """,
        (new_funded, new_status, 1 if fully_funded else 0, now_iso, loan_request_id),
    )
    record_audit(
        conn,
        actor_id=lender_id,
        actor_role="LENDER",
        action="LOAN_SLICE_MATCHED",
        entity_type="LOAN_REQUEST",
        entity_id=loan_request_id,
        from_state=loan["status"],
        to_state=new_status,
        metadata={"match_id": match_id, "slice_paise": slice_paise, "fully_funded": fully_funded},
        ip_address=ip_address,
    )
    return {
        "match_id": match_id,
        "loan_request_id": loan_request_id,
        "slice_paise": slice_paise,
        "funded_paise": new_funded,
        "status": new_status,
    }


def esign_loan(
    conn: sqlite3.Connection,
    *,
    loan_request_id: str,
    actor_id: str,
    actor_role: str,
    ip_address: str = "127.0.0.1",
) -> dict:
    """Record timestamped click-wrap / Aadhaar e-Sign acceptance for borrower or matched lender."""
    loan = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_request_id,)).fetchone()
    if loan is None:
        raise LimitViolationError("LOAN_NOT_FOUND", "Loan request not found.", 404)
    if loan["status"] not in ("LENDER_APPROVED", "ESIGNED"):
        raise LimitViolationError(
            "LOAN_NOT_READY_FOR_ESIGN",
            f"Loan must be 100% funded (LENDER_APPROVED) before e-Sign (current: {loan['status']}).",
            422,
        )

    now_iso = ntp_utc_iso()
    if actor_role == "BORROWER":
        if loan["borrower_id"] != actor_id:
            raise LimitViolationError("FORBIDDEN", "Cannot e-Sign another borrower's loan.", 403)
        conn.execute("UPDATE loan_requests SET borrower_esigned_at = ? WHERE id = ?", (now_iso, loan_request_id))
    elif actor_role == "LENDER":
        match = conn.execute(
            "SELECT * FROM loan_matches WHERE loan_request_id = ? AND lender_id = ? AND status = 'MATCHED'",
            (loan_request_id, actor_id),
        ).fetchone()
        if match is None:
            raise LimitViolationError("FORBIDDEN", "Only matched lenders on this loan can e-Sign.", 403)
        conn.execute("UPDATE loan_matches SET lender_esigned_at = ? WHERE id = ?", (now_iso, match["id"]))
    else:
        raise LimitViolationError("FORBIDDEN", "Only borrower or matched lender can e-Sign.", 403)

    refreshed = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_request_id,)).fetchone()
    unsigned_lenders = conn.execute(
        "SELECT COUNT(*) AS cnt FROM loan_matches WHERE loan_request_id = ? AND lender_esigned_at IS NULL",
        (loan_request_id,),
    ).fetchone()
    all_signed = bool(refreshed["borrower_esigned_at"]) and int(unsigned_lenders["cnt"]) == 0

    new_status = refreshed["status"]
    if all_signed and refreshed["status"] == "LENDER_APPROVED":
        new_status = "ESIGNED"
        conn.execute(
            "UPDATE loan_requests SET status = 'ESIGNED', all_parties_esigned_at = ? WHERE id = ?",
            (now_iso, loan_request_id),
        )

    record_audit(
        conn,
        actor_id=actor_id,
        actor_role=actor_role,
        action="LOAN_ESIGNED",
        entity_type="LOAN_REQUEST",
        entity_id=loan_request_id,
        from_state=refreshed["status"],
        to_state=new_status,
        metadata={"all_parties_esigned": all_signed},
        ip_address=ip_address,
    )
    return {
        "loan_request_id": loan_request_id,
        "status": new_status,
        "all_parties_esigned": all_signed,
        "all_parties_esigned_at": now_iso if all_signed else None,
    }


def cancel_loan_cooling_off(
    conn: sqlite3.Connection,
    *,
    loan_request_id: str,
    actor_id: str,
    actor_role: str,
    idempotency_key: str,
    reason: str = "Borrower exercised 3-day RBI cooling-off look-up period exit",
    ip_address: str = "127.0.0.1",
) -> dict:
    """
    RBI Digital Lending 3-Day Cooling-Off / Look-Up Period Exit:
    Allows borrower to exit a disbursed loan within 72 hours of disbursal by returning
    exact principal with zero interest and zero prepayment penalty, reversing the uncollected
    platform facilitation fee and refunding lenders pro-rata via BORROWERS_ESCROW.
    """
    ensure_schema_migrations(conn)
    loan = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_request_id,)).fetchone()
    if loan is None:
        raise LimitViolationError("LOAN_NOT_FOUND", "Loan request not found.", 404)
    if actor_role == "BORROWER" and loan["borrower_id"] != actor_id:
        raise LimitViolationError("FORBIDDEN", "Cannot cancel another borrower's loan.", 403)
    if loan["status"] != "DISBURSED":
        raise LimitViolationError(
            "COOLING_OFF_INVALID_STATE",
            f"Cooling-off cancellation is only available for active DISBURSED loans (current: {loan['status']}).",
            422,
        )

    installments = conn.execute(
        "SELECT * FROM repayment_installments WHERE loan_request_id = ? ORDER BY installment_no ASC",
        (loan_request_id,),
    ).fetchall()
    already_paid = sum(int(i["paid_paise"]) for i in installments)
    if already_paid > 0:
        raise LimitViolationError(
            "COOLING_OFF_INSTALLMENT_ALREADY_PAID",
            "Cannot invoke cooling-off cancellation after an installment payment has already been settled.",
            422,
        )

    now = ntp_utc_now()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    disbursed_raw = loan["disbursed_at"]
    if not disbursed_raw:
        raise LimitViolationError("MISSING_DISBURSAL_TIMESTAMP", "Loan disbursal timestamp is missing.", 422)

    disbursed_dt = datetime.fromisoformat(disbursed_raw.replace("Z", "+00:00"))
    expires_raw = loan["cooling_off_expires_at"] if "cooling_off_expires_at" in loan.keys() else None
    expires_dt = (
        datetime.fromisoformat(expires_raw.replace("Z", "+00:00"))
        if expires_raw
        else disbursed_dt + timedelta(days=3)
    )
    if now > expires_dt:
        raise LimitViolationError(
            "COOLING_OFF_PERIOD_EXPIRED",
            f"The 3-day cooling-off window expired at {expires_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}. Use standard repayment instead.",
            422,
        )

    validate_escrow_segregation("BORROWERS_ESCROW", "INBOUND_REPAYMENT")
    validate_escrow_segregation("BORROWERS_ESCROW", "OUTBOUND_PAYOUT")

    principal = int(loan["principal_paise"])
    fee = int(loan["platform_fee_paise"])
    t1_deadline = (now + timedelta(seconds=T_PLUS_1_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    in_esc_id = f"ESC-{uuid.uuid4().hex[:10].upper()}"
    conn.execute(
        """
        INSERT INTO escrow_instructions (
            id, loan_request_id, match_id, escrow_account_type, direction,
            amount_paise, status, escrow_funded_at, settled_at, t1_deadline_at,
            bank_utr_ref, trustee_ref, idempotency_key, created_at
        ) VALUES (?, ?, NULL, 'BORROWERS_ESCROW', 'INBOUND_REPAYMENT', ?, 'SETTLED', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            in_esc_id,
            loan_request_id,
            principal,
            now_iso,
            now_iso,
            t1_deadline,
            f"UTRCOOLIN{uuid.uuid4().hex[:7].upper()}",
            f"TRST-{uuid.uuid4().hex[:8].upper()}",
            f"{idempotency_key}:COOLIN",
            now_iso,
        ),
    )

    out_esc_id = f"ESC-{uuid.uuid4().hex[:10].upper()}"
    conn.execute(
        """
        INSERT INTO escrow_instructions (
            id, loan_request_id, match_id, escrow_account_type, direction,
            amount_paise, status, escrow_funded_at, settled_at, t1_deadline_at,
            bank_utr_ref, trustee_ref, idempotency_key, created_at
        ) VALUES (?, ?, NULL, 'BORROWERS_ESCROW', 'OUTBOUND_PAYOUT', ?, 'SETTLED', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            out_esc_id,
            loan_request_id,
            principal,
            now_iso,
            now_iso,
            t1_deadline,
            f"UTRCOOLOUT{uuid.uuid4().hex[:6].upper()}",
            f"TRST-{uuid.uuid4().hex[:8].upper()}",
            f"{idempotency_key}:COOLOUT",
            now_iso,
        ),
    )

    postings: list[LedgerPosting] = [
        LedgerPosting(
            account_code="BANK_BORROWERS_ESCROW",
            entry_type="DEBIT",
            amount_paise=principal,
            narration=f"Cooling-off principal return received into BORROWERS_ESCROW ({loan_request_id})",
        ),
        LedgerPosting(
            account_code=f"BORROWER_REPAYMENT_CLEARING:{loan['borrower_id']}",
            entry_type="CREDIT",
            amount_paise=principal,
            narration=f"Cooling-off principal clearing credit ({loan_request_id})",
        ),
    ]

    matches = conn.execute(
        "SELECT * FROM loan_matches WHERE loan_request_id = ? AND status = 'DISBURSED' ORDER BY id",
        (loan_request_id,),
    ).fetchall()
    for m in matches:
        slice_amt = int(m["slice_paise"])
        postings.extend(
            [
                LedgerPosting(
                    account_code=f"LENDER_BANK_PAYOUT:{m['lender_id']}",
                    entry_type="DEBIT",
                    amount_paise=slice_amt,
                    narration=f"Cooling-off 100% principal refund to lender ({m['id']})",
                ),
                LedgerPosting(
                    account_code=f"LENDER_LOAN_ASSET:{m['lender_id']}",
                    entry_type="CREDIT",
                    amount_paise=slice_amt,
                    narration=f"Close lender loan asset on cooling-off exit ({m['id']})",
                ),
            ]
        )

    postings.extend(
        [
            LedgerPosting(
                account_code=f"BORROWER_REPAYMENT_CLEARING:{loan['borrower_id']}",
                entry_type="DEBIT",
                amount_paise=principal,
                narration=f"Clear cooling-off principal refund for {loan_request_id}",
            ),
            LedgerPosting(
                account_code="BANK_BORROWERS_ESCROW",
                entry_type="CREDIT",
                amount_paise=principal,
                narration=f"Outbound cooling-off principal refund from BORROWERS_ESCROW ({loan_request_id})",
            ),
        ]
    )

    if fee > 0:
        postings.extend(
            [
                LedgerPosting(
                    account_code="PLATFORM_FEE_REVENUE",
                    entry_type="DEBIT",
                    amount_paise=fee,
                    narration=f"Waive/reverse upfront platform fee on 3-day cooling-off cancellation ({loan_request_id})",
                ),
                LedgerPosting(
                    account_code=f"FEE_RECEIVABLE:{loan_request_id}",
                    entry_type="CREDIT",
                    amount_paise=fee,
                    narration=f"Reverse fee receivable on cooling-off cancellation ({loan_request_id})",
                ),
            ]
        )

    tx_id = post_double_entry(
        conn,
        idempotency_key=idempotency_key,
        loan_request_id=loan_request_id,
        postings=postings,
    )

    conn.execute(
        "UPDATE repayment_installments SET status = 'PAID', paid_at = ? WHERE loan_request_id = ?",
        (now_iso, loan_request_id),
    )
    conn.execute("UPDATE loan_matches SET status = 'REFUNDED' WHERE loan_request_id = ?", (loan_request_id,))
    conn.execute(
        """
        UPDATE loan_requests
        SET status = 'CANCELLED', cancelled_at = ?, autopay_mandate_status = 'REVOKED'
        WHERE id = ?
        """,
        (now_iso, loan_request_id),
    )

    record_audit(
        conn,
        actor_id=actor_id,
        actor_role=actor_role,
        action="LOAN_COOLING_OFF_CANCELLED",
        entity_type="LOAN_REQUEST",
        entity_id=loan_request_id,
        from_state="DISBURSED",
        to_state="CANCELLED",
        metadata={
            "principal_returned_paise": principal,
            "interest_charged_paise": 0,
            "fee_reversed_paise": fee,
            "ledger_tx_id": tx_id,
            "reason": reason,
        },
        ip_address=ip_address,
    )
    return {
        "loan_request_id": loan_request_id,
        "status": "CANCELLED",
        "principal_returned_paise": principal,
        "interest_charged_paise": 0,
        "fee_reversed_paise": fee,
        "ledger_tx_id": tx_id,
        "cancelled_at": now_iso,
    }


def configure_loan_autopay(
    conn: sqlite3.Connection,
    *,
    loan_request_id: str,
    actor_id: str,
    actor_role: str,
    action: str,
    ip_address: str = "127.0.0.1",
) -> dict:
    """Activate or revoke an eNACH / UPI Autopay debit mandate for scheduled installment collection."""
    ensure_schema_migrations(conn)
    clean_action = action.strip().upper()
    if clean_action not in ("ACTIVATE", "REVOKE"):
        raise LimitViolationError("INVALID_AUTOPAY_ACTION", "action must be 'ACTIVATE' or 'REVOKE'.", 400)

    loan = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_request_id,)).fetchone()
    if loan is None:
        raise LimitViolationError("LOAN_NOT_FOUND", "Loan request not found.", 404)
    if actor_role == "BORROWER" and loan["borrower_id"] != actor_id:
        raise LimitViolationError("FORBIDDEN", "Cannot modify autopay mandate for another borrower's loan.", 403)
    if loan["status"] not in ("ESIGNED", "ESCROW_FUNDED", "DISBURSED", "OVERDUE"):
        raise LimitViolationError(
            "AUTOPAY_INVALID_LOAN_STATE",
            f"Autopay mandate cannot be modified when loan is {loan['status']}.",
            422,
        )

    now_iso = ntp_utc_iso()
    if clean_action == "ACTIVATE":
        existing_umrn = loan["autopay_umrn"] if "autopay_umrn" in loan.keys() else None
        umrn = existing_umrn or f"UMRN00002612PQ{uuid.uuid4().hex[:8].upper()}"
        new_mandate_status = "ACTIVE"
        conn.execute(
            "UPDATE loan_requests SET autopay_mandate_status = 'ACTIVE', autopay_umrn = ? WHERE id = ?",
            (umrn, loan_request_id),
        )
        ip_hash = hashlib.sha256(ip_address.encode("utf-8")).hexdigest()[:24]
        conn.execute(
            """
            INSERT INTO consent_records (
                id, user_id, purpose_code, notice_version, consent_text_summary,
                language, consent_timestamp, ip_hash, withdrawn_at
            ) VALUES (?, ?, 'UPI_ENACH_AUTOPAY_MANDATE', 'DPDP-v2.0', ?, 'en-IN', ?, ?, NULL)
            """,
            (
                f"CNS-{uuid.uuid4().hex[:10].upper()}",
                loan["borrower_id"],
                f"Authorized eNACH/UPI Autopay auto-debit mandate ({umrn}) for loan {loan_request_id} installments.",
                now_iso,
                ip_hash,
            ),
        )
    else:
        umrn = loan["autopay_umrn"] if "autopay_umrn" in loan.keys() else None
        new_mandate_status = "REVOKED"
        conn.execute(
            "UPDATE loan_requests SET autopay_mandate_status = 'REVOKED' WHERE id = ?",
            (loan_request_id,),
        )
        conn.execute(
            """
            UPDATE consent_records
            SET withdrawn_at = ?
            WHERE user_id = ? AND purpose_code = 'UPI_ENACH_AUTOPAY_MANDATE' AND withdrawn_at IS NULL
            """,
            (now_iso, loan["borrower_id"]),
        )

    record_audit(
        conn,
        actor_id=actor_id,
        actor_role=actor_role,
        action=f"AUTOPAY_MANDATE_{new_mandate_status}",
        entity_type="LOAN_REQUEST",
        entity_id=loan_request_id,
        to_state=new_mandate_status,
        metadata={"autopay_umrn": umrn},
        ip_address=ip_address,
    )
    return {
        "loan_request_id": loan_request_id,
        "autopay_mandate_status": new_mandate_status,
        "autopay_umrn": umrn,
    }


def process_repayment(
    conn: sqlite3.Connection,
    *,
    loan_request_id: str,
    actor_id: str,
    actor_role: str,
    amount_paise: int,
    idempotency_key: str,
    ip_address: str = "127.0.0.1",
) -> dict:
    """
    Accept borrower repayment into BORROWERS_ESCROW, split pro-rata across multi-lenders
    (principal + interest), route facilitation fee to Partner NBFC-P2P escrow for invoiced
    LSP settlement, and trigger T+1 payout.
    """
    if not isinstance(amount_paise, int) or isinstance(amount_paise, bool) or amount_paise <= 0:
        raise LimitViolationError("INVALID_AMOUNT", "Repayment amount must be positive integer paise.", 400)

    loan = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_request_id,)).fetchone()
    if loan is None:
        raise LimitViolationError("LOAN_NOT_FOUND", "Loan request not found.", 404)
    if actor_role == "BORROWER" and loan["borrower_id"] != actor_id:
        raise LimitViolationError("FORBIDDEN", "Cannot repay another borrower's loan.", 403)
    if loan["status"] not in ("DISBURSED", "OVERDUE"):
        raise LimitViolationError("INVALID_REPAYMENT_STATE", f"Loan in status {loan['status']} cannot accept repayment.", 422)

    installments = conn.execute(
        "SELECT * FROM repayment_installments WHERE loan_request_id = ? ORDER BY installment_no ASC",
        (loan_request_id,),
    ).fetchall()
    if not installments:
        raise LimitViolationError("SCHEDULE_MISSING", "Repayment schedule missing.", 500)

    total_contract = sum(int(i["total_paise"]) for i in installments)
    total_already_paid = sum(int(i["paid_paise"]) for i in installments)
    remaining_due = total_contract - total_already_paid
    if amount_paise > remaining_due:
        raise LimitViolationError(
            "OVERPAYMENT_BLOCKED",
            f"Repayment {amount_paise} paise exceeds remaining due {remaining_due} paise.",
            422,
        )

    validate_escrow_segregation("BORROWERS_ESCROW", "INBOUND_REPAYMENT")
    validate_escrow_segregation("BORROWERS_ESCROW", "OUTBOUND_PAYOUT")

    now = ntp_utc_now()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    t1_deadline = (now + timedelta(seconds=T_PLUS_1_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Inbound repayment into BORROWERS_ESCROW
    in_esc_id = f"ESC-{uuid.uuid4().hex[:10].upper()}"
    conn.execute(
        """
        INSERT INTO escrow_instructions (
            id, loan_request_id, match_id, escrow_account_type, direction,
            amount_paise, status, escrow_funded_at, settled_at, t1_deadline_at,
            bank_utr_ref, trustee_ref, idempotency_key, created_at
        ) VALUES (?, ?, NULL, 'BORROWERS_ESCROW', 'INBOUND_REPAYMENT', ?, 'SETTLED', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            in_esc_id,
            loan_request_id,
            amount_paise,
            now_iso,
            now_iso,
            t1_deadline,
            f"UTRRPIN{uuid.uuid4().hex[:9].upper()}",
            f"TRST-{uuid.uuid4().hex[:8].upper()}",
            f"{idempotency_key}:IN",
            now_iso,
        ),
    )

    postings: list[LedgerPosting] = [
        LedgerPosting(
            account_code="BANK_BORROWERS_ESCROW",
            entry_type="DEBIT",
            amount_paise=amount_paise,
            narration=f"Borrower repayment received into BORROWERS_ESCROW for {loan_request_id}",
        ),
        LedgerPosting(
            account_code=f"BORROWER_REPAYMENT_CLEARING:{loan['borrower_id']}",
            entry_type="CREDIT",
            amount_paise=amount_paise,
            narration=f"Borrower repayment clearing credit ({loan_request_id})",
        ),
    ]

    # 2. Pro-rata allocation across Partner NBFC Fee Escrow, Principal, and Interest
    total_fee = int(loan["platform_fee_paise"])
    total_principal = int(loan["principal_paise"])
    total_interest = int(loan["interest_paise"])
    total_contract = int(loan["total_repayment_paise"])

    fee_share = (amount_paise * total_fee) // total_contract
    interest_share = (amount_paise * total_interest) // total_contract
    principal_share = amount_paise - fee_share - interest_share

    if fee_share > 0:
        postings.extend(
            [
                LedgerPosting(
                    account_code="NBFC_PARTNER_FEE_ESCROW",
                    entry_type="DEBIT",
                    amount_paise=fee_share,
                    narration=f"Route facilitation fee to {PARTNER_NBFC_NAME} escrow for invoiced LSP settlement ({loan_request_id})",
                ),
                LedgerPosting(
                    account_code=f"FEE_RECEIVABLE:{loan_request_id}",
                    entry_type="CREDIT",
                    amount_paise=fee_share,
                    narration=f"Clear Partner NBFC fee receivable on {loan_request_id}",
                ),
            ]
        )

    matches = conn.execute(
        "SELECT * FROM loan_matches WHERE loan_request_id = ? AND status IN ('DISBURSED', 'REPAID') ORDER BY id",
        (loan_request_id,),
    ).fetchall()

    lender_payout_total = principal_share + interest_share
    allocated_lender = 0
    lender_payouts = []
    for idx, m in enumerate(matches):
        if idx == len(matches) - 1:
            lender_amt = lender_payout_total - allocated_lender
            l_prin = principal_share - sum(p["principal_paise"] for p in lender_payouts)
            l_int = lender_amt - l_prin
        else:
            lender_amt = (lender_payout_total * int(m["slice_paise"])) // total_principal
            l_prin = (principal_share * int(m["slice_paise"])) // total_principal
            l_int = lender_amt - l_prin
            allocated_lender += lender_amt
        lender_payouts.append(
            {
                "match_id": m["id"],
                "lender_id": m["lender_id"],
                "total_paise": lender_amt,
                "principal_paise": l_prin,
                "interest_paise": l_int,
            }
        )
        if l_prin > 0:
            postings.extend(
                [
                    LedgerPosting(
                        account_code=f"LENDER_BANK_PAYOUT:{m['lender_id']}",
                        entry_type="DEBIT",
                        amount_paise=l_prin,
                        narration=f"Pro-rata principal payout to lender via BORROWERS_ESCROW ({m['id']})",
                    ),
                    LedgerPosting(
                        account_code=f"LENDER_LOAN_ASSET:{m['lender_id']}",
                        entry_type="CREDIT",
                        amount_paise=l_prin,
                        narration=f"Reduce lender principal asset on repayment ({m['id']})",
                    ),
                ]
            )
        if l_int > 0:
            postings.extend(
                [
                    LedgerPosting(
                        account_code=f"LENDER_BANK_PAYOUT:{m['lender_id']}",
                        entry_type="DEBIT",
                        amount_paise=l_int,
                        narration=f"Pro-rata interest payout to lender ({m['id']})",
                    ),
                    LedgerPosting(
                        account_code=f"LENDER_INTEREST_INCOME:{m['lender_id']}",
                        entry_type="CREDIT",
                        amount_paise=l_int,
                        narration=f"Lender interest earned ({loan_request_id})",
                    ),
                ]
            )

    postings.extend(
        [
            LedgerPosting(
                account_code=f"BORROWER_REPAYMENT_CLEARING:{loan['borrower_id']}",
                entry_type="DEBIT",
                amount_paise=amount_paise,
                narration=f"Clear BORROWERS_ESCROW payout for {loan_request_id}",
            ),
            LedgerPosting(
                account_code="BANK_BORROWERS_ESCROW",
                entry_type="CREDIT",
                amount_paise=amount_paise,
                narration=f"Automated T+1 outbound payout from BORROWERS_ESCROW ({loan_request_id})",
            ),
        ]
    )

    out_esc_id = f"ESC-{uuid.uuid4().hex[:10].upper()}"
    conn.execute(
        """
        INSERT INTO escrow_instructions (
            id, loan_request_id, match_id, escrow_account_type, direction,
            amount_paise, status, escrow_funded_at, settled_at, t1_deadline_at,
            bank_utr_ref, trustee_ref, idempotency_key, created_at
        ) VALUES (?, ?, NULL, 'BORROWERS_ESCROW', 'OUTBOUND_PAYOUT', ?, 'SETTLED', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            out_esc_id,
            loan_request_id,
            amount_paise,
            now_iso,
            now_iso,
            t1_deadline,
            f"UTRRPOUT{uuid.uuid4().hex[:8].upper()}",
            f"TRST-{uuid.uuid4().hex[:8].upper()}",
            f"{idempotency_key}:OUT",
            now_iso,
        ),
    )

    tx_id = post_double_entry(
        conn,
        idempotency_key=idempotency_key,
        loan_request_id=loan_request_id,
        postings=postings,
    )

    left_to_apply = amount_paise
    for inst in installments:
        if left_to_apply <= 0:
            break
        inst_rem = int(inst["total_paise"]) - int(inst["paid_paise"])
        if inst_rem <= 0:
            continue
        applied = min(left_to_apply, inst_rem)
        inst_new_paid = int(inst["paid_paise"]) + applied
        inst_fully_paid = inst_new_paid >= int(inst["total_paise"])
        conn.execute(
            "UPDATE repayment_installments SET paid_paise = ?, status = ?, paid_at = ? WHERE id = ?",
            (inst_new_paid, "PAID" if inst_fully_paid else "PARTIAL", now_iso if inst_fully_paid else None, inst["id"]),
        )
        left_to_apply -= applied

    new_paid = total_already_paid + amount_paise
    fully_paid = new_paid >= total_contract

    new_loan_status = loan["status"]
    if fully_paid:
        new_loan_status = "REPAID"
        conn.execute(
            "UPDATE loan_requests SET status = 'REPAID', repaid_at = ? WHERE id = ?",
            (now_iso, loan_request_id),
        )
        conn.execute("UPDATE loan_matches SET status = 'REPAID' WHERE loan_request_id = ?", (loan_request_id,))

        prof = conn.execute("SELECT * FROM student_profiles WHERE user_id = ?", (loan["borrower_id"],)).fetchone()
        b_user = conn.execute("SELECT * FROM users WHERE id = ?", (loan["borrower_id"],)).fetchone()
        if prof and b_user:
            was_late = loan["status"] == "OVERDUE"
            on_time = int(prof["on_time_repayments_count"]) + (0 if was_late else 1)
            late = int(prof["late_repayments_count"]) + (1 if was_late else 0)
            score_res = calculate_campus_trust_score(
                academic_year=int(prof["academic_year"]),
                college_domain_verified=bool(b_user["college_domain_verified"]),
                monthly_allowance_paise=int(prof["monthly_allowance_paise"]),
                stipend_paise=int(prof["stipend_paise"]),
                aa_consent_verified=bool(prof["aa_consent_verified"]),
                on_time_repayments_count=on_time,
                late_repayments_count=late,
            )
            conn.execute(
                """
                UPDATE student_profiles
                SET on_time_repayments_count = ?, late_repayments_count = ?,
                    campus_trust_score = ?, risk_grade = ?, unlocked_limit_paise = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (
                    on_time,
                    late,
                    score_res.score,
                    score_res.grade,
                    score_res.unlocked_limit_paise,
                    now_iso,
                    loan["borrower_id"],
                ),
            )

    record_audit(
        conn,
        actor_id=actor_id,
        actor_role=actor_role,
        action="LOAN_REPAYMENT_PROCESSED",
        entity_type="LOAN_REQUEST",
        entity_id=loan_request_id,
        from_state=loan["status"],
        to_state=new_loan_status,
        metadata={
            "amount_paise": amount_paise,
            "fully_paid": fully_paid,
            "ledger_tx_id": tx_id,
            "fee_routing": "NBFC_PARTNER_FEE_ESCROW",
            "pro_rata_payouts": lender_payouts,
        },
        ip_address=ip_address,
    )
    return {
        "loan_request_id": loan_request_id,
        "status": new_loan_status,
        "paid_paise": new_paid,
        "remaining_paise": total_contract - new_paid,
        "ledger_tx_id": tx_id,
        "pro_rata_payouts": lender_payouts,
    }


def evaluate_repayment_reminders(conn: sqlite3.Connection, *, as_of_date: str | None = None) -> dict:
    """Update automated reminder stages (T-3, T-1, DUE_TODAY, OVERDUE) and flag overdue loans."""
    ref_day = date.fromisoformat(as_of_date) if as_of_date else ntp_utc_now().date()
    rows = conn.execute(
        """
        SELECT ri.*, lr.status AS loan_status
        FROM repayment_installments ri
        JOIN loan_requests lr ON lr.id = ri.loan_request_id
        WHERE ri.status IN ('SCHEDULED', 'PARTIAL', 'OVERDUE')
          AND lr.status IN ('DISBURSED', 'OVERDUE')
        """
    ).fetchall()

    counts = {"T_MINUS_3": 0, "T_MINUS_1": 0, "DUE_TODAY": 0, "OVERDUE": 0, "NONE": 0}
    for r in rows:
        due = date.fromisoformat(r["due_date"])
        delta = (due - ref_day).days
        if delta < 0:
            stage = "OVERDUE"
            conn.execute("UPDATE repayment_installments SET reminder_stage = 'OVERDUE', status = 'OVERDUE' WHERE id = ?", (r["id"],))
            conn.execute("UPDATE loan_requests SET status = 'OVERDUE' WHERE id = ? AND status = 'DISBURSED'", (r["loan_request_id"],))
        elif delta == 0:
            stage = "DUE_TODAY"
            conn.execute("UPDATE repayment_installments SET reminder_stage = 'DUE_TODAY' WHERE id = ?", (r["id"],))
        elif delta == 1:
            stage = "T_MINUS_1"
            conn.execute("UPDATE repayment_installments SET reminder_stage = 'T_MINUS_1' WHERE id = ?", (r["id"],))
        elif delta <= 3:
            stage = "T_MINUS_3"
            conn.execute("UPDATE repayment_installments SET reminder_stage = 'T_MINUS_3' WHERE id = ?", (r["id"],))
        else:
            stage = "NONE"
        counts[stage] += 1
    return {"evaluated_on": ref_day.isoformat(), "reminder_counts": counts}


def run_autopay_collection_sweep(
    conn: sqlite3.Connection,
    *,
    as_of_date: str | None = None,
    actor_id: str = "SYSTEM_AUTOPAY",
    ip_address: str = "127.0.0.1",
) -> dict:
    """
    Execute scheduled eNACH / UPI Autopay auto-debits for installments due on or before as_of_date
    on loans with an ACTIVE autopay mandate, then evaluate reminder/DPD aging for remaining loans.
    """
    ensure_schema_migrations(conn)
    ref_day = date.fromisoformat(as_of_date) if as_of_date else ntp_utc_now().date()
    ref_iso = ref_day.isoformat()

    due_rows = conn.execute(
        """
        SELECT ri.*, lr.autopay_mandate_status, lr.autopay_umrn
        FROM repayment_installments ri
        JOIN loan_requests lr ON lr.id = ri.loan_request_id
        WHERE ri.status IN ('SCHEDULED', 'PARTIAL', 'OVERDUE')
          AND ri.due_date <= ?
          AND lr.status IN ('DISBURSED', 'OVERDUE')
          AND lr.autopay_mandate_status = 'ACTIVE'
        ORDER BY ri.due_date ASC, ri.installment_no ASC
        """,
        (ref_iso,),
    ).fetchall()

    debited = []
    total_collected_paise = 0

    for row in due_rows:
        rem_paise = int(row["total_paise"]) - int(row["paid_paise"])
        if rem_paise <= 0:
            continue
        idem = f"AUTOPAY:{row['loan_request_id']}:{row['id']}"
        rep_res = process_repayment(
            conn,
            loan_request_id=row["loan_request_id"],
            actor_id=actor_id,
            actor_role="SYSTEM",
            amount_paise=rem_paise,
            idempotency_key=idem,
            ip_address=ip_address,
        )
        total_collected_paise += rem_paise
        debited.append(
            {
                "loan_request_id": row["loan_request_id"],
                "installment_no": int(row["installment_no"]),
                "amount_paise": rem_paise,
                "autopay_umrn": row["autopay_umrn"],
                "new_loan_status": rep_res["status"],
            }
        )

    reminders = evaluate_repayment_reminders(conn, as_of_date=ref_iso)
    return {
        "evaluated_on": ref_iso,
        "auto_debited_count": len(debited),
        "auto_debited_total_paise": total_collected_paise,
        "debited_installments": debited,
        "reminders": reminders,
    }


def get_loan_detail_for_user(conn: sqlite3.Connection, *, loan_request_id: str, viewer_id: str, viewer_role: str) -> dict:
    """
    Fetch loan details enforcing BOLA (server-side ownership) and Asymmetric Privacy:
    Borrowers NEVER see lender personal identity or contact details.
    """
    ensure_schema_migrations(conn)
    loan = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_request_id,)).fetchone()
    if loan is None:
        raise LimitViolationError("LOAN_NOT_FOUND", "Loan request not found.", 404)

    matches = conn.execute("SELECT * FROM loan_matches WHERE loan_request_id = ? ORDER BY created_at", (loan_request_id,)).fetchall()
    matched_lender_ids = {m["lender_id"] for m in matches}

    is_owner = loan["borrower_id"] == viewer_id
    is_matched_lender = viewer_id in matched_lender_ids
    is_open_marketplace_lender = viewer_role == "LENDER" and loan["status"] in ("REQUESTED", "MATCHED")
    is_privileged = viewer_role in ("ADMIN", "AUDITOR")
    if not (is_owner or is_matched_lender or is_open_marketplace_lender or is_privileged):
        raise LimitViolationError("FORBIDDEN_BOLA", "Access denied: you do not own or participate in this loan.", 403)

    borrower = conn.execute(
        "SELECT id, full_name, college_name, pan_masked, kyc_status, acquisition_source FROM users WHERE id = ?",
        (loan["borrower_id"],),
    ).fetchone()
    profile = conn.execute("SELECT * FROM student_profiles WHERE user_id = ?", (loan["borrower_id"],)).fetchone()
    installments = conn.execute(
        "SELECT * FROM repayment_installments WHERE loan_request_id = ? ORDER BY installment_no ASC",
        (loan_request_id,),
    ).fetchall()
    escrows = conn.execute("SELECT * FROM escrow_instructions WHERE loan_request_id = ? ORDER BY created_at", (loan_request_id,)).fetchall()

    sanitized_matches = []
    for idx, m in enumerate(matches, start=1):
        m_dict = dict(m)
        if viewer_role == "BORROWER":
            m_dict["lender_id"] = f"ANON_PEER_LENDER_{idx}"
            m_dict["lender_label"] = f"Verified Peer Lender #{idx}"
        else:
            m_dict["lender_label"] = m_dict["lender_id"]
        sanitized_matches.append(m_dict)

    return {
        "loan": dict(loan),
        "borrower": dict(borrower) if borrower else None,
        "student_profile": dict(profile) if profile else None,
        "matches": sanitized_matches,
        "repayment_installment": dict(installments[0]) if installments else None,
        "repayment_installments": [dict(i) for i in installments],
        "escrow_instructions": [dict(e) for e in escrows],
    }


def build_recommended_shortlist(
    conn: sqlite3.Connection,
    *,
    lender_id: str,
    total_budget_paise: int,
    max_slice_per_loan_paise: int = 200_000,
    min_grade: str = "C",
) -> dict:
    """
    Step 1 of RBI-Compliant Shortlist Flow:
    Builds a non-binding candidate cart matching the lender's filter preferences without
    locking funds or creating matches until the lender explicitly reviews and confirms each borrower.
    """
    if not isinstance(total_budget_paise, int) or total_budget_paise < MIN_LENDER_SLICE_PAISE:
        raise LimitViolationError("INVALID_BUDGET", "Shortlist budget must be at least ₹1,000.", 422)

    grade_order = {"A": 1, "B": 2, "C": 3, "D": 4}
    max_rank = grade_order.get(min_grade.upper(), 3)

    open_loans = conn.execute(
        """
        SELECT lr.*, sp.risk_grade, sp.campus_trust_score, u.full_name AS borrower_name, u.college_name
        FROM loan_requests lr
        LEFT JOIN student_profiles sp ON sp.user_id = lr.borrower_id
        LEFT JOIN users u ON u.id = lr.borrower_id
        WHERE lr.status IN ('REQUESTED', 'MATCHED')
          AND lr.borrower_id != ?
          AND lr.funded_paise < lr.principal_paise
        ORDER BY sp.campus_trust_score DESC, lr.created_at ASC
        """,
        (lender_id,),
    ).fetchall()

    remaining_budget = total_budget_paise
    shortlist_items = []
    skipped = []
    slice_cap = max(MIN_LENDER_SLICE_PAISE, int(max_slice_per_loan_paise))

    for lr in open_loans:
        if remaining_budget < MIN_LENDER_SLICE_PAISE:
            break
        grade = lr["risk_grade"] or "C"
        if grade_order.get(grade, 4) > max_rank:
            continue
        needed = int(lr["principal_paise"]) - int(lr["funded_paise"])
        target_slice = min(remaining_budget, needed, slice_cap)
        if target_slice < MIN_LENDER_SLICE_PAISE:
            continue
        try:
            validate_match_limits(
                conn,
                lender_id=lender_id,
                loan_request_id=lr["id"],
                slice_paise=target_slice,
            )
            slice_pricing = calculate_loan_pricing(target_slice, int(lr["tenure_days"]), int(lr["apr_bps"]))
            shortlist_items.append(
                {
                    "loan_request_id": lr["id"],
                    "borrower_id": lr["borrower_id"],
                    "borrower_name": lr["borrower_name"] or lr["borrower_id"],
                    "college_name": lr["college_name"] or "Verified Institution",
                    "purpose_category": lr["purpose_category"],
                    "risk_grade": grade,
                    "campus_trust_score": lr["campus_trust_score"],
                    "tenure_days": int(lr["tenure_days"]),
                    "apr_bps": int(lr["apr_bps"]),
                    "recommended_slice_paise": target_slice,
                    "expected_interest_paise": slice_pricing["interest_paise"],
                }
            )
            remaining_budget -= target_slice
        except LimitViolationError as exc:
            skipped.append({"loan_request_id": lr["id"], "reason": exc.message})

    if not shortlist_items:
        raise LimitViolationError(
            "NO_ELIGIBLE_LOANS_FOUND",
            "No open borrower requests matched your budget/rating filters and RBI exposure caps.",
            422,
        )

    return {
        "mode": "PREVIEW_REQUIRES_EXPLICIT_APPROVAL",
        "shortlist_count": len(shortlist_items),
        "proposed_total_paise": total_budget_paise - remaining_budget,
        "unallocated_budget_paise": remaining_budget,
        "shortlist_items": shortlist_items,
        "skipped": skipped,
    }


def confirm_shortlist_matches(
    conn: sqlite3.Connection,
    *,
    lender_id: str,
    selections: list[dict],
    ip_address: str = "127.0.0.1",
) -> dict:
    """
    Step 2 of RBI-Compliant Shortlist Flow:
    Executes matches ONLY for individual borrower requests explicitly reviewed and selected by the lender.
    """
    if not selections:
        raise LimitViolationError("EMPTY_SELECTION", "Select at least one borrower loan to confirm.", 422)

    approved_ids = [str(item["loan_request_id"]) for item in selections if item.get("loan_request_id")]
    matched = []
    errors = []
    total_deployed = 0

    for item in selections:
        loan_id = str(item.get("loan_request_id", ""))
        slice_paise = int(item.get("slice_paise", 0))
        validate_explicit_lender_consent(approved_ids, loan_id)
        try:
            res = match_loan_slice(
                conn,
                lender_id=lender_id,
                loan_request_id=loan_id,
                slice_paise=slice_paise,
                ip_address=ip_address,
            )
            matched.append(res)
            total_deployed += slice_paise
        except LimitViolationError as exc:
            errors.append({"loan_request_id": loan_id, "reason": exc.message})

    if not matched:
        raise LimitViolationError(
            "SHORTLIST_CONFIRMATION_FAILED",
            errors[0]["reason"] if errors else "None of the selected loans could be matched.",
            422,
        )

    record_audit(
        conn,
        actor_id=lender_id,
        actor_role="LENDER",
        action="SHORTLIST_EXPLICITLY_CONFIRMED",
        entity_type="LENDER_SHORTLIST",
        entity_id=lender_id,
        to_state="MATCHED",
        metadata={"approved_loan_ids": [m["loan_request_id"] for m in matched], "total_deployed_paise": total_deployed},
        ip_address=ip_address,
    )

    return {
        "allocated_count": len(matched),
        "total_deployed_paise": total_deployed,
        "matches": matched,
        "skipped": errors,
    }


def auto_diversify_lender_portfolio(
    conn: sqlite3.Connection,
    *,
    lender_id: str,
    total_budget_paise: int,
    max_slice_per_loan_paise: int = 200_000,
    min_grade: str = "C",
    approved_loan_ids: list[str] | None = None,
    ip_address: str = "127.0.0.1",
) -> dict:
    """
    Backward-compatible entry point: blocks blind algorithmic allocation unless explicit
    per-borrower approved_loan_ids are supplied after previewing build_recommended_shortlist().
    """
    if not approved_loan_ids:
        raise LimitViolationError(
            "ALGORITHMIC_AUTO_INVEST_PROHIBITED",
            "RBI NBFC-P2P Master Directions prohibit blind algorithmic auto-invest. Generate a shortlist preview and submit explicit approved_loan_ids.",
            422,
        )

    preview = build_recommended_shortlist(
        conn,
        lender_id=lender_id,
        total_budget_paise=total_budget_paise,
        max_slice_per_loan_paise=max_slice_per_loan_paise,
        min_grade=min_grade,
    )
    approved_set = set(approved_loan_ids)
    explicit_selections = [
        {"loan_request_id": item["loan_request_id"], "slice_paise": item["recommended_slice_paise"]}
        for item in preview["shortlist_items"]
        if item["loan_request_id"] in approved_set
    ]
    return confirm_shortlist_matches(
        conn,
        lender_id=lender_id,
        selections=explicit_selections,
        ip_address=ip_address,
    )