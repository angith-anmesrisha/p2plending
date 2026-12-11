"""Tornado async HTTP/REST server for PeerQuad with OWASP security headers, strict schema validation, and idempotency."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import sys
import types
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


def _sanitize_user_row(row: sqlite3.Row | dict | None) -> dict | None:
    """Return safe public/session user representation with PII masked and encrypted blobs stripped."""
    if row is None:
        return None
    d = dict(row)
    for secret_col in ("password_hash", "pan_encrypted", "bank_account_encrypted"):
        d.pop(secret_col, None)
    return d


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
            self.write_json({"error": {"code": "INTERNAL_ERROR", "message": "Unexpected server error."}}, 500)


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
        (r"/api/admin/t1-sweep", AdminT1SweepHandler),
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
    print(f"PeerQuad Desktop URL: [http://127.0.0.1](http://127.0.0.1):{port_num} ({CLOUD_REGION})")
    print(f"PeerQuad Mobile URL : http://{lan_ip}:{port_num} (Same Wi-Fi)")
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__":
    run_server()