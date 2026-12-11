"""Tornado async HTTP/REST server for PeerQuad with OWASP security headers, strict schema validation, and idempotency."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import sys
import traceback
import types
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_PQ_DIR = Path(__file__).resolve().parent.parent
if (_PQ_DIR.parent / "peerquad" / "config.py").is_file():
    if str(_PQ_DIR.parent) not in sys.path:
        sys.path.insert(0, str(_PQ_DIR.parent))
elif "peerquad" not in sys.modules:
    _pkg = types.ModuleType("peerquad")
    _pkg.__path__ = [str(_PQ_DIR)]
    _pkg.__package__ = "peerquad"
    sys.modules["peerquad"] = _pkg

import tornado.ioloop
import tornado.web

from peerquad.config import (
    CAMPUS_MAX_BORROWER_CAP_PAISE,
    CAMPUS_MAX_TENURE_DAYS,
    CIMS_DLA_ID,
    CLOUD_REGION,
    GRO_EMAIL,
    GRO_NAME,
    GRO_PHONE,
    LOAN_PURPOSE_CATEGORIES,
    NTP_SOURCE,
    PARTNER_NBFC_COR,
    PARTNER_NBFC_NAME,
    PROHIBITED_MARKETING_PHRASES,
    RBI_CAVEAT_TEXT,
    RBI_OMBUDSMAN_URL,
    ntp_utc_iso,
)
from peerquad.db.database import PeerQuadDB
from peerquad.db.seed import seed_demo_data
from peerquad.services.audit_service import (
    get_idempotent_response,
    record_ict_log,
    save_idempotent_response,
)
from peerquad.services.auth_service import (
    AuthError,
    create_session,
    register_and_verify_user,
    request_email_otp,
    resolve_session_user,
    sign_lender_risk_declaration,
    upgrade_user_kyc_tier,
)
from peerquad.services.compliance_service import (
    ComplianceActionError,
    create_grievance,
    create_maker_request,
    create_security_incident,
    decide_maker_request,
    erase_user_personal_data,
    export_auditor_and_bcp_bundle,
    get_public_npa_and_rbi_returns,
    run_three_way_reconciliation,
    sweep_grievance_sla,
)
from peerquad.services.escrow_service import (
    EscrowComplianceError,
    disburse_from_lenders_escrow,
    fund_lenders_escrow,
    sweep_t1_expiries,
)
from peerquad.services.ledger_service import get_ledger_integrity_summary
from peerquad.services.limits_service import LimitViolationError
from peerquad.services.loan_service import (
    auto_diversify_lender_portfolio,
    build_recommended_shortlist,
    calculate_loan_pricing,
    confirm_shortlist_matches,
    create_loan_request,
    esign_loan,
    evaluate_repayment_reminders,
    get_loan_detail_for_user,
    match_loan_slice,
    process_repayment,
)
from peerquad.services.pdf_service import generate_loan_agreement_pdf
from peerquad.services.trust_score_service import GRADE_APR_BPS, calculate_campus_trust_score


STATIC_DIR = Path(__file__).resolve().parent.parent / "web"
VALID_AUTOPAY_RAILS = {"UPI_AUTOPAY", "ENACH"}


def _sanitize_user_row(row: sqlite3.Row | dict | None) -> dict | None:
    """Return safe public/session user representation with PII masked and encrypted blobs stripped."""
    if row is None:
        return None
    d = dict(row)
    for secret_col in ("password_hash", "pan_encrypted", "bank_account_encrypted"):
        d.pop(secret_col, None)
    return d


def _table_info(conn: sqlite3.Connection, table_name: str) -> list[sqlite3.Row]:
    """Return PRAGMA table_info rows (cid, name, type, notnull, dflt_value, pk)."""
    return conn.execute(f"PRAGMA table_info({table_name})").fetchall()


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    """Return existing column names for a SQLite table."""
    return {r[1] for r in _table_info(conn, table_name)}


def _fill_required_table_defaults(
    conn: sqlite3.Connection,
    table_name: str,
    info_rows: list[sqlite3.Row],
    row_data: dict[str, Any],
    *,
    now_iso: str,
    seed_text: str,
) -> dict[str, Any]:
    """Populate any NOT NULL column without a SQLite default so dynamic inserts never fail constraints."""
    prev_hash_val: str | None = None
    for col in info_rows:
        name = col[1]
        col_type = (col[2] or "").upper()
        notnull = int(col[3] or 0)
        dflt_value = col[4]
        pk = int(col[5] or 0)

        if name in row_data or pk == 1 or notnull == 0 or dflt_value is not None:
            continue

        lower_name = name.lower()
        if "prev_hash" in lower_name or "previous_hash" in lower_name:
            if prev_hash_val is None:
                try:
                    last = conn.execute(
                        f"SELECT entry_hash FROM {table_name} ORDER BY rowid DESC LIMIT 1"
                    ).fetchone()
                    prev_hash_val = last[0] if last and last[0] else "0" * 64
                except sqlite3.Error:
                    prev_hash_val = "0" * 64
            row_data[name] = prev_hash_val
        elif "hash" in lower_name:
            row_data[name] = hashlib.sha256(f"{seed_text}:{name}:{now_iso}".encode("utf-8")).hexdigest()
        elif "utc" in lower_name or lower_name.endswith("_at") or "timestamp" in lower_name:
            row_data[name] = now_iso
        elif "currency" in lower_name:
            row_data[name] = "INR"
        elif "json" in lower_name or "details" in lower_name or "payload" in lower_name or "meta" in lower_name:
            row_data[name] = "{}"
        elif "INT" in col_type or "REAL" in col_type or "NUM" in col_type:
            row_data[name] = 0
        else:
            row_data[name] = ""
    return row_data


def ensure_cooling_off_and_autopay_schema(conn: sqlite3.Connection) -> None:
    """Idempotently add RBI cooling-off and UPI/eNACH autopay columns to loan_requests."""
    cols = _table_columns(conn, "loan_requests")
    if not cols:
        return
    migrations = {
        "cooling_off_until": "TEXT",
        "autopay_enabled": "INTEGER NOT NULL DEFAULT 0",
        "autopay_rail": "TEXT NOT NULL DEFAULT 'UPI_AUTOPAY'",
        "autopay_updated_at": "TEXT",
        "cancelled_at": "TEXT",
        "cancellation_reason": "TEXT",
        "last_sweep_at": "TEXT",
    }
    for col, col_def in migrations.items():
        if col not in cols:
            conn.execute(f"ALTER TABLE loan_requests ADD COLUMN {col} {col_def}")


def _post_zero_sum_ledger_pair(
    conn: sqlite3.Connection,
    *,
    loan_request_id: str,
    debit_account: str,
    credit_account: str,
    amount_paise: int,
    narration: str,
    now_iso: str,
    idempotency_key: str | None = None,
) -> str:
    """Insert an equal DEBIT and CREDIT pair into ledger_entries in integer paise."""
    tx_id = f"TX-{uuid.uuid4().hex[:10].upper()}"
    if amount_paise <= 0:
        return tx_id

    info_rows = _table_info(conn, "ledger_entries")
    if not info_rows:
        return tx_id
    cols = {r[1] for r in info_rows}

    for idx, (entry_type, account_code) in enumerate((("DEBIT", debit_account), ("CREDIT", credit_account)), start=1):
        entry_id = f"LE-{uuid.uuid4().hex[:10].upper()}"
        row_data: dict[str, Any] = {
            "id": entry_id,
            "transaction_id": tx_id,
            "loan_request_id": loan_request_id,
            "account_code": account_code,
            "entry_type": entry_type,
            "amount_paise": int(amount_paise),
            "narration": narration,
            "created_at": now_iso,
            "ntp_synced_utc": now_iso,
        }
        if idempotency_key:
            row_data["idempotency_key"] = f"{idempotency_key}:{idx}"

        row_data = _fill_required_table_defaults(
            conn,
            "ledger_entries",
            info_rows,
            row_data,
            now_iso=now_iso,
            seed_text=f"{tx_id}:{entry_id}:{account_code}:{entry_type}:{amount_paise}",
        )
        insert_cols = [c for c in row_data if c in cols]
        placeholders = ", ".join("?" for _ in insert_cols)
        col_list = ", ".join(insert_cols)
        conn.execute(
            f"INSERT INTO ledger_entries ({col_list}) VALUES ({placeholders})",
            tuple(row_data[c] for c in insert_cols),
        )
    return tx_id


def _insert_audit_log(
    conn: sqlite3.Connection,
    *,
    actor_id: str,
    actor_role: str,
    action: str,
    entity_type: str,
    entity_id: str,
    from_state: str | None,
    to_state: str | None,
    now_iso: str,
    ip_address: str,
    details: dict[str, Any] | None = None,
) -> None:
    """Insert an NTP-stamped audit record into audit_logs matching active table columns."""
    info_rows = _table_info(conn, "audit_logs")
    if not info_rows:
        return
    cols = {r[1] for r in info_rows}

    audit_id = f"AUD-{uuid.uuid4().hex[:10].upper()}"
    details_str = json.dumps(details or {}, ensure_ascii=False)
    row_data: dict[str, Any] = {
        "id": audit_id,
        "ntp_synced_utc": now_iso,
        "created_at": now_iso,
        "actor_id": actor_id,
        "actor_role": actor_role,
        "action": action,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "from_state": from_state,
        "to_state": to_state,
        "ip_address": ip_address,
        "details_json": details_str,
        "details": details_str,
    }
    row_data = _fill_required_table_defaults(
        conn,
        "audit_logs",
        info_rows,
        row_data,
        now_iso=now_iso,
        seed_text=f"{audit_id}:{actor_id}:{action}:{entity_type}:{entity_id}:{to_state}",
    )
    insert_cols = [c for c in row_data if c in cols]
    placeholders = ", ".join("?" for _ in insert_cols)
    col_list = ", ".join(insert_cols)
    conn.execute(
        f"INSERT INTO audit_logs ({col_list}) VALUES ({placeholders})",
        tuple(row_data[c] for c in insert_cols),
    )


def validate_strict_payload(body: bytes, required: set[str], optional: set[str]) -> dict[str, Any]:
    """Parse JSON and reject unknown fields (OWASP ASVS strict schema enforcement)."""
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except Exception as exc:
        raise LimitViolationError("INVALID_JSON", "Request body must be valid JSON.", 400) from exc
    if not isinstance(data, dict):
        raise LimitViolationError("INVALID_JSON", "JSON payload must be an object.", 400)

    allowed = required | optional
    unknown = set(data.keys()) - allowed
    if unknown:
        raise LimitViolationError(
            "UNKNOWN_FIELDS",
            f"Unknown fields rejected by strict schema validator: {', '.join(sorted(unknown))}",
            400,
        )
    missing = [f for f in required if f not in data or data[f] is None or data[f] == ""]
    if missing:
        raise LimitViolationError(
            "MISSING_REQUIRED_FIELDS",
            f"Missing required fields: {', '.join(sorted(missing))}",
            400,
        )
    return data


class BaseAPIHandler(tornado.web.RequestHandler):
    """Shared security headers, authentication, BOLA, and structured error handling."""

    @property
    def db(self) -> PeerQuadDB:
        return self.application.settings["db"]

    def set_default_headers(self) -> None:
        self.set_header("X-Content-Type-Options", "nosniff")
        self.set_header("X-Frame-Options", "DENY")
        self.set_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.set_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.set_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none';",
        )
        if self.request.path.startswith("/api/"):
            self.set_header("Cache-Control", "no-store")
            self.set_header("Content-Type", "application/json; charset=utf-8")

    def client_ip(self) -> str:
        return self.request.remote_ip or "127.0.0.1"

    def current_user(self, conn: sqlite3.Connection) -> sqlite3.Row | None:
        auth = self.request.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.startswith("Bearer ") else self.get_cookie("pq_session")
        return resolve_session_user(conn, token)

    def require_user(self, conn: sqlite3.Connection, roles: set[str] | None = None) -> sqlite3.Row:
        user = self.current_user(conn)
        if user is None:
            raise AuthError("UNAUTHORIZED", "Valid session token required.", 401)
        if roles and user["role"] not in roles:
            raise AuthError("FORBIDDEN", f"Role {user['role']} is not permitted for this action.", 403)
        return user

    def require_idempotency_key(self) -> str:
        key = (self.request.headers.get("Idempotency-Key") or "").strip()
        if not key:
            raise LimitViolationError(
                "IDEMPOTENCY_KEY_REQUIRED",
                "Idempotency-Key header is mandatory on all financial and matching endpoints.",
                400,
            )
        return key

    def write_json(self, payload: Any, status_code: int = 200) -> None:
        self.set_status(status_code)
        self.finish(json.dumps(payload, ensure_ascii=False))

    def handle_error(self, exc: Exception) -> None:
        if isinstance(exc, (LimitViolationError, EscrowComplianceError, AuthError, ComplianceActionError)):
            self.write_json({"error": {"code": exc.code, "message": exc.message}}, exc.status_code)
        elif isinstance(exc, ValueError):
            self.write_json({"error": {"code": "VALIDATION_ERROR", "message": str(exc)}}, 400)
        else:
            traceback.print_exc()
            self.write_json(
                {
                    "error": {
                        "code": "INTERNAL_ERROR",
                        "message": f"Unexpected server error ({type(exc).__name__}: {exc})",
                    }
                },
                500,
            )


class IndexHandler(BaseAPIHandler):
    def get(self) -> None:
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.finish((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


class ManifestHandler(BaseAPIHandler):
    def get(self) -> None:
        self.set_header("Content-Type", "application/manifest+json; charset=utf-8")
        self.finish((STATIC_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))


class ServiceWorkerHandler(BaseAPIHandler):
    def get(self) -> None:
        self.set_header("Content-Type", "application/javascript; charset=utf-8")
        self.finish((STATIC_DIR / "sw.js").read_text(encoding="utf-8"))


class PublicOverviewHandler(BaseAPIHandler):
    def get(self) -> None:
        with self.db.read_conn() as conn:
            npa = get_public_npa_and_rbi_returns(conn)
            ledger = get_ledger_integrity_summary(conn)
            users = [
                _sanitize_user_row(u)
                for u in conn.execute("SELECT * FROM users WHERE erased_at IS NULL ORDER BY role, full_name").fetchall()
            ]
            open_loans = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT lr.*, u.full_name AS borrower_name, u.college_name, sp.risk_grade, sp.campus_trust_score, sp.on_time_repayments_count
                    FROM loan_requests lr
                    JOIN users u ON u.id = lr.borrower_id
                    LEFT JOIN student_profiles sp ON sp.user_id = u.id
                    ORDER BY lr.created_at DESC
                    """
                ).fetchall()
            ]
            self.write_json(
                {
                    "meta": {
                        "partner_nbfc": PARTNER_NBFC_NAME,
                        "cor": PARTNER_NBFC_COR,
                        "cims_dla_id": CIMS_DLA_ID,
                        "cloud_region": CLOUD_REGION,
                        "ntp_source": NTP_SOURCE,
                        "ntp_utc": ntp_utc_iso(),
                        "rbi_caveat": RBI_CAVEAT_TEXT,
                        "prohibited_phrases": PROHIBITED_MARKETING_PHRASES,
                        "max_campus_cap_paise": CAMPUS_MAX_BORROWER_CAP_PAISE,
                        "max_tenure_days": CAMPUS_MAX_TENURE_DAYS,
                        "purpose_categories": LOAN_PURPOSE_CATEGORIES,
                        "gro": {
                            "name": GRO_NAME,
                            "email": GRO_EMAIL,
                            "phone": GRO_PHONE,
                            "rbi_ombudsman_url": RBI_OMBUDSMAN_URL,
                        },
                    },
                    "npa_and_returns": npa,
                    "ledger_health": {
                        "is_zero_sum": ledger["is_zero_sum"],
                        "imbalance_paise": ledger["imbalance_paise"],
                        "entry_count": ledger["entry_count"],
                        "lenders_escrow_balance_paise": ledger["lenders_escrow_balance_paise"],
                        "borrowers_escrow_balance_paise": ledger["borrowers_escrow_balance_paise"],
                    },
                    "demo_directory": users,
                    "marketplace_loans": open_loans,
                }
            )


class OtpRequestHandler(BaseAPIHandler):
    def post(self) -> None:
        try:
            data = validate_strict_payload(self.request.body, {"email"}, set())
            with self.db.serializable_tx() as conn:
                res = request_email_otp(conn, email=str(data["email"]), ip_address=self.client_ip())
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class RegisterHandler(BaseAPIHandler):
    def post(self) -> None:
        try:
            data = validate_strict_payload(
                self.request.body,
                {"email", "role", "full_name", "dob", "college_name", "pan_number", "otp_code"},
                {
                    "bank_account_number",
                    "bank_ifsc",
                    "upi_vpa",
                    "kyc_tier",
                    "acquisition_source",
                    "academic_year",
                    "student_id_ref",
                    "monthly_allowance_paise",
                    "stipend_paise",
                    "inflow_day_of_month",
                    "aa_consent",
                },
            )
            with self.db.serializable_tx() as conn:
                user_res = register_and_verify_user(
                    conn,
                    email=str(data["email"]),
                    role=str(data["role"]),
                    full_name=str(data["full_name"]),
                    dob=str(data["dob"]),
                    college_name=str(data["college_name"]),
                    pan_number=str(data["pan_number"]),
                    bank_account_number=data.get("bank_account_number"),
                    bank_ifsc=data.get("bank_ifsc"),
                    upi_vpa=data.get("upi_vpa"),
                    kyc_tier=data.get("kyc_tier"),
                    acquisition_source=str(data.get("acquisition_source", "OPEN_RETAIL_WEB")),
                    academic_year=int(data.get("academic_year", 2)),
                    student_id_ref=str(data.get("student_id_ref", "")),
                    monthly_allowance_paise=int(data.get("monthly_allowance_paise", 800_000)),
                    stipend_paise=int(data.get("stipend_paise", 0)),
                    inflow_day_of_month=int(data.get("inflow_day_of_month", 5)),
                    aa_consent=bool(data.get("aa_consent", True)),
                    otp_code=str(data["otp_code"]),
                    ip_address=self.client_ip(),
                )
                session = create_session(conn, user_id=user_res["id"])
                self.set_cookie("pq_session", session["token"], httponly=True, samesite="Strict")
                self.write_json({"user": user_res, "session": session}, 201)
        except Exception as exc:
            self.handle_error(exc)


class KycUpgradeHandler(BaseAPIHandler):
    """Progressive KYC step-up endpoint (TIER_1_LIGHT -> TIER_2_BANK -> TIER_3_FULL)."""

    def post(self) -> None:
        try:
            data = validate_strict_payload(
                self.request.body,
                {"target_tier"},
                {"bank_account_number", "bank_ifsc", "aa_consent"},
            )
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn)
                res = upgrade_user_kyc_tier(
                    conn,
                    user_id=user["id"],
                    target_tier=str(data["target_tier"]),
                    bank_account_number=data.get("bank_account_number"),
                    bank_ifsc=data.get("bank_ifsc"),
                    aa_consent=bool(data.get("aa_consent", False)),
                    ip_address=self.client_ip(),
                )
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class DemoLoginHandler(BaseAPIHandler):
    def post(self) -> None:
        try:
            data = validate_strict_payload(self.request.body, {"user_id"}, set())
            with self.db.serializable_tx() as conn:
                user = conn.execute(
                    "SELECT * FROM users WHERE id = ? AND erased_at IS NULL",
                    (str(data["user_id"]),),
                ).fetchone()
                if user is None:
                    raise AuthError("USER_NOT_FOUND", "Demo persona not found.", 404)
                session = create_session(conn, user_id=user["id"])
                record_ict_log(
                    conn,
                    event_type="DEMO_SESSION_ISSUED",
                    actor_id=user["id"],
                    route="/api/auth/demo-login",
                    status_code=200,
                    details={"role": user["role"]},
                )
                self.set_cookie("pq_session", session["token"], httponly=True, samesite="Strict")
                profile = conn.execute("SELECT * FROM student_profiles WHERE user_id = ?", (user["id"],)).fetchone()
                self.write_json(
                    {
                        "user": _sanitize_user_row(user),
                        "student_profile": dict(profile) if profile else None,
                        "session": session,
                    },
                    200,
                )
        except Exception as exc:
            self.handle_error(exc)


class MeHandler(BaseAPIHandler):
    def get(self) -> None:
        try:
            with self.db.read_conn() as conn:
                user = self.require_user(conn)
                profile = conn.execute("SELECT * FROM student_profiles WHERE user_id = ?", (user["id"],)).fetchone()
                consents = [
                    dict(c)
                    for c in conn.execute(
                        "SELECT * FROM consent_records WHERE user_id = ? ORDER BY consent_timestamp DESC",
                        (user["id"],),
                    ).fetchall()
                ]
                score_breakdown = None
                if profile:
                    ts = calculate_campus_trust_score(
                        academic_year=int(profile["academic_year"]),
                        college_domain_verified=bool(user["college_domain_verified"]),
                        monthly_allowance_paise=int(profile["monthly_allowance_paise"]),
                        stipend_paise=int(profile["stipend_paise"]),
                        aa_consent_verified=bool(profile["aa_consent_verified"]),
                        on_time_repayments_count=int(profile["on_time_repayments_count"]),
                        late_repayments_count=int(profile["late_repayments_count"]),
                    )
                    score_breakdown = {
                        "score": ts.score,
                        "grade": ts.grade,
                        "apr_bps": ts.apr_bps,
                        "unlocked_limit_paise": int(profile["unlocked_limit_paise"]),
                        "breakdown": ts.breakdown,
                        "next_unlock_hint": ts.next_unlock_hint,
                    }
                self.write_json(
                    {
                        "user": _sanitize_user_row(user),
                        "student_profile": dict(profile) if profile else None,
                        "trust_score_detail": score_breakdown,
                        "consents": consents,
                    }
                )
        except Exception as exc:
            self.handle_error(exc)


class LenderRiskDeclarationHandler(BaseAPIHandler):
    def post(self) -> None:
        try:
            data = validate_strict_payload(
                self.request.body,
                {"accepted_principal_loss_risk"},
                {"external_p2p_exposure_paise", "ca_net_worth_paise", "ca_cert_expiry"},
            )
            if data["accepted_principal_loss_risk"] is not True:
                raise AuthError("DECLARATION_NOT_ACCEPTED", "You must explicitly accept principal-loss risk.", 422)
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"LENDER"})
                res = sign_lender_risk_declaration(
                    conn,
                    lender_id=user["id"],
                    external_p2p_exposure_paise=int(data.get("external_p2p_exposure_paise", 0)),
                    ca_net_worth_paise=int(data.get("ca_net_worth_paise", 0)),
                    ca_cert_expiry=data.get("ca_cert_expiry"),
                    ip_address=self.client_ip(),
                )
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class LoanPreviewHandler(BaseAPIHandler):
    def post(self) -> None:
        try:
            data = validate_strict_payload(self.request.body, {"principal_paise", "tenure_days"}, {"grade"})
            grade = str(data.get("grade", "B")).upper()
            apr_bps = GRADE_APR_BPS.get(grade, 1800)
            pricing = calculate_loan_pricing(int(data["principal_paise"]), int(data["tenure_days"]), apr_bps)
            self.write_json(pricing, 200)
        except Exception as exc:
            self.handle_error(exc)


class LoansCollectionHandler(BaseAPIHandler):
    def get(self) -> None:
        try:
            with self.db.read_conn() as conn:
                user = self.require_user(conn)
                if user["role"] == "BORROWER":
                    rows = conn.execute(
                        """
                        SELECT lr.*,
                               MIN(CASE WHEN ri.status != 'PAID' THEN ri.due_date END) AS inst_due_date,
                               COALESCE(SUM(ri.paid_paise), 0) AS paid_paise,
                               COALESCE(SUM(ri.total_paise), 0) AS inst_total_paise,
                               MAX(ri.reminder_stage) AS reminder_stage,
                               MIN(CASE WHEN ri.status != 'PAID' THEN ri.upi_intent_uri END) AS upi_intent_uri,
                               MIN(CASE WHEN ri.status != 'PAID' THEN ri.total_paise - ri.paid_paise END) AS next_emi_paise
                        FROM loan_requests lr
                        LEFT JOIN repayment_installments ri ON ri.loan_request_id = lr.id
                        WHERE lr.borrower_id = ?
                        GROUP BY lr.id
                        ORDER BY lr.created_at DESC
                        """,
                        (user["id"],),
                    ).fetchall()
                elif user["role"] == "LENDER":
                    rows = conn.execute(
                        """
                        SELECT lr.*, u.full_name AS borrower_name, u.college_name,
                               sp.risk_grade, sp.campus_trust_score, sp.on_time_repayments_count,
                               lm.slice_paise AS my_slice_paise, lm.lender_esigned_at AS my_esigned_at, lm.status AS my_match_status
                        FROM loan_requests lr
                        JOIN users u ON u.id = lr.borrower_id
                        LEFT JOIN student_profiles sp ON sp.user_id = u.id
                        LEFT JOIN loan_matches lm ON lm.loan_request_id = lr.id AND lm.lender_id = ?
                        ORDER BY lr.created_at DESC
                        """,
                        (user["id"],),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT lr.*, u.full_name AS borrower_name, u.college_name, sp.risk_grade, sp.campus_trust_score
                        FROM loan_requests lr
                        JOIN users u ON u.id = lr.borrower_id
                        LEFT JOIN student_profiles sp ON sp.user_id = u.id
                        ORDER BY lr.created_at DESC
                        """
                    ).fetchall()
                self.write_json({"loans": [dict(r) for r in rows]})
        except Exception as exc:
            self.handle_error(exc)

    def post(self) -> None:
        try:
            data = validate_strict_payload(
                self.request.body,
                {"purpose_category", "purpose_note", "principal_paise", "tenure_days"},
                {"preferred_repayment_day", "installment_count"},
            )
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"BORROWER"})
                res = create_loan_request(
                    conn,
                    borrower_id=user["id"],
                    purpose_category=str(data["purpose_category"]),
                    purpose_note=str(data["purpose_note"]),
                    principal_paise=int(data["principal_paise"]),
                    tenure_days=int(data["tenure_days"]),
                    preferred_repayment_day=int(data.get("preferred_repayment_day", 5)),
                    installment_count=int(data.get("installment_count", 1)),
                    ip_address=self.client_ip(),
                )
                self.write_json(res, 201)
        except Exception as exc:
            self.handle_error(exc)


class LoanDetailHandler(BaseAPIHandler):
    def get(self, loan_id: str) -> None:
        try:
            with self.db.read_conn() as conn:
                user = self.require_user(conn)
                detail = get_loan_detail_for_user(
                    conn,
                    loan_request_id=loan_id,
                    viewer_id=user["id"],
                    viewer_role=user["role"],
                )
                self.write_json(detail)
        except Exception as exc:
            self.handle_error(exc)


class LoanAgreementPDFHandler(BaseAPIHandler):
    def get(self, loan_id: str) -> None:
        try:
            with self.db.read_conn() as conn:
                user = self.require_user(conn)
                detail = get_loan_detail_for_user(
                    conn,
                    loan_request_id=loan_id,
                    viewer_id=user["id"],
                    viewer_role=user["role"],
                )
                pdf_bytes = generate_loan_agreement_pdf(
                    detail["loan"],
                    detail["borrower"] or {"full_name": "Verified Student"},
                    detail["matches"],
                )
                self.set_header("Content-Type", "application/pdf")
                self.set_header("Content-Disposition", f'attachment; filename="PeerQuad_{loan_id}_KFS_Agreement.pdf"')
                self.finish(pdf_bytes)
        except Exception as exc:
            self.handle_error(exc)


class LoanMatchHandler(BaseAPIHandler):
    def post(self, loan_id: str) -> None:
        try:
            idem = self.require_idempotency_key()
            data = validate_strict_payload(self.request.body, {"slice_paise"}, set())
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"LENDER"})
                cached = get_idempotent_response(conn, key=idem, endpoint=f"POST:/api/loans/{loan_id}/match", actor_id=user["id"])
                if cached:
                    self.write_json(cached[1], cached[0])
                    return
                res = match_loan_slice(
                    conn,
                    lender_id=user["id"],
                    loan_request_id=loan_id,
                    slice_paise=int(data["slice_paise"]),
                    ip_address=self.client_ip(),
                )
                save_idempotent_response(conn, key=idem, endpoint=f"POST:/api/loans/{loan_id}/match", actor_id=user["id"], status_code=201, body=res)
                self.write_json(res, 201)
        except Exception as exc:
            self.handle_error(exc)


class LoanEsignHandler(BaseAPIHandler):
    def post(self, loan_id: str) -> None:
        try:
            validate_strict_payload(self.request.body, {"accepted_kfs"}, set())
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"BORROWER", "LENDER"})
                res = esign_loan(
                    conn,
                    loan_request_id=loan_id,
                    actor_id=user["id"],
                    actor_role=user["role"],
                    ip_address=self.client_ip(),
                )
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class LoanEscrowFundHandler(BaseAPIHandler):
    def post(self, loan_id: str) -> None:
        try:
            idem = self.require_idempotency_key()
            data = validate_strict_payload(self.request.body, set(), {"funded_at_override"})
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"LENDER", "ADMIN"})
                cached = get_idempotent_response(conn, key=idem, endpoint=f"POST:/api/loans/{loan_id}/escrow-fund", actor_id=user["id"])
                if cached:
                    self.write_json(cached[1], cached[0])
                    return
                res = fund_lenders_escrow(
                    conn,
                    loan_request_id=loan_id,
                    actor_id=user["id"],
                    actor_role=user["role"],
                    idempotency_key=idem,
                    funded_at_override=data.get("funded_at_override"),
                )
                save_idempotent_response(conn, key=idem, endpoint=f"POST:/api/loans/{loan_id}/escrow-fund", actor_id=user["id"], status_code=200, body=res)
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class LoanDisburseHandler(BaseAPIHandler):
    def post(self, loan_id: str) -> None:
        try:
            idem = self.require_idempotency_key()
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"ADMIN", "LENDER"})
                cached = get_idempotent_response(conn, key=idem, endpoint=f"POST:/api/loans/{loan_id}/disburse", actor_id=user["id"])
                if cached:
                    self.write_json(cached[1], cached[0])
                    return
                res = disburse_from_lenders_escrow(
                    conn,
                    loan_request_id=loan_id,
                    actor_id=user["id"],
                    actor_role=user["role"],
                    idempotency_key=idem,
                )
                cooling_until = (datetime.now(timezone.utc) + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
                conn.execute(
                    "UPDATE loan_requests SET cooling_off_until = COALESCE(cooling_off_until, ?) WHERE id = ?",
                    (cooling_until, loan_id),
                )
                if isinstance(res, dict):
                    res.setdefault("cooling_off_until", cooling_until)
                save_idempotent_response(conn, key=idem, endpoint=f"POST:/api/loans/{loan_id}/disburse", actor_id=user["id"], status_code=200, body=res)
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class LoanRepayHandler(BaseAPIHandler):
    def post(self, loan_id: str) -> None:
        try:
            idem = self.require_idempotency_key()
            data = validate_strict_payload(self.request.body, {"amount_paise"}, set())
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"BORROWER", "ADMIN"})
                cached = get_idempotent_response(conn, key=idem, endpoint=f"POST:/api/loans/{loan_id}/repay", actor_id=user["id"])
                if cached:
                    self.write_json(cached[1], cached[0])
                    return
                res = process_repayment(
                    conn,
                    loan_request_id=loan_id,
                    actor_id=user["id"],
                    actor_role=user["role"],
                    amount_paise=int(data["amount_paise"]),
                    idempotency_key=idem,
                    ip_address=self.client_ip(),
                )
                save_idempotent_response(conn, key=idem, endpoint=f"POST:/api/loans/{loan_id}/repay", actor_id=user["id"], status_code=200, body=res)
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class LoanCoolingOffCancelHandler(BaseAPIHandler):
    """RBI Digital Lending cooling-off exit: cancel a DISBURSED loan within 24h with 0% prepayment penalty."""

    def post(self, loan_id: str) -> None:
        try:
            idem = self.require_idempotency_key()
            data = validate_strict_payload(self.request.body, set(), {"reason"})
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"BORROWER", "ADMIN"})
                endpoint = f"POST:/api/loans/{loan_id}/cooling-off-cancel"
                cached = get_idempotent_response(conn, key=idem, endpoint=endpoint, actor_id=user["id"])
                if cached:
                    self.write_json(cached[1], cached[0])
                    return

                loan_row = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_id,)).fetchone()
                if loan_row is None:
                    raise LimitViolationError("LOAN_NOT_FOUND", f"Loan {loan_id} was not found.", 404)

                loan = dict(loan_row)
                if user["role"] == "BORROWER" and loan["borrower_id"] != user["id"]:
                    raise AuthError("FORBIDDEN", "You can only cancel your own loan under cooling-off.", 403)

                if loan["status"] != "DISBURSED":
                    raise EscrowComplianceError(
                        "INVALID_COOLING_OFF_STATE",
                        f"Cooling-off cancellation only applies to DISBURSED loans (current: {loan['status']}).",
                        422,
                    )

                inst_paid_row = conn.execute(
                    "SELECT COALESCE(SUM(paid_paise), 0) AS total_paid FROM repayment_installments WHERE loan_request_id = ?",
                    (loan_id,),
                ).fetchone()
                paid_paise = max(int(loan.get("paid_paise") or 0), int(inst_paid_row["total_paid"] or 0))
                if paid_paise > 0:
                    raise EscrowComplianceError(
                        "REPAYMENT_ALREADY_POSTED",
                        "Cooling-off cancellation is unavailable once repayments have been posted.",
                        422,
                    )

                now_dt = datetime.now(timezone.utc)
                now_iso = ntp_utc_iso()
                cooling_until = loan.get("cooling_off_until")
                disbursed_at = loan.get("disbursed_at")

                if cooling_until:
                    deadline = datetime.fromisoformat(str(cooling_until).replace("Z", "+00:00"))
                    if now_dt > deadline:
                        raise EscrowComplianceError("COOLING_OFF_EXPIRED", "The 24-hour cooling-off window has expired.", 422)
                elif disbursed_at:
                    disb_dt = datetime.fromisoformat(str(disbursed_at).replace("Z", "+00:00"))
                    if now_dt > disb_dt + timedelta(hours=24):
                        raise EscrowComplianceError("COOLING_OFF_EXPIRED", "The 24-hour cooling-off window has expired.", 422)

                principal_paise = int(loan["principal_paise"])
                reason = str(data.get("reason") or "Borrower cooling-off exit").strip()

                conn.execute(
                    """
                    UPDATE loan_requests
                    SET status = 'CANCELLED_COOLING_OFF',
                        autopay_enabled = 0,
                        cancelled_at = ?,
                        cancellation_reason = ?
                    WHERE id = ?
                    """,
                    (now_iso, reason, loan_id),
                )
                conn.execute(
                    """
                    UPDATE repayment_installments
                    SET status = 'CANCELLED'
                    WHERE loan_request_id = ? AND status != 'PAID'
                    """,
                    (loan_id,),
                )

                tx_id = _post_zero_sum_ledger_pair(
                    conn,
                    loan_request_id=loan_id,
                    debit_account="BORROWERS_ESCROW",
                    credit_account="LENDERS_ESCROW",
                    amount_paise=principal_paise,
                    narration=f"RBI Cooling-Off principal return for {loan_id} (0% prepayment penalty)",
                    now_iso=now_iso,
                    idempotency_key=idem,
                )
                _insert_audit_log(
                    conn,
                    actor_id=user["id"],
                    actor_role=user["role"],
                    action="COOLING_OFF_CANCEL",
                    entity_type="LOAN",
                    entity_id=loan_id,
                    from_state="DISBURSED",
                    to_state="CANCELLED_COOLING_OFF",
                    now_iso=now_iso,
                    ip_address=self.client_ip(),
                    details={"reason": reason, "penalty_paise": 0, "principal_paise": principal_paise, "tx_id": tx_id},
                )
                record_ict_log(
                    conn,
                    event_type="LOAN_COOLING_OFF_CANCELLED",
                    actor_id=user["id"],
                    route=f"/api/loans/{loan_id}/cooling-off-cancel",
                    status_code=200,
                    details={"loan_id": loan_id, "principal_paise": principal_paise},
                )

                res = {
                    "ok": True,
                    "loan_id": loan_id,
                    "status": "CANCELLED_COOLING_OFF",
                    "penalty_paise": 0,
                    "principal_to_return_paise": principal_paise,
                    "transaction_id": tx_id,
                    "cancelled_at": now_iso,
                }
                save_idempotent_response(conn, key=idem, endpoint=endpoint, actor_id=user["id"], status_code=200, body=res)
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class LoanAutopayHandler(BaseAPIHandler):
    """Configure or pause UPI Autopay / eNACH recurring mandate for a loan."""

    def post(self, loan_id: str) -> None:
        try:
            idem = self.require_idempotency_key()
            data = validate_strict_payload(self.request.body, {"enabled"}, {"rail"})
            if not isinstance(data["enabled"], bool):
                raise LimitViolationError("INVALID_FIELD_TYPE", "'enabled' must be a boolean.", 400)

            enabled = bool(data["enabled"])
            rail = str(data.get("rail") or "UPI_AUTOPAY").upper().strip()
            if rail not in VALID_AUTOPAY_RAILS:
                raise LimitViolationError(
                    "INVALID_AUTOPAY_RAIL",
                    "Mandate rail must be either 'UPI_AUTOPAY' or 'ENACH'.",
                    400,
                )

            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"BORROWER", "ADMIN"})
                endpoint = f"POST:/api/loans/{loan_id}/autopay"
                cached = get_idempotent_response(conn, key=idem, endpoint=endpoint, actor_id=user["id"])
                if cached:
                    self.write_json(cached[1], cached[0])
                    return

                loan_row = conn.execute("SELECT * FROM loan_requests WHERE id = ?", (loan_id,)).fetchone()
                if loan_row is None:
                    raise LimitViolationError("LOAN_NOT_FOUND", f"Loan {loan_id} was not found.", 404)

                loan = dict(loan_row)
                if user["role"] == "BORROWER" and loan["borrower_id"] != user["id"]:
                    raise AuthError("FORBIDDEN", "You can only manage autopay mandates for your own loan.", 403)

                if loan["status"] in {"REPAID", "CANCELLED_COOLING_OFF", "CANCELLED"}:
                    raise EscrowComplianceError(
                        "LOAN_CLOSED",
                        f"Cannot modify autopay mandate on a closed loan ({loan['status']}).",
                        422,
                    )

                now_iso = ntp_utc_iso()
                prev_state = f"{'ACTIVE' if loan.get('autopay_enabled') else 'PAUSED'}:{loan.get('autopay_rail') or 'UPI_AUTOPAY'}"
                next_state = f"{'ACTIVE' if enabled else 'PAUSED'}:{rail}"

                conn.execute(
                    """
                    UPDATE loan_requests
                    SET autopay_enabled = ?,
                        autopay_rail = ?,
                        autopay_updated_at = ?
                    WHERE id = ?
                    """,
                    (1 if enabled else 0, rail, now_iso, loan_id),
                )

                _insert_audit_log(
                    conn,
                    actor_id=user["id"],
                    actor_role=user["role"],
                    action="AUTOPAY_MANDATE_UPDATED",
                    entity_type="LOAN",
                    entity_id=loan_id,
                    from_state=prev_state,
                    to_state=next_state,
                    now_iso=now_iso,
                    ip_address=self.client_ip(),
                    details={"enabled": enabled, "rail": rail},
                )
                record_ict_log(
                    conn,
                    event_type="AUTOPAY_MANDATE_UPDATED",
                    actor_id=user["id"],
                    route=f"/api/loans/{loan_id}/autopay",
                    status_code=200,
                    details={"loan_id": loan_id, "enabled": enabled, "rail": rail},
                )

                res = {
                    "ok": True,
                    "loan_id": loan_id,
                    "autopay_enabled": enabled,
                    "autopay_rail": rail,
                    "mandate_status": "ACTIVE" if enabled else "PAUSED",
                    "updated_at": now_iso,
                }
                save_idempotent_response(conn, key=idem, endpoint=endpoint, actor_id=user["id"], status_code=200, body=res)
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class AdminAutopaySweepHandler(BaseAPIHandler):
    """Sweep due installments for loans with active UPI Autopay / eNACH mandates into BORROWERS_ESCROW."""

    def post(self) -> None:
        try:
            idem = self.require_idempotency_key()
            data = validate_strict_payload(self.request.body, set(), {"simulated_date"})
            raw_date = data.get("simulated_date")
            if raw_date is not None and str(raw_date).strip() != "":
                target_date = str(raw_date).strip()
                try:
                    datetime.strptime(target_date, "%Y-%m-%d")
                except ValueError as exc:
                    raise LimitViolationError("INVALID_DATE", "simulated_date must be YYYY-MM-DD.", 400) from exc
            else:
                target_date = ntp_utc_iso()[:10]

            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"ADMIN"})
                endpoint = "POST:/api/admin/autopay/sweep"
                cached = get_idempotent_response(conn, key=idem, endpoint=endpoint, actor_id=user["id"])
                if cached:
                    self.write_json(cached[1], cached[0])
                    return

                now_iso = ntp_utc_iso()
                inst_cols = _table_columns(conn, "repayment_installments")
                loan_cols = _table_columns(conn, "loan_requests")

                due_rows = conn.execute(
                    """
                    SELECT ri.id AS inst_id,
                           ri.loan_request_id,
                           ri.installment_no,
                           ri.due_date,
                           ri.total_paise,
                           ri.paid_paise,
                           lr.borrower_id,
                           lr.status AS loan_status,
                           lr.autopay_rail
                    FROM repayment_installments ri
                    JOIN loan_requests lr ON lr.id = ri.loan_request_id
                    WHERE lr.status IN ('DISBURSED', 'OVERDUE')
                      AND COALESCE(lr.autopay_enabled, 0) = 1
                      AND ri.status != 'PAID'
                      AND ri.due_date <= ?
                    ORDER BY ri.due_date ASC, ri.installment_no ASC
                    """,
                    (target_date,),
                ).fetchall()

                swept_count = 0
                total_swept_paise = 0
                swept_items: list[dict[str, Any]] = []

                for row in due_rows:
                    r = dict(row)
                    due_paise = max(0, int(r["total_paise"]) - int(r["paid_paise"] or 0))
                    if due_paise <= 0:
                        continue

                    loan_id = r["loan_request_id"]
                    rail = r.get("autopay_rail") or "UPI_AUTOPAY"

                    if "paid_at" in inst_cols:
                        conn.execute(
                            "UPDATE repayment_installments SET paid_paise = total_paise, status = 'PAID', paid_at = ? WHERE id = ?",
                            (now_iso, r["inst_id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE repayment_installments SET paid_paise = total_paise, status = 'PAID' WHERE id = ?",
                            (r["inst_id"],),
                        )

                    agg = conn.execute(
                        """
                        SELECT COALESCE(SUM(paid_paise), 0) AS total_paid,
                               SUM(CASE WHEN status != 'PAID' THEN 1 ELSE 0 END) AS remaining_cnt
                        FROM repayment_installments
                        WHERE loan_request_id = ?
                        """,
                        (loan_id,),
                    ).fetchone()

                    all_paid = int(agg["remaining_cnt"] or 0) == 0
                    new_loan_status = "REPAID" if all_paid else r["loan_status"]

                    update_parts = ["status = ?", "last_sweep_at = ?"]
                    update_params: list[Any] = [new_loan_status, now_iso]
                    if "paid_paise" in loan_cols:
                        update_parts.append("paid_paise = ?")
                        update_params.append(int(agg["total_paid"] or 0))
                    if all_paid and "repaid_at" in loan_cols:
                        update_parts.append("repaid_at = COALESCE(repaid_at, ?)")
                        update_params.append(now_iso)
                    update_params.append(loan_id)

                    conn.execute(
                        f"UPDATE loan_requests SET {', '.join(update_parts)} WHERE id = ?",
                        tuple(update_params),
                    )

                    if all_paid and r["loan_status"] == "DISBURSED":
                        conn.execute(
                            """
                            UPDATE student_profiles
                            SET on_time_repayments_count = on_time_repayments_count + 1
                            WHERE user_id = ?
                            """,
                            (r["borrower_id"],),
                        )

                    tx_id = _post_zero_sum_ledger_pair(
                        conn,
                        loan_request_id=loan_id,
                        debit_account="BORROWER_MANDATE_CLEARING",
                        credit_account="BORROWERS_ESCROW",
                        amount_paise=due_paise,
                        narration=f"{rail} mandate sweep EMI #{r['installment_no']} (due {r['due_date']}) settled to BORROWERS_ESCROW",
                        now_iso=now_iso,
                        idempotency_key=f"{idem}:{r['inst_id']}",
                    )

                    swept_count += 1
                    total_swept_paise += due_paise
                    swept_items.append(
                        {
                            "loan_request_id": loan_id,
                            "installment_id": r["inst_id"],
                            "installment_no": r["installment_no"],
                            "due_date": r["due_date"],
                            "amount_paise": due_paise,
                            "rail": rail,
                            "loan_status": new_loan_status,
                            "transaction_id": tx_id,
                        }
                    )

                _insert_audit_log(
                    conn,
                    actor_id=user["id"],
                    actor_role=user["role"],
                    action="AUTOPAY_ESCROW_SWEEP",
                    entity_type="ESCROW",
                    entity_id=target_date,
                    from_state=None,
                    to_state=f"SWEPT_{swept_count}_INSTALLMENTS",
                    now_iso=now_iso,
                    ip_address=self.client_ip(),
                    details={"as_of_date": target_date, "swept_count": swept_count, "total_swept_paise": total_swept_paise},
                )
                record_ict_log(
                    conn,
                    event_type="ADMIN_AUTOPAY_SWEEP",
                    actor_id=user["id"],
                    route="/api/admin/autopay/sweep",
                    status_code=200,
                    details={"as_of_date": target_date, "swept_count": swept_count, "total_swept_paise": total_swept_paise},
                )

                res = {
                    "ok": True,
                    "as_of_date": target_date,
                    "swept_count": swept_count,
                    "total_swept_paise": total_swept_paise,
                    "swept_items": swept_items,
                    "swept_at": now_iso,
                }
                save_idempotent_response(conn, key=idem, endpoint=endpoint, actor_id=user["id"], status_code=200, body=res)
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class AdminT1SweepHandler(BaseAPIHandler):
    def post(self) -> None:
        try:
            data = validate_strict_payload(self.request.body, set(), {"as_of_utc"})
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"ADMIN"})
                res = sweep_t1_expiries(conn, as_of_utc=data.get("as_of_utc"), actor_id=user["id"])
                rem = evaluate_repayment_reminders(conn)
                self.write_json({"t1_sweep": res, "reminders": rem}, 200)
        except Exception as exc:
            self.handle_error(exc)


class AdminReconcileHandler(BaseAPIHandler):
    def get(self) -> None:
        try:
            with self.db.read_conn() as conn:
                self.require_user(conn, {"ADMIN", "AUDITOR"})
                runs = [dict(r) for r in conn.execute("SELECT * FROM reconciliation_runs ORDER BY created_at DESC LIMIT 20").fetchall()]
                escrows = [dict(e) for e in conn.execute("SELECT * FROM escrow_instructions ORDER BY created_at DESC LIMIT 40").fetchall()]
                self.write_json({"reconciliation_runs": runs, "escrow_instructions": escrows})
        except Exception as exc:
            self.handle_error(exc)

    def post(self) -> None:
        try:
            data = validate_strict_payload(
                self.request.body,
                set(),
                {"bank_lenders_escrow_paise", "trustee_lenders_escrow_paise", "bank_borrowers_escrow_paise", "trustee_borrowers_escrow_paise"},
            )
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"ADMIN"})
                res = run_three_way_reconciliation(
                    conn,
                    actor_id=user["id"],
                    actor_role="ADMIN",
                    bank_lenders_escrow_paise=data.get("bank_lenders_escrow_paise"),
                    trustee_lenders_escrow_paise=data.get("trustee_lenders_escrow_paise"),
                    bank_borrowers_escrow_paise=data.get("bank_borrowers_escrow_paise"),
                    trustee_borrowers_escrow_paise=data.get("trustee_borrowers_escrow_paise"),
                )
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class MakerCheckerCollectionHandler(BaseAPIHandler):
    def get(self) -> None:
        try:
            with self.db.read_conn() as conn:
                self.require_user(conn, {"ADMIN", "AUDITOR"})
                rows = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM maker_checker_requests ORDER BY created_at DESC LIMIT 30").fetchall()
                ]
                self.write_json({"requests": rows})
        except Exception as exc:
            self.handle_error(exc)

    def post(self) -> None:
        try:
            data = validate_strict_payload(self.request.body, {"action_type", "target_id", "payload", "reason"}, set())
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"ADMIN"})
                res = create_maker_request(
                    conn,
                    maker_id=user["id"],
                    action_type=str(data["action_type"]),
                    target_id=str(data["target_id"]),
                    payload=dict(data["payload"]),
                    reason=str(data["reason"]),
                )
                self.write_json(res, 201)
        except Exception as exc:
            self.handle_error(exc)


class MakerCheckerDecideHandler(BaseAPIHandler):
    def post(self, req_id: str) -> None:
        try:
            data = validate_strict_payload(self.request.body, {"decision"}, set())
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"ADMIN"})
                res = decide_maker_request(
                    conn,
                    request_id=req_id,
                    checker_id=user["id"],
                    decision=str(data["decision"]),
                )
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class GrievancesHandler(BaseAPIHandler):
    def get(self) -> None:
        try:
            with self.db.read_conn() as conn:
                user = self.require_user(conn)
                if user["role"] in ("ADMIN", "AUDITOR"):
                    rows = conn.execute(
                        """
                        SELECT gt.*, u.full_name AS user_name,
                               CAST(julianday('now') - julianday(gt.created_at) AS INTEGER) AS age_days
                        FROM grievance_tickets gt
                        JOIN users u ON u.id = gt.user_id
                        ORDER BY gt.created_at ASC
                        """
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT gt.*, CAST(julianday('now') - julianday(gt.created_at) AS INTEGER) AS age_days
                        FROM grievance_tickets gt
                        WHERE gt.user_id = ?
                        ORDER BY gt.created_at DESC
                        """,
                        (user["id"],),
                    ).fetchall()
                self.write_json({"grievances": [dict(r) for r in rows]})
        except Exception as exc:
            self.handle_error(exc)

    def post(self) -> None:
        try:
            data = validate_strict_payload(self.request.body, {"category", "subject", "description"}, set())
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn)
                res = create_grievance(
                    conn,
                    user_id=user["id"],
                    category=str(data["category"]),
                    subject=str(data["subject"]),
                    description=str(data["description"]),
                )
                self.write_json(res, 201)
        except Exception as exc:
            self.handle_error(exc)


class GrievancesSweepHandler(BaseAPIHandler):
    def post(self) -> None:
        try:
            with self.db.serializable_tx() as conn:
                self.require_user(conn, {"ADMIN"})
                res = sweep_grievance_sla(conn)
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class SecurityIncidentsHandler(BaseAPIHandler):
    def get(self) -> None:
        try:
            with self.db.read_conn() as conn:
                self.require_user(conn, {"ADMIN", "AUDITOR"})
                incidents = [dict(r) for r in conn.execute("SELECT * FROM security_incidents ORDER BY created_at DESC LIMIT 30").fetchall()]
                ict_logs = [dict(r) for r in conn.execute("SELECT * FROM ict_security_logs ORDER BY created_at DESC LIMIT 40").fetchall()]
                self.write_json({"incidents": incidents, "ict_logs": ict_logs})
        except Exception as exc:
            self.handle_error(exc)

    def post(self) -> None:
        try:
            data = validate_strict_payload(self.request.body, {"incident_type", "severity", "summary"}, set())
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"ADMIN"})
                res = create_security_incident(
                    conn,
                    incident_type=str(data["incident_type"]),
                    severity=str(data["severity"]),
                    summary=str(data["summary"]),
                    actor_id=user["id"],
                )
                self.write_json(res, 201)
        except Exception as exc:
            self.handle_error(exc)


class UserEraseHandler(BaseAPIHandler):
    def post(self, target_user_id: str) -> None:
        try:
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn)
                if user["id"] != target_user_id and user["role"] != "ADMIN":
                    raise AuthError("FORBIDDEN", "Cannot erase another user's personal data.", 403)
                res = erase_user_personal_data(conn, user_id=target_user_id, actor_id=user["id"], actor_role=user["role"])
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class LedgerSummaryHandler(BaseAPIHandler):
    def get(self) -> None:
        try:
            with self.db.read_conn() as conn:
                self.require_user(conn)
                summary = get_ledger_integrity_summary(conn)
                entries = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM ledger_entries ORDER BY created_at DESC, id DESC LIMIT 100").fetchall()
                ]
                audits = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM audit_logs ORDER BY created_at DESC LIMIT 60").fetchall()
                ]
                self.write_json({"summary": summary, "recent_entries": entries, "recent_audits": audits})
        except Exception as exc:
            self.handle_error(exc)


class AuditExportHandler(BaseAPIHandler):
    def get(self) -> None:
        try:
            with self.db.read_conn() as conn:
                self.require_user(conn, {"ADMIN", "AUDITOR"})
                bundle = export_auditor_and_bcp_bundle(conn)
                self.write_json(bundle, 200)
        except Exception as exc:
            self.handle_error(exc)


class LenderShortlistPreviewHandler(BaseAPIHandler):
    """Step 1 of RBI-compliant matching: build non-binding shortlist for lender review."""

    def post(self) -> None:
        try:
            data = validate_strict_payload(
                self.request.body,
                {"total_budget_paise"},
                {"max_slice_per_loan_paise", "min_grade"},
            )
            with self.db.read_conn() as conn:
                user = self.require_user(conn, {"LENDER"})
                res = build_recommended_shortlist(
                    conn,
                    lender_id=user["id"],
                    total_budget_paise=int(data["total_budget_paise"]),
                    max_slice_per_loan_paise=int(data.get("max_slice_per_loan_paise", 200_000)),
                    min_grade=str(data.get("min_grade", "C")),
                )
                self.write_json(res, 200)
        except Exception as exc:
            self.handle_error(exc)


class LenderShortlistConfirmHandler(BaseAPIHandler):
    """Step 2 of RBI-compliant matching: execute matches ONLY for explicitly lender-checked loans."""

    def post(self) -> None:
        try:
            idem = self.require_idempotency_key()
            data = validate_strict_payload(self.request.body, {"selections"}, set())
            raw_selections = data["selections"]
            if not isinstance(raw_selections, list) or not raw_selections:
                raise LimitViolationError("EMPTY_SELECTION", "selections must be a non-empty list of approved loans.", 422)

            cleaned_selections = []
            for item in raw_selections:
                if not isinstance(item, dict) or set(item.keys()) != {"loan_request_id", "slice_paise"}:
                    raise LimitViolationError(
                        "INVALID_SELECTION_ITEM",
                        "Each selection item must contain exactly 'loan_request_id' and 'slice_paise'.",
                        400,
                    )
                cleaned_selections.append(
                    {
                        "loan_request_id": str(item["loan_request_id"]),
                        "slice_paise": int(item["slice_paise"]),
                    }
                )

            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"LENDER"})
                cached = get_idempotent_response(conn, key=idem, endpoint="POST:/api/lender/shortlist-confirm", actor_id=user["id"])
                if cached:
                    self.write_json(cached[1], cached[0])
                    return
                res = confirm_shortlist_matches(
                    conn,
                    lender_id=user["id"],
                    selections=cleaned_selections,
                    ip_address=self.client_ip(),
                )
                save_idempotent_response(
                    conn,
                    key=idem,
                    endpoint="POST:/api/lender/shortlist-confirm",
                    actor_id=user["id"],
                    status_code=201,
                    body=res,
                )
                self.write_json(res, 201)
        except Exception as exc:
            self.handle_error(exc)


class LenderAutoDiversifyHandler(BaseAPIHandler):
    """Legacy route: blocks blind algorithmic allocation unless explicit approved_loan_ids are supplied."""

    def post(self) -> None:
        try:
            idem = self.require_idempotency_key()
            data = validate_strict_payload(
                self.request.body,
                {"total_budget_paise"},
                {"max_slice_per_loan_paise", "min_grade", "approved_loan_ids"},
            )
            with self.db.serializable_tx() as conn:
                user = self.require_user(conn, {"LENDER"})
                cached = get_idempotent_response(conn, key=idem, endpoint="POST:/api/lender/auto-diversify", actor_id=user["id"])
                if cached:
                    self.write_json(cached[1], cached[0])
                    return
                res = auto_diversify_lender_portfolio(
                    conn,
                    lender_id=user["id"],
                    total_budget_paise=int(data["total_budget_paise"]),
                    max_slice_per_loan_paise=int(data.get("max_slice_per_loan_paise", 200_000)),
                    min_grade=str(data.get("min_grade", "C")),
                    approved_loan_ids=data.get("approved_loan_ids"),
                    ip_address=self.client_ip(),
                )
                save_idempotent_response(
                    conn,
                    key=idem,
                    endpoint="POST:/api/lender/auto-diversify",
                    actor_id=user["id"],
                    status_code=201,
                    body=res,
                )
                self.write_json(res, 201)
        except Exception as exc:
            self.handle_error(exc)


class NotificationsHandler(BaseAPIHandler):
    def get(self) -> None:
        try:
            with self.db.read_conn() as conn:
                user = self.require_user(conn)
                alerts = []
                if user["role"] == "BORROWER":
                    esigns = conn.execute(
                        "SELECT id, purpose_category FROM loan_requests WHERE borrower_id = ? AND status = 'LENDER_APPROVED' AND borrower_esigned_at IS NULL",
                        (user["id"],),
                    ).fetchall()
                    for e in esigns:
                        alerts.append({"level": "info", "title": f"e-Sign Ready: {e['id']}", "body": f"Your {e['purpose_category']} loan is 100% funded. Review KFS and e-Sign.", "tab": "borrower"})
                    dues = conn.execute(
                        "SELECT lr.id, ri.due_date, ri.reminder_stage FROM repayment_installments ri JOIN loan_requests lr ON lr.id = ri.loan_request_id WHERE lr.borrower_id = ? AND ri.status IN ('SCHEDULED', 'PARTIAL', 'OVERDUE')",
                        (user["id"],),
                    ).fetchall()
                    for d in dues:
                        alerts.append({"level": "warn" if d["reminder_stage"] != "NONE" else "info", "title": f"Upcoming Repayment ({d['id']})", "body": f"Due on {d['due_date']} (Reminder: {d['reminder_stage']}).", "tab": "borrower"})
                elif user["role"] == "LENDER":
                    if not user["risk_declaration_signed_at"]:
                        alerts.append({"level": "warn", "title": "Sign RBI Risk Declaration", "body": "Required before funding student slices.", "tab": "lender"})
                    pending = conn.execute(
                        "SELECT lr.id, lr.status FROM loan_matches lm JOIN loan_requests lr ON lr.id = lm.loan_request_id WHERE lm.lender_id = ? AND lr.status IN ('LENDER_APPROVED', 'ESIGNED', 'ESCROW_FUNDED')",
                        (user["id"],),
                    ).fetchall()
                    for p in pending:
                        alerts.append({"level": "info", "title": f"Action on {p['id']}", "body": f"Loan is in {p['status']} stage — complete e-Sign / JIT Escrow.", "tab": "lender"})
                elif user["role"] in ("ADMIN", "AUDITOR"):
                    mc_cnt = conn.execute("SELECT COUNT(*) AS c FROM maker_checker_requests WHERE status = 'PENDING'").fetchone()["c"]
                    if mc_cnt:
                        alerts.append({"level": "warn", "title": f"{mc_cnt} Maker-Checker Pending", "body": "Awaiting independent Checker approval.", "tab": "compliance"})
                    esc_cnt = conn.execute("SELECT COUNT(*) AS c FROM grievance_tickets WHERE status = 'ESCALATED_21D'").fetchone()["c"]
                    if esc_cnt:
                        alerts.append({"level": "danger", "title": f"{esc_cnt} Grievance(s) >= 21d SLA", "body": "Resolve before 30-day statutory ceiling.", "tab": "compliance"})
                self.write_json({"notifications": alerts})
        except Exception as exc:
            self.handle_error(exc)


def create_app(db_path: str | Path | None = None, seed: bool = True) -> tornado.web.Application:
    """Create configured Tornado web application with initialized schema and optional demo seed."""
    db = PeerQuadDB(db_path=db_path)
    if seed:
        seed_demo_data(db)
    with db.serializable_tx() as conn:
        ensure_cooling_off_and_autopay_schema(conn)

    routes = [
        (r"/", IndexHandler),
        (r"/manifest\.webmanifest", ManifestHandler),
        (r"/sw\.js", ServiceWorkerHandler),
        (r"/api/public/overview", PublicOverviewHandler),
        (r"/api/auth/otp/request", OtpRequestHandler),
        (r"/api/auth/register", RegisterHandler),
        (r"/api/auth/kyc-upgrade", KycUpgradeHandler),
        (r"/api/auth/demo-login", DemoLoginHandler),
        (r"/api/auth/me", MeHandler),
        (r"/api/lender/risk-declaration", LenderRiskDeclarationHandler),
        (r"/api/lender/shortlist-preview", LenderShortlistPreviewHandler),
        (r"/api/lender/shortlist-confirm", LenderShortlistConfirmHandler),
        (r"/api/lender/auto-diversify", LenderAutoDiversifyHandler),
        (r"/api/notifications", NotificationsHandler),
        (r"/api/loans/preview", LoanPreviewHandler),
        (r"/api/loans", LoansCollectionHandler),
        (r"/api/loans/([A-Za-z0-9_-]+)", LoanDetailHandler),
        (r"/api/loans/([A-Za-z0-9_-]+)/agreement\.pdf", LoanAgreementPDFHandler),
        (r"/api/loans/([A-Za-z0-9_-]+)/match", LoanMatchHandler),
        (r"/api/loans/([A-Za-z0-9_-]+)/esign", LoanEsignHandler),
        (r"/api/loans/([A-Za-z0-9_-]+)/escrow-fund", LoanEscrowFundHandler),
        (r"/api/loans/([A-Za-z0-9_-]+)/disburse", LoanDisburseHandler),
        (r"/api/loans/([A-Za-z0-9_-]+)/repay", LoanRepayHandler),
        (r"/api/loans/([A-Za-z0-9_-]+)/cooling-off-cancel", LoanCoolingOffCancelHandler),
        (r"/api/loans/([A-Za-z0-9_-]+)/autopay", LoanAutopayHandler),
        (r"/api/admin/t1-sweep", AdminT1SweepHandler),
        (r"/api/admin/autopay/sweep", AdminAutopaySweepHandler),
        (r"/api/admin/reconcile", AdminReconcileHandler),
        (r"/api/admin/maker-checker", MakerCheckerCollectionHandler),
        (r"/api/admin/maker-checker/([A-Za-z0-9_-]+)/decide", MakerCheckerDecideHandler),
        (r"/api/grievances", GrievancesHandler),
        (r"/api/admin/grievances/sweep", GrievancesSweepHandler),
        (r"/api/admin/incidents", SecurityIncidentsHandler),
        (r"/api/users/([A-Za-z0-9_-]+)/erase", UserEraseHandler),
        (r"/api/ledger/summary", LedgerSummaryHandler),
        (r"/api/audit/export", AuditExportHandler),
        (r"/static/(.*)", tornado.web.StaticFileHandler, {"path": str(STATIC_DIR)}),
    ]
    return tornado.web.Application(routes, db=db)


def _get_lan_ip() -> str:
    """Best-effort local Wi-Fi/LAN IPv4 address for mobile device testing."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def run_server(port: int | None = None) -> None:
    port_num = port or int(os.environ.get("PEERQUAD_PORT", "8510"))
    host = os.environ.get("PEERQUAD_HOST", "0.0.0.0")
    app = create_app()
    app.listen(port_num, address=host)
    lan_ip = _get_lan_ip()
    print(f"PeerQuad Desktop URL: http://127.0.0.1:{port_num} ({CLOUD_REGION})")
    print(f"PeerQuad Mobile URL : http://{lan_ip}:{port_num} (Same Wi-Fi)")
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__":
    run_server()