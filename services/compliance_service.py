"""Admin compliance, 3-way reconciliation, NPA buckets, Maker-Checker, Grievances, DPDP & CERT-In."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections import Counter
from datetime import datetime, timedelta

from peerquad.config import (
    CERT_IN_REPORT_HOURS,
    CLOUD_REGION,
    DPDP_BREACH_REPORT_HOURS,
    GRIEVANCE_ESCALATION_DAYS,
    GRIEVANCE_STATUTORY_MAX_DAYS,
    GRO_EMAIL,
    GRO_NAME,
    GRO_PHONE,
    PARTNER_NBFC_COR,
    PARTNER_NBFC_NAME,
    RBI_OMBUDSMAN_URL,
    ntp_utc_iso,
    ntp_utc_now,
)
from peerquad.services.audit_service import record_audit
from peerquad.services.ledger_service import get_ledger_integrity_summary


class ComplianceActionError(ValueError):
    """Raised on Maker-Checker, BOLA, or regulatory workflow violations."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def validate_explicit_lender_consent(approved_loan_ids: list[str] | None, loan_request_id: str) -> None:
    """
    Enforce RBI NBFC-P2P Master Directions (2024/2025):
    Lenders must explicitly select and approve each individual borrower request;
    blind algorithmic auto-allocation is prohibited.
    """
    if not approved_loan_ids or loan_request_id not in set(approved_loan_ids):
        raise ComplianceActionError(
            "EXPLICIT_LENDER_APPROVAL_REQUIRED",
            f"RBI NBFC-P2P Compliance: Lender must explicitly review and approve loan {loan_request_id} before matching.",
            422,
        )


def audit_anti_cug_compliance(conn: sqlite3.Connection) -> dict:
    """
    Verify open-marketplace lender eligibility (Anti-Closed User Group rule):
    Any KYC-verified Indian resident may lend; .ac.in/.edu checks apply only as borrower trust signals.
    """
    lenders = conn.execute(
        "SELECT id, college_name, acquisition_source FROM users WHERE role = 'LENDER' AND erased_at IS NULL"
    ).fetchall()
    total_lenders = len(lenders)
    warnings: list[str] = []

    top_source_share_pct = 0.0
    if total_lenders > 0:
        source_counts = Counter((r["acquisition_source"] or "UNKNOWN") for r in lenders)
        top_count = source_counts.most_common(1)[0][1]
        top_source_share_pct = round((top_count / total_lenders) * 100, 2)
        if total_lenders >= 5 and top_source_share_pct > 80.0:
            warnings.append(
                f"Single acquisition channel accounts for {top_source_share_pct}% of lenders; expand open retail onboarding to avoid CUG concentration."
            )

    return {
        "is_compliant": len(warnings) == 0,
        "lender_eligibility_policy": "OPEN_ANY_KYC_VERIFIED_INDIAN_RESIDENT",
        "campus_domain_role": "BORROWER_TRUST_SIGNAL_ONLY",
        "algorithmic_auto_invest": "PROHIBITED_EXPLICIT_SHORTLIST_ONLY",
        "active_lenders_count": total_lenders,
        "top_acquisition_share_pct": top_source_share_pct,
        "warnings": warnings,
    }


def run_three_way_reconciliation(
    conn: sqlite3.Connection,
    *,
    actor_id: str,
    actor_role: str,
    bank_lenders_escrow_paise: int | None = None,
    trustee_lenders_escrow_paise: int | None = None,
    bank_borrowers_escrow_paise: int | None = None,
    trustee_borrowers_escrow_paise: int | None = None,
) -> dict:
    """
    Compare (1) internal ledger_entries escrow net balances,
    (2) bank escrow statement feed, and (3) trustee payout report.
    Flags any mismatch > ₹0.00 (0 paise).
    """
    summary = get_ledger_integrity_summary(conn)
    l_esc = summary["lenders_escrow_balance_paise"]
    b_esc = summary["borrowers_escrow_balance_paise"]

    bank_l = l_esc if bank_lenders_escrow_paise is None else int(bank_lenders_escrow_paise)
    trst_l = l_esc if trustee_lenders_escrow_paise is None else int(trustee_lenders_escrow_paise)
    bank_b = b_esc if bank_borrowers_escrow_paise is None else int(bank_borrowers_escrow_paise)
    trst_b = b_esc if trustee_borrowers_escrow_paise is None else int(trustee_borrowers_escrow_paise)

    mismatch_l = max(abs(l_esc - bank_l), abs(l_esc - trst_l), abs(bank_l - trst_l))
    mismatch_b = max(abs(b_esc - bank_b), abs(b_esc - trst_b), abs(bank_b - trst_b))
    total_mismatch = mismatch_l + mismatch_b + abs(summary["imbalance_paise"])
    status = "MATCHED" if total_mismatch == 0 else "MISMATCH_ALERT"

    run_id = f"REC-{uuid.uuid4().hex[:10].upper()}"
    now_iso = ntp_utc_iso()
    conn.execute(
        """
        INSERT INTO reconciliation_runs (
            id, run_date, ledger_lenders_escrow_paise, bank_lenders_escrow_paise, trustee_lenders_escrow_paise,
            ledger_borrowers_escrow_paise, bank_borrowers_escrow_paise, trustee_borrowers_escrow_paise,
            mismatch_paise, status, notes, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            now_iso[:10],
            l_esc,
            bank_l,
            trst_l,
            b_esc,
            bank_b,
            trst_b,
            total_mismatch,
            status,
            "Automated 3-way reconciliation across ledger, bank escrow, and trustee.",
            now_iso,
        ),
    )

    if status == "MISMATCH_ALERT":
        create_security_incident(
            conn,
            incident_type="LEDGER_ESCROW_MISMATCH",
            severity="CRITICAL",
            summary=f"3-Way reconciliation mismatch of {total_mismatch} paise detected in {run_id}.",
            actor_id=actor_id,
        )

    record_audit(
        conn,
        actor_id=actor_id,
        actor_role=actor_role,
        action="THREE_WAY_RECONCILIATION",
        entity_type="RECONCILIATION",
        entity_id=run_id,
        to_state=status,
        metadata={"mismatch_paise": total_mismatch, "lenders_escrow_paise": l_esc, "borrowers_escrow_paise": b_esc},
    )
    return {
        "id": run_id,
        "status": status,
        "mismatch_paise": total_mismatch,
        "lenders_escrow": {"ledger": l_esc, "bank": bank_l, "trustee": trst_l},
        "borrowers_escrow": {"ledger": b_esc, "bank": bank_b, "trustee": trst_b},
        "created_at": now_iso,
    }


def get_public_npa_and_rbi_returns(conn: sqlite3.Connection) -> dict:
    """Compute public monthly NPA aging buckets (0-30, 31-60, 61-90, 90+ days) and quarterly RBI metrics."""
    now_date = ntp_utc_now().date()
    rows = conn.execute(
        "SELECT id, status, principal_paise, due_date, disbursed_at, repaid_at FROM loan_requests"
    ).fetchall()

    buckets = {
        "0-30": {"count": 0, "principal_paise": 0},
        "31-60": {"count": 0, "principal_paise": 0},
        "61-90": {"count": 0, "principal_paise": 0},
        "90+": {"count": 0, "principal_paise": 0},
    }
    outstanding_paise = 0
    disbursed_total_paise = 0
    closed_count = 0
    overdue_total_paise = 0

    for r in rows:
        p = int(r["principal_paise"])
        if r["status"] in ("DISBURSED", "OVERDUE", "REPAID"):
            disbursed_total_paise += p
        if r["status"] == "REPAID":
            closed_count += 1
        if r["status"] in ("DISBURSED", "OVERDUE"):
            outstanding_paise += p
        if r["status"] == "OVERDUE" and r["due_date"]:
            overdue_total_paise += p
            dpd = max(0, (now_date - datetime.fromisoformat(r["due_date"]).date()).days)
            if dpd <= 30:
                key = "0-30"
            elif dpd <= 60:
                key = "31-60"
            elif dpd <= 90:
                key = "61-90"
            else:
                key = "90+"
            buckets[key]["count"] += 1
            buckets[key]["principal_paise"] += p

    npa_90_plus_paise = buckets["90+"]["principal_paise"]
    npa_pct = round((npa_90_plus_paise / disbursed_total_paise) * 100, 2) if disbursed_total_paise > 0 else 0.0
    par_pct = round((overdue_total_paise / disbursed_total_paise) * 100, 2) if disbursed_total_paise > 0 else 0.0

    open_grievances = conn.execute("SELECT COUNT(*) AS cnt FROM grievance_tickets WHERE status != 'RESOLVED'").fetchone()["cnt"]
    total_grievances = conn.execute("SELECT COUNT(*) AS cnt FROM grievance_tickets").fetchone()["cnt"]

    acq_rows = conn.execute(
        "SELECT acquisition_source, COUNT(*) AS cnt FROM users WHERE role IN ('BORROWER', 'LENDER') GROUP BY acquisition_source"
    ).fetchall()

    return {
        "npa_buckets": buckets,
        "npa_90_plus_pct": npa_pct,
        "overdue_portfolio_pct": par_pct,
        "quarterly_rbi_return": {
            "partner_nbfc": PARTNER_NBFC_NAME,
            "cor": PARTNER_NBFC_COR,
            "total_disbursed_paise": disbursed_total_paise,
            "outstanding_paise": outstanding_paise,
            "closed_loans_count": closed_count,
            "grievances_total": int(total_grievances),
            "grievances_open": int(open_grievances),
            "leverage_ratio": 0.0,
            "lsp_fee_routing": "PARTNER_NBFC_ESCROW_LSP_INVOICE",
        },
        "acquisition_diversity": [dict(a) for a in acq_rows],
        "anti_cug_audit": audit_anti_cug_compliance(conn),
    }


def create_maker_request(
    conn: sqlite3.Connection,
    *,
    maker_id: str,
    action_type: str,
    target_id: str,
    payload: dict,
    reason: str,
) -> dict:
    """Create a privileged admin Maker request awaiting a different Checker admin."""
    req_id = f"MKC-{uuid.uuid4().hex[:8].upper()}"
    now_iso = ntp_utc_iso()
    conn.execute(
        """
        INSERT INTO maker_checker_requests (
            id, action_type, target_id, payload_json, reason, maker_id, checker_id, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, NULL, 'PENDING', ?)
        """,
        (req_id, action_type, target_id, json.dumps(payload), reason.strip(), maker_id, now_iso),
    )
    record_audit(
        conn,
        actor_id=maker_id,
        actor_role="ADMIN",
        action="MAKER_REQUEST_CREATED",
        entity_type="MAKER_CHECKER",
        entity_id=req_id,
        to_state="PENDING",
        metadata={"action_type": action_type, "target_id": target_id},
    )
    return {"id": req_id, "status": "PENDING", "maker_id": maker_id}


def decide_maker_request(
    conn: sqlite3.Connection,
    *,
    request_id: str,
    checker_id: str,
    decision: str,
) -> dict:
    """Enforce two-person Maker-Checker rule: checker_id MUST NOT equal maker_id."""
    if decision not in ("APPROVED", "REJECTED"):
        raise ComplianceActionError("INVALID_DECISION", "Decision must be APPROVED or REJECTED.", 400)
    req = conn.execute("SELECT * FROM maker_checker_requests WHERE id = ?", (request_id,)).fetchone()
    if req is None:
        raise ComplianceActionError("REQUEST_NOT_FOUND", "Maker-Checker request not found.", 404)
    if req["status"] != "PENDING":
        raise ComplianceActionError("ALREADY_DECIDED", f"Request already {req['status']}.", 422)
    if req["maker_id"] == checker_id:
        raise ComplianceActionError(
            "MAKER_CHECKER_SELF_APPROVAL_FORBIDDEN",
            "RBI IT Governance Violation: Admin Maker cannot approve or reject their own request (checker_id must differ from maker_id).",
            403,
        )

    now_iso = ntp_utc_iso()
    conn.execute(
        "UPDATE maker_checker_requests SET checker_id = ?, status = ?, decided_at = ? WHERE id = ?",
        (checker_id, decision, now_iso, request_id),
    )

    if decision == "APPROVED":
        payload = json.loads(req["payload_json"])
        if req["action_type"] == "KYC_OVERRIDE":
            conn.execute(
                "UPDATE users SET kyc_status = ? WHERE id = ?",
                (payload.get("kyc_status", "VERIFIED"), req["target_id"]),
            )
        elif req["action_type"] == "GRIEVANCE_CLOSE":
            conn.execute(
                "UPDATE grievance_tickets SET status = 'RESOLVED', resolved_at = ?, resolution_note = ? WHERE id = ?",
                (now_iso, payload.get("resolution_note", "Resolved via Maker-Checker"), req["target_id"]),
            )
        elif req["action_type"] == "FEE_CONFIG_UPDATE":
            conn.execute(
                """
                INSERT INTO platform_config (key, value, updated_at) VALUES ('fee_bps', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (str(payload.get("fee_bps", 300)), now_iso),
            )

    record_audit(
        conn,
        actor_id=checker_id,
        actor_role="ADMIN",
        action=f"MAKER_CHECKER_{decision}",
        entity_type="MAKER_CHECKER",
        entity_id=request_id,
        from_state="PENDING",
        to_state=decision,
        metadata={"maker_id": req["maker_id"], "action_type": req["action_type"]},
    )
    return {"id": request_id, "status": decision, "maker_id": req["maker_id"], "checker_id": checker_id}


def create_grievance(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    category: str,
    subject: str,
    description: str,
    created_at_override: str | None = None,
) -> dict:
    """File a customer grievance ticket tracked against RBI 21-day escalation / 30-day SLA."""
    ticket_id = f"GRV-{uuid.uuid4().hex[:8].upper()}"
    created_iso = created_at_override or ntp_utc_iso()
    conn.execute(
        """
        INSERT INTO grievance_tickets (
            id, user_id, category, subject, description, status, created_at
        ) VALUES (?, ?, ?, ?, ?, 'OPEN', ?)
        """,
        (ticket_id, user_id, category, subject.strip(), description.strip(), created_iso),
    )
    record_audit(
        conn,
        actor_id=user_id,
        actor_role="USER",
        action="GRIEVANCE_OPENED",
        entity_type="GRIEVANCE",
        entity_id=ticket_id,
        to_state="OPEN",
        metadata={"category": category, "gro": GRO_NAME},
    )
    return {
        "id": ticket_id,
        "status": "OPEN",
        "gro_contact": {"name": GRO_NAME, "email": GRO_EMAIL, "phone": GRO_PHONE, "rbi_ombudsman": RBI_OMBUDSMAN_URL},
    }


def sweep_grievance_sla(conn: sqlite3.Connection) -> dict:
    """Auto-escalate open grievances >= 21 days so statutory 30-day ceiling is never breached."""
    now = ntp_utc_now()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    tickets = conn.execute(
        "SELECT * FROM grievance_tickets WHERE status IN ('OPEN', 'IN_PROGRESS', 'ESCALATED_21D')"
    ).fetchall()

    escalated_ids = []
    breach_risk_ids = []
    for t in tickets:
        created = datetime.fromisoformat(t["created_at"].replace("Z", "+00:00"))
        age_days = (now - created).days
        if age_days >= GRIEVANCE_ESCALATION_DAYS and t["status"] in ("OPEN", "IN_PROGRESS"):
            conn.execute(
                "UPDATE grievance_tickets SET status = 'ESCALATED_21D', escalated_at = ? WHERE id = ?",
                (now_iso, t["id"]),
            )
            escalated_ids.append(t["id"])
            record_audit(
                conn,
                actor_id="SYSTEM_GRO_SLA",
                actor_role="SYSTEM",
                action="GRIEVANCE_AUTO_ESCALATED_21D",
                entity_type="GRIEVANCE",
                entity_id=t["id"],
                from_state=t["status"],
                to_state="ESCALATED_21D",
                metadata={"age_days": age_days, "statutory_ceiling_days": GRIEVANCE_STATUTORY_MAX_DAYS},
            )
        if age_days >= 27:
            breach_risk_ids.append(t["id"])

    return {"auto_escalated_ids": escalated_ids, "near_30d_ceiling_ids": breach_risk_ids}


def erase_user_personal_data(conn: sqlite3.Connection, *, user_id: str, actor_id: str, actor_role: str) -> dict:
    """
    DPDP Act 2023 Right to Erasure:
    Removes personal profile/contact details from active user tables while retaining legally
    mandated KYC & contract references in the access-restricted statutory archive vault.
    """
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        raise ComplianceActionError("USER_NOT_FOUND", "User not found.", 404)
    if user["erased_at"] is not None:
        return {"user_id": user_id, "status": "ALREADY_ERASED"}

    now = ntp_utc_now()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    retain_until = (now + timedelta(days=365 * 8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    vault_id = f"ARC-{uuid.uuid4().hex[:10].upper()}"

    conn.execute(
        """
        INSERT INTO archived_statutory_vault (id, original_user_id, kyc_summary_json, archived_reason, retain_until_utc, created_at)
        VALUES (?, ?, ?, 'DPDP_STATUTORY_PMLA_RBI_RETENTION', ?, ?)
        """,
        (
            vault_id,
            user_id,
            json.dumps(
                {
                    "pan_masked": user["pan_masked"],
                    "bank_account_masked": user["bank_account_masked"],
                    "kyc_status": user["kyc_status"],
                }
            ),
            retain_until,
            now_iso,
        ),
    )

    conn.execute(
        """
        UPDATE users
        SET full_name = ?,
            email = ?,
            dob = NULL,
            college_name = 'ERASED_DPDP',
            pan_encrypted = NULL,
            bank_account_encrypted = NULL,
            kyc_status = 'ERASED',
            erased_at = ?
        WHERE id = ?
        """,
        (f"Erased User ({user_id})", f"erased+{user_id}@dpdp.invalid", now_iso, user_id),
    )
    conn.execute("UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL", (now_iso, user_id))
    conn.execute("UPDATE consent_records SET withdrawn_at = ? WHERE user_id = ? AND withdrawn_at IS NULL", (now_iso, user_id))

    record_audit(
        conn,
        actor_id=actor_id,
        actor_role=actor_role,
        action="DPDP_RIGHT_TO_ERASURE",
        entity_type="USER",
        entity_id=user_id,
        to_state="ERASED",
        metadata={"statutory_vault_id": vault_id, "retain_until_utc": retain_until},
    )
    return {"user_id": user_id, "status": "ERASED", "statutory_vault_id": vault_id, "retain_until_utc": retain_until}


def create_security_incident(
    conn: sqlite3.Connection,
    *,
    incident_type: str,
    severity: str,
    summary: str,
    actor_id: str = "SYSTEM_SIEM",
) -> dict:
    """Log CERT-In (6-hour deadline) and DPDP Board (72-hour deadline) security incident."""
    inc_id = f"INC-{uuid.uuid4().hex[:8].upper()}"
    now = ntp_utc_now()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    cert_in_deadline = (now + timedelta(hours=CERT_IN_REPORT_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    dpdp_deadline = (now + timedelta(hours=DPDP_BREACH_REPORT_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn.execute(
        """
        INSERT INTO security_incidents (
            id, incident_type, severity, summary, cert_in_deadline_utc, dpdp_board_deadline_utc, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?)
        """,
        (inc_id, incident_type, severity, summary, cert_in_deadline, dpdp_deadline, now_iso),
    )
    record_audit(
        conn,
        actor_id=actor_id,
        actor_role="SYSTEM",
        action="SECURITY_INCIDENT_RAISED",
        entity_type="SECURITY_INCIDENT",
        entity_id=inc_id,
        to_state="OPEN",
        metadata={"incident_type": incident_type, "severity": severity, "cert_in_deadline_utc": cert_in_deadline},
    )
    return {"id": inc_id, "cert_in_deadline_utc": cert_in_deadline, "dpdp_board_deadline_utc": dpdp_deadline}


def export_auditor_and_bcp_bundle(conn: sqlite3.Connection) -> dict:
    """Generate read-only CISA IS Audit + RBI Inspection + Business Continuity Plan (BCP) backup servicer JSON bundle."""
    ledger_summary = get_ledger_integrity_summary(conn)
    npa_returns = get_public_npa_and_rbi_returns(conn)
    active_loans = [dict(r) for r in conn.execute("SELECT * FROM loan_requests ORDER BY created_at DESC").fetchall()]
    schedules = [dict(r) for r in conn.execute("SELECT * FROM repayment_installments ORDER BY due_date").fetchall()]
    consents = [dict(r) for r in conn.execute("SELECT * FROM consent_records ORDER BY consent_timestamp DESC").fetchall()]
    audits = [dict(r) for r in conn.execute("SELECT * FROM audit_logs ORDER BY created_at DESC LIMIT 200").fetchall()]
    recon = [dict(r) for r in conn.execute("SELECT * FROM reconciliation_runs ORDER BY created_at DESC LIMIT 20").fetchall()]
    incidents = [dict(r) for r in conn.execute("SELECT * FROM security_incidents ORDER BY created_at DESC").fetchall()]

    return {
        "generated_at_utc": ntp_utc_iso(),
        "data_residency_region": CLOUD_REGION,
        "partner_nbfc": {"name": PARTNER_NBFC_NAME, "cor": PARTNER_NBFC_COR},
        "ledger_integrity": ledger_summary,
        "npa_and_rbi_returns": npa_returns,
        "bcp_backup_servicer_portfolio": {
            "active_and_historical_loans": active_loans,
            "repayment_schedules": schedules,
        },
        "dpdp_consent_receipts": consents,
        "reconciliation_history": recon,
        "security_incidents": incidents,
        "recent_audit_logs": audits,
    }