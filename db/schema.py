"""SQLite schema for PeerQuad with integer paise, DB-level immutability triggers, and regulatory tables."""

from __future__ import annotations

import sqlite3

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('BORROWER', 'LENDER', 'ADMIN', 'AUDITOR')),
    full_name TEXT NOT NULL,
    dob TEXT,
    age_verified INTEGER NOT NULL DEFAULT 0,
    college_name TEXT,
    college_domain_verified INTEGER NOT NULL DEFAULT 0,
    acquisition_source TEXT NOT NULL DEFAULT 'CAMPUS_ORGANIC',
    password_hash TEXT NOT NULL,
    pan_encrypted TEXT,
    pan_masked TEXT,
    upi_vpa TEXT,
    bank_account_encrypted TEXT,
    bank_account_masked TEXT,
    bank_ifsc TEXT,
    penny_drop_verified INTEGER NOT NULL DEFAULT 0,
    kyc_tier TEXT NOT NULL DEFAULT 'TIER_2_BANK' CHECK (kyc_tier IN ('TIER_1_LIGHT', 'TIER_2_BANK', 'TIER_3_FULL')),
    kyc_status TEXT NOT NULL DEFAULT 'PENDING' CHECK (kyc_status IN ('PENDING', 'VERIFIED', 'REJECTED', 'ERASED')),
    external_p2p_exposure_paise INTEGER NOT NULL DEFAULT 0,
    ca_net_worth_paise INTEGER NOT NULL DEFAULT 0,
    ca_cert_expiry TEXT,
    cross_platform_certified_at TEXT,
    risk_declaration_signed_at TEXT,
    failed_login_count INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    erased_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS student_profiles (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE RESTRICT,
    academic_year INTEGER NOT NULL DEFAULT 1,
    student_id_ref TEXT,
    monthly_allowance_paise INTEGER NOT NULL DEFAULT 0,
    stipend_paise INTEGER NOT NULL DEFAULT 0,
    inflow_day_of_month INTEGER NOT NULL DEFAULT 5,
    on_time_repayments_count INTEGER NOT NULL DEFAULT 0,
    late_repayments_count INTEGER NOT NULL DEFAULT 0,
    campus_trust_score INTEGER NOT NULL DEFAULT 50,
    risk_grade TEXT NOT NULL DEFAULT 'C' CHECK (risk_grade IN ('A', 'B', 'C', 'D')),
    unlocked_limit_paise INTEGER NOT NULL DEFAULT 200000,
    aa_consent_verified INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS consent_records (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    purpose_code TEXT NOT NULL,
    notice_version TEXT NOT NULL,
    consent_text_summary TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'en-IN',
    consent_timestamp TEXT NOT NULL,
    ip_hash TEXT NOT NULL,
    withdrawn_at TEXT
);

CREATE TABLE IF NOT EXISTS otp_challenges (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    otp_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rate_limit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket_key TEXT NOT NULL,
    created_epoch INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    device_fingerprint TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    refresh_token_id TEXT NOT NULL,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS loan_requests (
    id TEXT PRIMARY KEY,
    borrower_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    purpose_category TEXT NOT NULL,
    purpose_note TEXT NOT NULL,
    principal_paise INTEGER NOT NULL CHECK (principal_paise > 0),
    funded_paise INTEGER NOT NULL DEFAULT 0 CHECK (funded_paise >= 0),
    tenure_days INTEGER NOT NULL CHECK (tenure_days > 0),
    apr_bps INTEGER NOT NULL CHECK (apr_bps >= 0),
    platform_fee_paise INTEGER NOT NULL CHECK (platform_fee_paise >= 0),
    interest_paise INTEGER NOT NULL CHECK (interest_paise >= 0),
    total_repayment_paise INTEGER NOT NULL CHECK (total_repayment_paise > 0),
    installment_count INTEGER NOT NULL DEFAULT 1 CHECK (installment_count BETWEEN 1 AND 6),
    preferred_repayment_day INTEGER NOT NULL DEFAULT 5,
    status TEXT NOT NULL CHECK (
        status IN (
            'REQUESTED', 'MATCHED', 'LENDER_APPROVED', 'ESIGNED',
            'ESCROW_FUNDED', 'DISBURSED', 'REPAID', 'OVERDUE', 'REFUNDED', 'CANCELLED'
        )
    ),
    lender_approved_at TEXT,
    borrower_esigned_at TEXT,
    all_parties_esigned_at TEXT,
    escrow_funded_at TEXT,
    disbursed_at TEXT,
    cooling_off_expires_at TEXT,
    autopay_mandate_status TEXT NOT NULL DEFAULT 'INACTIVE' CHECK (autopay_mandate_status IN ('INACTIVE', 'ACTIVE', 'REVOKED')),
    autopay_umrn TEXT,
    due_date TEXT,
    repaid_at TEXT,
    cancelled_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS loan_matches (
    id TEXT PRIMARY KEY,
    loan_request_id TEXT NOT NULL REFERENCES loan_requests(id) ON DELETE RESTRICT,
    lender_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    borrower_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    slice_paise INTEGER NOT NULL CHECK (slice_paise > 0),
    lender_approved_at TEXT,
    lender_esigned_at TEXT,
    status TEXT NOT NULL CHECK (
        status IN ('MATCHED', 'ESCROW_FUNDED', 'DISBURSED', 'REPAID', 'REFUNDED')
    ),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS escrow_instructions (
    id TEXT PRIMARY KEY,
    loan_request_id TEXT NOT NULL REFERENCES loan_requests(id) ON DELETE RESTRICT,
    match_id TEXT REFERENCES loan_matches(id) ON DELETE RESTRICT,
    escrow_account_type TEXT NOT NULL CHECK (escrow_account_type IN ('LENDERS_ESCROW', 'BORROWERS_ESCROW')),
    direction TEXT NOT NULL CHECK (
        direction IN (
            'INBOUND_FUNDING', 'OUTBOUND_DISBURSAL',
            'INBOUND_REPAYMENT', 'OUTBOUND_PAYOUT', 'T1_REFUND'
        )
    ),
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'SETTLED', 'T1_EXPIRED_FLAGGED', 'REFUNDED')),
    escrow_funded_at TEXT,
    settled_at TEXT,
    t1_deadline_at TEXT NOT NULL,
    bank_utr_ref TEXT NOT NULL,
    trustee_ref TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id TEXT PRIMARY KEY,
    transaction_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    loan_request_id TEXT REFERENCES loan_requests(id) ON DELETE RESTRICT,
    account_code TEXT NOT NULL,
    entry_type TEXT NOT NULL CHECK (entry_type IN ('DEBIT', 'CREDIT')),
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    narration TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS prevent_ledger_update
BEFORE UPDATE ON ledger_entries
BEGIN
    SELECT RAISE(ABORT, 'RBI Compliance Violation: ledger_entries is append-only; UPDATE forbidden.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_ledger_delete
BEFORE DELETE ON ledger_entries
BEGIN
    SELECT RAISE(ABORT, 'RBI Compliance Violation: ledger_entries is append-only; DELETE forbidden.');
END;

CREATE TABLE IF NOT EXISTS repayment_installments (
    id TEXT PRIMARY KEY,
    loan_request_id TEXT NOT NULL REFERENCES loan_requests(id) ON DELETE RESTRICT,
    installment_no INTEGER NOT NULL,
    due_date TEXT NOT NULL,
    principal_paise INTEGER NOT NULL,
    interest_paise INTEGER NOT NULL,
    fee_paise INTEGER NOT NULL,
    total_paise INTEGER NOT NULL,
    paid_paise INTEGER NOT NULL DEFAULT 0,
    reminder_stage TEXT NOT NULL DEFAULT 'NONE' CHECK (
        reminder_stage IN ('NONE', 'T_MINUS_3', 'T_MINUS_1', 'DUE_TODAY', 'OVERDUE')
    ),
    status TEXT NOT NULL CHECK (status IN ('SCHEDULED', 'PARTIAL', 'PAID', 'OVERDUE')),
    upi_intent_uri TEXT NOT NULL,
    paid_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    metadata_json TEXT NOT NULL,
    ntp_synced_utc TEXT NOT NULL,
    ip_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS prevent_audit_update
BEFORE UPDATE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'Security Violation: audit_logs is immutable; UPDATE forbidden.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_audit_delete
BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'Security Violation: audit_logs is immutable; DELETE forbidden.');
END;

CREATE TABLE IF NOT EXISTS maker_checker_requests (
    id TEXT PRIMARY KEY,
    action_type TEXT NOT NULL CHECK (
        action_type IN ('KYC_OVERRIDE', 'FEE_CONFIG_UPDATE', 'GRIEVANCE_CLOSE', 'RECON_ADJUSTMENT')
    ),
    target_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    maker_id TEXT NOT NULL REFERENCES users(id),
    checker_id TEXT REFERENCES users(id),
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED')),
    created_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS grievance_tickets (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    category TEXT NOT NULL,
    subject TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'IN_PROGRESS', 'ESCALATED_21D', 'RESOLVED')),
    escalated_at TEXT,
    resolved_at TEXT,
    resolution_note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS security_incidents (
    id TEXT PRIMARY KEY,
    incident_type TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')),
    summary TEXT NOT NULL,
    cert_in_deadline_utc TEXT NOT NULL,
    dpdp_board_deadline_utc TEXT NOT NULL,
    reported_to_cert_in_at TEXT,
    reported_to_dpdp_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'TRIAGED', 'REPORTED', 'CLOSED')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ict_security_logs (
    id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    actor_id TEXT,
    route TEXT,
    status_code INTEGER,
    details_json TEXT NOT NULL,
    region TEXT NOT NULL,
    retain_until_utc TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS prevent_ict_update
BEFORE UPDATE ON ict_security_logs
BEGIN
    SELECT RAISE(ABORT, 'CERT-In Violation: ict_security_logs is WORM append-only; UPDATE forbidden.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_ict_delete
BEFORE DELETE ON ict_security_logs
BEGIN
    SELECT RAISE(ABORT, 'CERT-In Violation: ict_security_logs is WORM append-only; DELETE forbidden.');
END;

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    response_status INTEGER NOT NULL,
    response_body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (key, endpoint, actor_id)
);

CREATE TABLE IF NOT EXISTS reconciliation_runs (
    id TEXT PRIMARY KEY,
    run_date TEXT NOT NULL,
    ledger_lenders_escrow_paise INTEGER NOT NULL,
    bank_lenders_escrow_paise INTEGER NOT NULL,
    trustee_lenders_escrow_paise INTEGER NOT NULL,
    ledger_borrowers_escrow_paise INTEGER NOT NULL,
    bank_borrowers_escrow_paise INTEGER NOT NULL,
    trustee_borrowers_escrow_paise INTEGER NOT NULL,
    mismatch_paise INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('MATCHED', 'MISMATCH_ALERT')),
    notes TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS archived_statutory_vault (
    id TEXT PRIMARY KEY,
    original_user_id TEXT NOT NULL,
    kyc_summary_json TEXT NOT NULL,
    archived_reason TEXT NOT NULL,
    retain_until_utc TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS platform_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

READ_ONLY_VIEWS_SQL = """
CREATE VIEW IF NOT EXISTS v_public_monthly_npa AS
SELECT
    CASE
        WHEN status = 'OVERDUE' AND CAST(julianday('now') - julianday(due_date) AS INTEGER) <= 30 THEN '0-30 days'
        WHEN status = 'OVERDUE' AND CAST(julianday('now') - julianday(due_date) AS INTEGER) BETWEEN 31 AND 60 THEN '31-60 days'
        WHEN status = 'OVERDUE' AND CAST(julianday('now') - julianday(due_date) AS INTEGER) BETWEEN 61 AND 90 THEN '61-90 days'
        WHEN status = 'OVERDUE' AND CAST(julianday('now') - julianday(due_date) AS INTEGER) > 90 THEN '90+ days'
        ELSE 'CURRENT'
    END AS aging_bucket,
    COUNT(*) AS loan_count,
    COALESCE(SUM(principal_paise), 0) AS principal_paise
FROM loan_requests
WHERE status IN ('DISBURSED', 'OVERDUE')
GROUP BY aging_bucket;

CREATE VIEW IF NOT EXISTS v_ledger_trial_balance AS
SELECT
    account_code,
    COALESCE(SUM(CASE WHEN entry_type = 'DEBIT' THEN amount_paise ELSE 0 END), 0) AS total_debits_paise,
    COALESCE(SUM(CASE WHEN entry_type = 'CREDIT' THEN amount_paise ELSE 0 END), 0) AS total_credits_paise
FROM ledger_entries
GROUP BY account_code;
"""


def ensure_schema_migrations(conn: sqlite3.Connection) -> None:
    """Safely add Milestone 2 columns to existing SQLite loan_requests tables if missing."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(loan_requests)").fetchall()}
    if not existing:
        return
    additions = {
        "cooling_off_expires_at": "TEXT",
        "autopay_mandate_status": "TEXT NOT NULL DEFAULT 'INACTIVE'",
        "autopay_umrn": "TEXT",
        "cancelled_at": "TEXT",
    }
    for col, col_def in additions.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE loan_requests ADD COLUMN {col} {col_def}")