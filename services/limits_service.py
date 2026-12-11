"""Real-time RBI, Progressive KYC & Campus Limits Engine (enforced server-side inside DB transactions)."""

from __future__ import annotations

import sqlite3
from datetime import date

from peerquad.config import (
    CAMPUS_MAX_BORROWER_CAP_PAISE,
    CAMPUS_MAX_TENURE_DAYS,
    CAMPUS_MIN_LOAN_PAISE,
    CAMPUS_MIN_TENURE_DAYS,
    KYC_TIER1_MAX_LOAN_PAISE,
    KYC_TIER2_MAX_LOAN_PAISE,
    KYC_TIER3_MAX_LOAN_PAISE,
    MIN_LENDER_SLICE_PAISE,
    RBI_AGGREGATE_BORROWER_CAP_PAISE,
    RBI_AGGREGATE_LENDER_CAP_PAISE,
    RBI_CA_CERT_THRESHOLD_PAISE,
    RBI_CA_MIN_NET_WORTH_PAISE,
    RBI_MAX_TENURE_DAYS,
    RBI_SINGLE_PAIR_CAP_PAISE,
    format_inr,
    ntp_utc_now,
)


class LimitViolationError(ValueError):
    """Raised when a transaction violates RBI NBFC-P2P, DPDP 18+, Progressive KYC, or campus limits."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def compute_age_years(dob_str: str, today: date | None = None) -> int:
    """Parse YYYY-MM-DD DOB and compute exact age in completed years."""
    try:
        born = date.fromisoformat(dob_str.strip())
    except Exception as exc:
        raise LimitViolationError("INVALID_DOB", "Date of birth must be in YYYY-MM-DD format.", 400) from exc
    ref = today or ntp_utc_now().date()
    return ref.year - born.year - ((ref.month, ref.day) < (born.month, born.day))


def enforce_adult_age_gate(dob_str: str) -> int:
    """Enforce DPDP Rules 2025 (Rule 10) & Indian Contract Act 18+ age gate."""
    age = compute_age_years(dob_str)
    if age < 18:
        raise LimitViolationError(
            "UNDERAGE_BLOCKED",
            "Registration blocked: Users under 18 years old cannot enter loan contracts or register without verifiable parental consent (DPDP Rule 10).",
            422,
        )
    return age


def validate_loan_request_limits(
    conn: sqlite3.Connection,
    *,
    borrower_id: str,
    principal_paise: int,
    tenure_days: int,
) -> None:
    """Validate borrower eligibility, tenure, progressive KYC tier, progressive cap, and RBI aggregate cap."""
    if not isinstance(principal_paise, int) or isinstance(principal_paise, bool):
        raise LimitViolationError("INVALID_AMOUNT", "Principal must be an integer in paise.", 400)
    if principal_paise < CAMPUS_MIN_LOAN_PAISE:
        raise LimitViolationError(
            "BELOW_MIN_TICKET",
            f"Minimum campus micro-loan is {format_inr(CAMPUS_MIN_LOAN_PAISE)}.",
            422,
        )
    if tenure_days > RBI_MAX_TENURE_DAYS:
        raise LimitViolationError(
            "RBI_TENURE_CAP_EXCEEDED",
            f"Tenure {tenure_days} days exceeds RBI 36-month ({RBI_MAX_TENURE_DAYS} days) maximum maturity.",
            422,
        )
    if tenure_days < CAMPUS_MIN_TENURE_DAYS or tenure_days > CAMPUS_MAX_TENURE_DAYS:
        raise LimitViolationError(
            "CAMPUS_TENURE_OUT_OF_RANGE",
            f"Campus micro-loan tenure must be between {CAMPUS_MIN_TENURE_DAYS} and {CAMPUS_MAX_TENURE_DAYS} days.",
            422,
        )

    user = conn.execute("SELECT * FROM users WHERE id = ?", (borrower_id,)).fetchone()
    if user is None:
        raise LimitViolationError("BORROWER_NOT_FOUND", "Borrower account not found.", 404)
    if user["role"] != "BORROWER":
        raise LimitViolationError("ROLE_MISMATCH", "Only verified student borrowers can request loans.", 403)
    if user["erased_at"] is not None:
        raise LimitViolationError("ACCOUNT_ERASED", "This account has been erased under DPDP.", 403)
    if not user["age_verified"] or (user["dob"] and compute_age_years(user["dob"]) < 18):
        raise LimitViolationError("UNDERAGE_BLOCKED", "18+ age verification is mandatory before borrowing.", 422)
    if user["kyc_status"] != "VERIFIED":
        raise LimitViolationError(
            "KYC_REQUIRED",
            "Complete Campus KYC (college email OTP, PAN, and UPI VPA or bank verification) before requesting a loan.",
            422,
        )
    if not user["cross_platform_certified_at"]:
        raise LimitViolationError(
            "SELF_CERTIFICATION_REQUIRED",
            "Sign the RBI cross-platform borrowing exposure self-certification before requesting a loan.",
            422,
        )

    active_row = conn.execute(
        """
        SELECT COALESCE(SUM(principal_paise), 0) AS active_principal
        FROM loan_requests
        WHERE borrower_id = ?
          AND status IN ('REQUESTED', 'MATCHED', 'LENDER_APPROVED', 'ESIGNED', 'ESCROW_FUNDED', 'DISBURSED', 'OVERDUE')
        """,
        (borrower_id,),
    ).fetchone()
    active_internal = int(active_row["active_principal"])

    # Progressive KYC Tier Gate
    kyc_tier = user["kyc_tier"] if "kyc_tier" in user.keys() and user["kyc_tier"] else "TIER_3_FULL"
    if kyc_tier == "TIER_1_LIGHT":
        if active_internal + principal_paise > KYC_TIER1_MAX_LOAN_PAISE:
            raise LimitViolationError(
                "KYC_TIER_UPGRADE_REQUIRED",
                f"Tier 1 Light KYC (Email + PAN + UPI) supports up to {format_inr(KYC_TIER1_MAX_LOAN_PAISE)}. Complete ₹1 Bank Penny-Drop (Tier 2) or Account Aggregator (Tier 3) to unlock higher limits.",
                422,
            )
    else:
        if not user["penny_drop_verified"]:
            raise LimitViolationError(
                "KYC_REQUIRED",
                "Complete ₹1 Bank Penny-Drop verification before requesting Tier 2/3 loans.",
                422,
            )
        if kyc_tier == "TIER_2_BANK" and active_internal + principal_paise > KYC_TIER2_MAX_LOAN_PAISE:
            raise LimitViolationError(
                "KYC_TIER_UPGRADE_REQUIRED",
                f"Tier 2 KYC (Bank Penny-Drop) supports up to {format_inr(KYC_TIER2_MAX_LOAN_PAISE)}. Complete Sahamati Account Aggregator & Aadhaar e-Sign (Tier 3) to unlock up to {format_inr(KYC_TIER3_MAX_LOAN_PAISE)}.",
                422,
            )

    profile = conn.execute("SELECT * FROM student_profiles WHERE user_id = ?", (borrower_id,)).fetchone()
    unlocked_cap = int(profile["unlocked_limit_paise"]) if profile else CAMPUS_MAX_BORROWER_CAP_PAISE
    effective_campus_cap = min(unlocked_cap, CAMPUS_MAX_BORROWER_CAP_PAISE)

    if active_internal + principal_paise > CAMPUS_MAX_BORROWER_CAP_PAISE:
        raise LimitViolationError(
            "CAMPUS_BORROWER_CAP_EXCEEDED",
            f"Exceeds {format_inr(CAMPUS_MAX_BORROWER_CAP_PAISE)} campus borrower cap (active: {format_inr(active_internal)}, requested: {format_inr(principal_paise)}).",
            422,
        )

    if active_internal + principal_paise > effective_campus_cap:
        raise LimitViolationError(
            "STARTER_TIER_CAP_EXCEEDED",
            f"Your current unlocked campus limit is {format_inr(effective_campus_cap)}. Repay active cycles on time to unlock higher limits up to {format_inr(CAMPUS_MAX_BORROWER_CAP_PAISE)}.",
            422,
        )

    external_exp = int(user["external_p2p_exposure_paise"] or 0)
    if active_internal + external_exp + principal_paise > RBI_AGGREGATE_BORROWER_CAP_PAISE:
        raise LimitViolationError(
            "RBI_AGGREGATE_BORROWER_CAP_EXCEEDED",
            "Exceeds RBI ₹10,00,000 aggregate borrower cap across platforms.",
            422,
        )


def validate_match_limits(
    conn: sqlite3.Connection,
    *,
    lender_id: str,
    loan_request_id: str,
    slice_paise: int,
) -> dict:
    """Enforce RBI & Campus limits inside serializable transaction before matching."""
    if not isinstance(slice_paise, int) or isinstance(slice_paise, bool) or slice_paise < MIN_LENDER_SLICE_PAISE:
        raise LimitViolationError(
            "INVALID_SLICE_AMOUNT",
            f"Lender funding slice must be at least {format_inr(MIN_LENDER_SLICE_PAISE)}.",
            422,
        )

    lender = conn.execute("SELECT * FROM users WHERE id = ?", (lender_id,)).fetchone()
    if lender is None:
        raise LimitViolationError("LENDER_NOT_FOUND", "Lender account not found.", 404)
    if lender["role"] != "LENDER":
        raise LimitViolationError("ROLE_MISMATCH", "Only verified lenders can fund loans.", 403)
    if not lender["age_verified"] or (lender["dob"] and compute_age_years(lender["dob"]) < 18):
        raise LimitViolationError("UNDERAGE_BLOCKED", "Lender must be 18+ verified.", 422)
    if lender["kyc_status"] != "VERIFIED" or not lender["penny_drop_verified"]:
        raise LimitViolationError("LENDER_KYC_REQUIRED", "Complete PAN & penny-drop bank verification before lending.", 422)
    if not lender["risk_declaration_signed_at"]:
        raise LimitViolationError(
            "RISK_DECLARATION_REQUIRED",
            "Mandatory RBI Lender Risk Declaration must be signed before approving any match.",
            422,
        )
    if not lender["cross_platform_certified_at"]:
        raise LimitViolationError(
            "SELF_CERTIFICATION_REQUIRED",
            "Sign the RBI cross-platform lending exposure self-certification before funding.",
            422,
        )

    loan = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_request_id,)).fetchone()
    if loan is None:
        raise LimitViolationError("LOAN_NOT_FOUND", "Loan request not found.", 404)
    if loan["status"] not in ("REQUESTED", "MATCHED"):
        raise LimitViolationError("LOAN_NOT_OPEN", f"Loan is in status {loan['status']} and cannot accept new matches.", 422)
    if loan["borrower_id"] == lender_id:
        raise LimitViolationError("SELF_LENDING_BLOCKED", "A participant cannot lend to themselves.", 422)

    remaining_needed = int(loan["principal_paise"]) - int(loan["funded_paise"])
    if slice_paise > remaining_needed:
        raise LimitViolationError(
            "OVER_FUNDING_BLOCKED",
            f"Slice {format_inr(slice_paise)} exceeds remaining funding needed ({format_inr(remaining_needed)}).",
            422,
        )

    # 1. Single Lender-to-Same-Borrower Cap (RBI ₹50,000 hard limit)
    pair_row = conn.execute(
        """
        SELECT COALESCE(SUM(lm.slice_paise), 0) AS pair_exposure
        FROM loan_matches lm
        JOIN loan_requests lr ON lr.id = lm.loan_request_id
        WHERE lm.lender_id = ? AND lm.borrower_id = ?
          AND lm.status IN ('MATCHED', 'ESCROW_FUNDED', 'DISBURSED')
          AND lr.status NOT IN ('REPAID', 'REFUNDED', 'CANCELLED')
        """,
        (lender_id, loan["borrower_id"]),
    ).fetchone()
    pair_exposure = int(pair_row["pair_exposure"])
    if pair_exposure + slice_paise > RBI_SINGLE_PAIR_CAP_PAISE:
        raise LimitViolationError(
            "RBI_SINGLE_PAIR_CAP_EXCEEDED",
            f"Blocked: Single lender-to-borrower exposure cannot exceed RBI's ₹50,000 hard cap (current: {format_inr(pair_exposure)}).",
            422,
        )

    # 2. Aggregate Lender Exposure Cap (RBI ₹50L max, > ₹10L requires valid non-expired CA net-worth cert >= ₹50L)
    lender_active_row = conn.execute(
        """
        SELECT COALESCE(SUM(lm.slice_paise), 0) AS total_exposure
        FROM loan_matches lm
        JOIN loan_requests lr ON lr.id = lm.loan_request_id
        WHERE lm.lender_id = ?
          AND lm.status IN ('MATCHED', 'ESCROW_FUNDED', 'DISBURSED')
          AND lr.status NOT IN ('REPAID', 'REFUNDED', 'CANCELLED')
        """,
        (lender_id,),
    ).fetchone()
    internal_lending = int(lender_active_row["total_exposure"])
    external_lending = int(lender["external_p2p_exposure_paise"] or 0)
    projected_total = internal_lending + external_lending + slice_paise

    if projected_total > RBI_AGGREGATE_LENDER_CAP_PAISE:
        raise LimitViolationError(
            "RBI_AGGREGATE_LENDER_CAP_EXCEEDED",
            "Blocked: Aggregate P2P lending across all platforms cannot exceed RBI's ₹50,00,000 cap.",
            422,
        )

    if projected_total > RBI_CA_CERT_THRESHOLD_PAISE:
        ca_nw = int(lender["ca_net_worth_paise"] or 0)
        ca_expiry = lender["ca_cert_expiry"]
        today_iso = ntp_utc_now().date().isoformat()
        if ca_nw < RBI_CA_MIN_NET_WORTH_PAISE or not ca_expiry or ca_expiry < today_iso:
            raise LimitViolationError(
                "CA_CERTIFICATE_REQUIRED",
                "Blocked: Lending above ₹10,00,000 across P2P platforms requires a valid, non-expired practising CA certificate verifying >= ₹50,00,000 net worth.",
                422,
            )

    return dict(loan)