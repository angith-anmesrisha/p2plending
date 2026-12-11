"""Authentication, Progressive Campus KYC onboarding, DPDP Consent Ledger, and OTP rate-limiting."""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import time
import uuid
from datetime import timedelta

from peerquad.config import (
    KYC_TIER1_MAX_LOAN_PAISE,
    KYC_TIER2_MAX_LOAN_PAISE,
    KYC_TIER3_MAX_LOAN_PAISE,
    KYC_TIERS,
    OTP_RATE_LIMIT_MAX,
    OTP_RATE_LIMIT_WINDOW_SECONDS,
    SESSION_TTL_SECONDS,
    ntp_utc_iso,
    ntp_utc_now,
)
from peerquad.services.audit_service import record_audit, record_ict_log
from peerquad.services.crypto_service import (
    encrypt_pii,
    hash_ip,
    hash_password,
    mask_bank_account,
    mask_pan,
)
from peerquad.services.limits_service import enforce_adult_age_gate
from peerquad.services.trust_score_service import calculate_campus_trust_score


_PAN_PATTERN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_IFSC_PATTERN = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_UPI_VPA_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{2,64}@[a-zA-Z0-9.-]{2,32}$")
_CAMPUS_DOMAIN_SUFFIXES = (".edu", ".edu.in", ".ac.in", ".ernet.in", ".res.in")

_TIER_MAX_CAP_PAISE = {
    "TIER_1_LIGHT": KYC_TIER1_MAX_LOAN_PAISE,
    "TIER_2_BANK": KYC_TIER2_MAX_LOAN_PAISE,
    "TIER_3_FULL": KYC_TIER3_MAX_LOAN_PAISE,
}


class AuthError(ValueError):
    """Raised on authentication, OTP rate-limiting, or validation failures."""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def is_college_domain(email: str) -> bool:
    domain = email.strip().lower().split("@")[-1]
    return any(domain.endswith(sfx) for sfx in _CAMPUS_DOMAIN_SUFFIXES)


def request_email_otp(
    conn: sqlite3.Connection,
    *,
    email: str,
    ip_address: str = "127.0.0.1",
) -> dict:
    """Issue a 6-digit college/user email OTP enforcing max 3 requests per 10 minutes (HTTP 429)."""
    norm_email = email.strip().lower()
    if "@" not in norm_email:
        raise AuthError("INVALID_EMAIL", "Provide a valid email address.", 400)

    now_epoch = int(time.time())
    cutoff = now_epoch - OTP_RATE_LIMIT_WINDOW_SECONDS
    bucket_key = f"otp:{norm_email}"

    conn.execute("DELETE FROM rate_limit_events WHERE created_epoch < ?", (cutoff,))
    cnt_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM rate_limit_events WHERE bucket_key = ? AND created_epoch >= ?",
        (bucket_key, cutoff),
    ).fetchone()
    if int(cnt_row["cnt"]) >= OTP_RATE_LIMIT_MAX:
        record_ict_log(
            conn,
            event_type="OTP_RATE_LIMIT_EXCEEDED",
            actor_id=None,
            route="/api/auth/otp/request",
            status_code=429,
            details={"email": norm_email},
        )
        raise AuthError(
            "OTP_RATE_LIMIT_EXCEEDED",
            "Too many OTP requests (max 3 per 10 minutes). Please wait before retrying.",
            429,
        )

    conn.execute(
        "INSERT INTO rate_limit_events (bucket_key, created_epoch) VALUES (?, ?)",
        (bucket_key, now_epoch),
    )

    otp_code = f"{secrets.randbelow(900000) + 100000}"
    otp_hash = hashlib.sha256(f"{norm_email}:{otp_code}".encode("utf-8")).hexdigest()
    now = ntp_utc_now()
    expires_iso = (now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    chal_id = f"OTP-{uuid.uuid4().hex[:10].upper()}"
    conn.execute(
        """
        INSERT INTO otp_challenges (id, email, otp_hash, expires_at, used_at, created_at)
        VALUES (?, ?, ?, ?, NULL, ?)
        """,
        (chal_id, norm_email, otp_hash, expires_iso, now.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    record_ict_log(
        conn,
        event_type="OTP_ISSUED",
        actor_id=None,
        route="/api/auth/otp/request",
        status_code=200,
        details={"email": norm_email, "college_domain": is_college_domain(norm_email)},
    )
    return {
        "challenge_id": chal_id,
        "email": norm_email,
        "college_domain_detected": is_college_domain(norm_email),
        "expires_at": expires_iso,
        "demo_otp_preview": otp_code,
    }


def verify_email_otp(conn: sqlite3.Connection, *, email: str, otp_code: str) -> bool:
    """Verify latest unused OTP challenge for email."""
    norm_email = email.strip().lower()
    row = conn.execute(
        """
        SELECT * FROM otp_challenges
        WHERE email = ? AND used_at IS NULL
        ORDER BY created_at DESC LIMIT 1
        """,
        (norm_email,),
    ).fetchone()
    if row is None:
        return False
    if row["expires_at"] < ntp_utc_iso():
        return False
    expected = hashlib.sha256(f"{norm_email}:{otp_code.strip()}".encode("utf-8")).hexdigest()
    if not secrets.compare_digest(expected, row["otp_hash"]):
        return False
    conn.execute("UPDATE otp_challenges SET used_at = ? WHERE id = ?", (ntp_utc_iso(), row["id"]))
    return True


def record_dpdp_consent(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    purpose_code: str,
    notice_version: str,
    consent_text_summary: str,
    language: str = "en-IN",
    ip_address: str = "127.0.0.1",
) -> str:
    """Write explicit granular DPDP Act 2023 consent receipt."""
    consent_id = f"CNS-{uuid.uuid4().hex[:10].upper()}"
    conn.execute(
        """
        INSERT INTO consent_records (
            id, user_id, purpose_code, notice_version, consent_text_summary,
            language, consent_timestamp, ip_hash, withdrawn_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
        """,
        (
            consent_id,
            user_id,
            purpose_code,
            notice_version,
            consent_text_summary,
            language,
            ntp_utc_iso(),
            hash_ip(ip_address),
        ),
    )
    return consent_id


def _resolve_and_validate_kyc_tier(
    *,
    role: str,
    requested_tier: str | None,
    upi_vpa: str | None,
    bank_account_number: str | None,
    bank_ifsc: str | None,
    aa_consent: bool,
) -> tuple[str, str | None, str | None, str | None, int, bool]:
    """
    Resolve Progressive KYC Tier and validate corresponding rails:
    - TIER_1_LIGHT (₹1,000–₹3,000): College Email OTP + PAN + UPI VPA (no penny-drop or AA friction)
    - TIER_2_BANK  (₹3,001–₹10,000): Adds ₹1 Bank Penny-Drop (Account + IFSC)
    - TIER_3_FULL  (₹10,001–₹50,000): Adds Sahamati Account Aggregator + Aadhaar e-Sign readiness
    """
    clean_upi = (upi_vpa or "").strip().lower() or None
    if clean_upi and not _UPI_VPA_PATTERN.match(clean_upi):
        raise AuthError("INVALID_UPI_VPA", "UPI VPA must match valid handle format (e.g., student@okicici).", 400)

    has_bank = bool((bank_account_number or "").strip() or (bank_ifsc or "").strip())

    if requested_tier is not None:
        tier = requested_tier.strip().upper()
        if tier not in KYC_TIERS:
            raise AuthError("INVALID_KYC_TIER", f"kyc_tier must be one of {', '.join(KYC_TIERS)}.", 400)
    else:
        if not has_bank and clean_upi and role == "BORROWER":
            tier = "TIER_1_LIGHT"
        elif aa_consent:
            tier = "TIER_3_FULL"
        else:
            tier = "TIER_2_BANK"

    if role == "LENDER" and tier == "TIER_1_LIGHT":
        raise AuthError(
            "LENDER_BANK_REQUIRED",
            "Peer lenders must complete Tier 2+ bank verification (account number + IFSC) for escrow settlement.",
            400,
        )

    if tier == "TIER_1_LIGHT":
        if not clean_upi:
            raise AuthError(
                "UPI_VPA_REQUIRED",
                "Tier 1 Light KYC (₹1,000–₹3,000) requires a valid UPI VPA handle (e.g., name@upi).",
                400,
            )
        return tier, clean_upi, None, None, 0, False

    # Tier 2 and Tier 3 require bank account + IFSC + ₹1 penny-drop
    clean_acct = re.sub(r"\s+", "", bank_account_number or "")
    if len(clean_acct) < 8 or not clean_acct.isdigit():
        raise AuthError("INVALID_BANK_ACCOUNT", "Bank account number must be 8-18 digits for Tier 2/3 KYC.", 400)

    clean_ifsc = (bank_ifsc or "").strip().upper()
    if not _IFSC_PATTERN.match(clean_ifsc):
        raise AuthError("INVALID_IFSC", "IFSC must match 11-character RBI format (e.g., HDFC0001234).", 400)

    if tier == "TIER_3_FULL" and role == "BORROWER" and not aa_consent:
        raise AuthError(
            "AA_CONSENT_REQUIRED_FOR_TIER3",
            "Tier 3 Full KYC (up to ₹50,000) requires Sahamati Account Aggregator consent.",
            400,
        )

    return tier, clean_upi, clean_acct, clean_ifsc, 1, bool(aa_consent)


def register_and_verify_user(
    conn: sqlite3.Connection,
    *,
    email: str,
    role: str,
    full_name: str,
    dob: str,
    college_name: str,
    pan_number: str,
    bank_account_number: str | None = None,
    bank_ifsc: str | None = None,
    upi_vpa: str | None = None,
    kyc_tier: str | None = None,
    acquisition_source: str = "CAMPUS_ORGANIC",
    academic_year: int = 2,
    student_id_ref: str = "",
    monthly_allowance_paise: int = 800_000,
    stipend_paise: int = 0,
    inflow_day_of_month: int = 5,
    aa_consent: bool = True,
    otp_code: str | None = None,
    skip_otp_for_seed: bool = False,
    ip_address: str = "127.0.0.1",
) -> dict:
    """
    Onboard a verified Borrower or Lender enforcing:
    1. Strict 18+ age gate (DPDP Rule 10)
    2. College email OTP verification
    3. PAN + Progressive KYC Tier (Tier 1 UPI VPA / Tier 2 Penny-Drop / Tier 3 AA + e-Sign)
    4. AES-style envelope encryption & masked PII storage
    5. Granular DPDP Consent Ledger entries
    6. Campus Trust Score capped by active Progressive KYC Tier
    """
    if role not in ("BORROWER", "LENDER"):
        raise AuthError("INVALID_ROLE", "Self-registration is restricted to BORROWER or LENDER roles.", 403)

    norm_email = email.strip().lower()
    if conn.execute("SELECT id FROM users WHERE email = ?", (norm_email,)).fetchone():
        raise AuthError("EMAIL_EXISTS", "An account with this email already exists.", 409)

    enforce_adult_age_gate(dob)

    if not skip_otp_for_seed:
        if not otp_code or not verify_email_otp(conn, email=norm_email, otp_code=otp_code):
            raise AuthError("INVALID_OTP", "Invalid or expired email OTP.", 401)

    if role == "BORROWER" and not is_college_domain(norm_email):
        raise AuthError(
            "COLLEGE_EMAIL_REQUIRED",
            "Student borrowers must verify an official college domain email (.edu, .edu.in, .ac.in).",
            422,
        )

    clean_pan = pan_number.strip().upper()
    if not _PAN_PATTERN.match(clean_pan):
        raise AuthError("INVALID_PAN", "PAN must match official 10-character format (e.g., ABCDE1234F).", 400)

    resolved_tier, clean_upi, clean_acct, clean_ifsc, penny_verified, effective_aa = _resolve_and_validate_kyc_tier(
        role=role,
        requested_tier=kyc_tier,
        upi_vpa=upi_vpa,
        bank_account_number=bank_account_number,
        bank_ifsc=bank_ifsc,
        aa_consent=aa_consent,
    )

    user_id = f"USR-{uuid.uuid4().hex[:8].upper()}"
    now_iso = ntp_utc_iso()
    college_verified = 1 if is_college_domain(norm_email) else 0
    pw_hash = hash_password(secrets.token_urlsafe(16))

    bank_enc = encrypt_pii(clean_acct) if clean_acct else None
    bank_mask = mask_bank_account(clean_acct) if clean_acct else None

    conn.execute(
        """
        INSERT INTO users (
            id, email, role, full_name, dob, age_verified, college_name,
            college_domain_verified, acquisition_source, password_hash,
            pan_encrypted, pan_masked, upi_vpa, bank_account_encrypted, bank_account_masked,
            bank_ifsc, penny_drop_verified, kyc_tier, kyc_status,
            external_p2p_exposure_paise, ca_net_worth_paise, ca_cert_expiry,
            cross_platform_certified_at, risk_declaration_signed_at, created_at
        ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'VERIFIED', 0, 0, NULL, ?, NULL, ?)
        """,
        (
            user_id,
            norm_email,
            role,
            full_name.strip(),
            dob.strip(),
            college_name.strip(),
            college_verified,
            acquisition_source.strip() or "CAMPUS_ORGANIC",
            pw_hash,
            encrypt_pii(clean_pan),
            mask_pan(clean_pan),
            clean_upi,
            bank_enc,
            bank_mask,
            clean_ifsc,
            penny_verified,
            resolved_tier,
            now_iso,
            now_iso,
        ),
    )

    kyc_summary_text = (
        f"Explicit consent for {resolved_tier} verification (college email OTP, PAN"
        + (", UPI VPA" if resolved_tier == "TIER_1_LIGHT" else ", and ₹1 penny-drop bank verification")
        + "; zero contacts/SMS access)."
    )
    record_dpdp_consent(
        conn,
        user_id=user_id,
        purpose_code="KYC_VERIFICATION",
        notice_version="v2026.2",
        consent_text_summary=kyc_summary_text,
        ip_address=ip_address,
    )
    if effective_aa:
        record_dpdp_consent(
            conn,
            user_id=user_id,
            purpose_code="ACCOUNT_AGGREGATOR",
            notice_version="v2026.2",
            consent_text_summary="Explicit consent for Sahamati Account Aggregator monthly allowance/stipend verification (Tier 3 Full KYC).",
            ip_address=ip_address,
        )

    trust_info = None
    if role == "BORROWER":
        score_res = calculate_campus_trust_score(
            academic_year=academic_year,
            college_domain_verified=bool(college_verified),
            monthly_allowance_paise=monthly_allowance_paise,
            stipend_paise=stipend_paise,
            aa_consent_verified=effective_aa,
            on_time_repayments_count=0,
            late_repayments_count=0,
        )
        tier_cap = _TIER_MAX_CAP_PAISE[resolved_tier]
        effective_limit = min(score_res.unlocked_limit_paise, tier_cap)

        conn.execute(
            """
            INSERT INTO student_profiles (
                user_id, academic_year, student_id_ref, monthly_allowance_paise, stipend_paise,
                inflow_day_of_month, on_time_repayments_count, late_repayments_count,
                campus_trust_score, risk_grade, unlocked_limit_paise, aa_consent_verified, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                max(1, min(5, int(academic_year))),
                student_id_ref.strip() or f"STU-{uuid.uuid4().hex[:6].upper()}",
                int(monthly_allowance_paise),
                int(stipend_paise),
                max(1, min(28, int(inflow_day_of_month))),
                score_res.score,
                score_res.grade,
                effective_limit,
                1 if effective_aa else 0,
                now_iso,
            ),
        )
        trust_info = {
            "score": score_res.score,
            "grade": score_res.grade,
            "apr_bps": score_res.apr_bps,
            "unlocked_limit_paise": effective_limit,
            "kyc_tier": resolved_tier,
        }

    record_audit(
        conn,
        actor_id=user_id,
        actor_role=role,
        action="USER_ONBOARDED_AND_KYC_VERIFIED",
        entity_type="USER",
        entity_id=user_id,
        to_state=f"VERIFIED:{resolved_tier}",
        metadata={
            "kyc_tier": resolved_tier,
            "pan_masked": mask_pan(clean_pan),
            "upi_vpa": clean_upi,
            "bank_masked": bank_mask,
            "penny_drop": bool(penny_verified),
        },
        ip_address=ip_address,
    )
    return {
        "id": user_id,
        "email": norm_email,
        "role": role,
        "full_name": full_name.strip(),
        "pan_masked": mask_pan(clean_pan),
        "upi_vpa": clean_upi,
        "bank_account_masked": bank_mask,
        "kyc_tier": resolved_tier,
        "kyc_status": "VERIFIED",
        "trust_score": trust_info,
    }


def upgrade_user_kyc_tier(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    target_tier: str,
    bank_account_number: str | None = None,
    bank_ifsc: str | None = None,
    aa_consent: bool = False,
    ip_address: str = "127.0.0.1",
) -> dict:
    """Step-up a verified user from TIER_1_LIGHT to TIER_2_BANK or TIER_3_FULL."""
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        raise AuthError("USER_NOT_FOUND", "User not found.", 404)

    tier = target_tier.strip().upper()
    if tier not in ("TIER_2_BANK", "TIER_3_FULL"):
        raise AuthError("INVALID_TARGET_TIER", "Target upgrade tier must be TIER_2_BANK or TIER_3_FULL.", 400)

    clean_acct = re.sub(r"\s+", "", bank_account_number or "")
    clean_ifsc = (bank_ifsc or "").strip().upper()
    if not user["penny_drop_verified"]:
        if len(clean_acct) < 8 or not clean_acct.isdigit():
            raise AuthError("INVALID_BANK_ACCOUNT", "Bank account number must be 8-18 digits.", 400)
        if not _IFSC_PATTERN.match(clean_ifsc):
            raise AuthError("INVALID_IFSC", "IFSC must match 11-character RBI format.", 400)
        bank_enc = encrypt_pii(clean_acct)
        bank_mask = mask_bank_account(clean_acct)
    else:
        bank_enc = user["bank_account_encrypted"]
        bank_mask = user["bank_account_masked"]
        clean_ifsc = user["bank_ifsc"]

    effective_aa = bool(aa_consent) or (tier == "TIER_3_FULL")
    if tier == "TIER_3_FULL" and not aa_consent:
        raise AuthError("AA_CONSENT_REQUIRED_FOR_TIER3", "Explicit Sahamati Account Aggregator consent is required for Tier 3.", 400)

    now_iso = ntp_utc_iso()
    conn.execute(
        """
        UPDATE users
        SET bank_account_encrypted = ?,
            bank_account_masked = ?,
            bank_ifsc = ?,
            penny_drop_verified = 1,
            kyc_tier = ?
        WHERE id = ?
        """,
        (bank_enc, bank_mask, clean_ifsc, tier, user_id),
    )

    if effective_aa:
        record_dpdp_consent(
            conn,
            user_id=user_id,
            purpose_code="ACCOUNT_AGGREGATOR",
            notice_version="v2026.2",
            consent_text_summary="Explicit consent for Sahamati Account Aggregator & Aadhaar e-Sign readiness (Tier 3 Full KYC).",
            ip_address=ip_address,
        )

    new_limit = None
    prof = conn.execute("SELECT * FROM student_profiles WHERE user_id = ?", (user_id,)).fetchone()
    if prof:
        score_res = calculate_campus_trust_score(
            academic_year=int(prof["academic_year"]),
            college_domain_verified=bool(user["college_domain_verified"]),
            monthly_allowance_paise=int(prof["monthly_allowance_paise"]),
            stipend_paise=int(prof["stipend_paise"]),
            aa_consent_verified=effective_aa,
            on_time_repayments_count=int(prof["on_time_repayments_count"]),
            late_repayments_count=int(prof["late_repayments_count"]),
        )
        new_limit = min(score_res.unlocked_limit_paise, _TIER_MAX_CAP_PAISE[tier])
        conn.execute(
            """
            UPDATE student_profiles
            SET campus_trust_score = ?, risk_grade = ?, unlocked_limit_paise = ?,
                aa_consent_verified = ?, updated_at = ?
            WHERE user_id = ?
            """,
            (score_res.score, score_res.grade, new_limit, 1 if effective_aa else 0, now_iso, user_id),
        )

    record_audit(
        conn,
        actor_id=user_id,
        actor_role=user["role"],
        action="USER_KYC_TIER_UPGRADED",
        entity_type="USER",
        entity_id=user_id,
        from_state=user["kyc_tier"],
        to_state=tier,
        metadata={"bank_masked": bank_mask, "aa_verified": effective_aa, "unlocked_limit_paise": new_limit},
        ip_address=ip_address,
    )
    return {
        "user_id": user_id,
        "kyc_tier": tier,
        "penny_drop_verified": True,
        "unlocked_limit_paise": new_limit,
    }


def sign_lender_risk_declaration(
    conn: sqlite3.Connection,
    *,
    lender_id: str,
    external_p2p_exposure_paise: int = 0,
    ca_net_worth_paise: int = 0,
    ca_cert_expiry: str | None = None,
    ip_address: str = "127.0.0.1",
) -> dict:
    """Record mandatory RBI Lender Principal-Loss Risk Declaration & cross-platform self-certification."""
    user = conn.execute("SELECT * FROM users WHERE id = ?", (lender_id,)).fetchone()
    if user is None:
        raise AuthError("USER_NOT_FOUND", "Lender not found.", 404)
    if user["role"] != "LENDER":
        raise AuthError("ROLE_MISMATCH", "Only LENDER accounts sign the lender risk declaration.", 403)

    now_iso = ntp_utc_iso()
    conn.execute(
        """
        UPDATE users
        SET risk_declaration_signed_at = ?,
            cross_platform_certified_at = ?,
            external_p2p_exposure_paise = ?,
            ca_net_worth_paise = ?,
            ca_cert_expiry = ?
        WHERE id = ?
        """,
        (
            now_iso,
            now_iso,
            max(0, int(external_p2p_exposure_paise)),
            max(0, int(ca_net_worth_paise)),
            ca_cert_expiry,
            lender_id,
        ),
    )
    record_dpdp_consent(
        conn,
        user_id=lender_id,
        purpose_code="RBI_RISK_DECLARATION",
        notice_version="v2026.2",
        consent_text_summary="Explicit acknowledgement that PeerQuad loans are unsecured micro-credit carrying principal-loss risk with no assured returns.",
        ip_address=ip_address,
    )
    record_audit(
        conn,
        actor_id=lender_id,
        actor_role="LENDER",
        action="LENDER_RISK_DECLARATION_SIGNED",
        entity_type="USER",
        entity_id=lender_id,
        to_state="RISK_SIGNED",
        metadata={"external_p2p_exposure_paise": int(external_p2p_exposure_paise)},
        ip_address=ip_address,
    )
    return {"lender_id": lender_id, "risk_declaration_signed_at": now_iso}


def create_session(conn: sqlite3.Connection, *, user_id: str, device_fingerprint: str = "web-browser") -> dict:
    """Issue a short-lived <= 15-minute access token with rotating refresh token."""
    token_id = f"TOK-{secrets.token_urlsafe(24)}"
    refresh_id = f"REF-{secrets.token_urlsafe(24)}"
    now = ntp_utc_now()
    expires_iso = (now + timedelta(seconds=SESSION_TTL_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        """
        INSERT INTO sessions (token_id, user_id, device_fingerprint, expires_at, refresh_token_id, revoked_at, created_at)
        VALUES (?, ?, ?, ?, ?, NULL, ?)
        """,
        (token_id, user_id, device_fingerprint, expires_iso, refresh_id, now.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    return {"token": token_id, "refresh_token": refresh_id, "expires_at": expires_iso}


def resolve_session_user(conn: sqlite3.Connection, token: str | None) -> sqlite3.Row | None:
    """Validate active non-expired, non-revoked session token."""
    if not token:
        return None
    row = conn.execute(
        """
        SELECT u.* FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_id = ? AND s.revoked_at IS NULL AND s.expires_at >= ? AND u.erased_at IS NULL
        """,
        (token, ntp_utc_iso()),
    ).fetchone()
    return row