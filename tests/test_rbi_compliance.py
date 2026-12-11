"""Automated Verification Suite for RBI NBFC-P2P, DPDP, CERT-In, Progressive KYC, and Ledger Invariants."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

import pytest
import requests
import tornado.httpserver
import tornado.ioloop

from peerquad.api.server import create_app
from peerquad.config import PROHIBITED_MARKETING_PHRASES, ntp_utc_now
from peerquad.db.database import PeerQuadDB
from peerquad.db.seed import seed_demo_data
from peerquad.services.auth_service import register_and_verify_user, sign_lender_risk_declaration
from peerquad.services.compliance_service import (
    get_public_npa_and_rbi_returns,
    run_three_way_reconciliation,
)
from peerquad.services.escrow_service import (
    EscrowComplianceError,
    disburse_from_lenders_escrow,
    fund_lenders_escrow,
    sweep_t1_expiries,
    validate_escrow_segregation,
)
from peerquad.services.ledger_service import get_ledger_integrity_summary
from peerquad.services.loan_service import (
    create_loan_request,
    esign_loan,
    match_loan_slice,
    process_repayment,
)
from peerquad.services.trust_score_service import calculate_campus_trust_score


@pytest.fixture()
def temp_db(tmp_path: Path) -> PeerQuadDB:
    db = PeerQuadDB(db_path=tmp_path / "test_peerquad.db")
    seed_demo_data(db)
    return db


@pytest.fixture()
def live_server(tmp_path: Path):
    db_file = tmp_path / "api_peerquad.db"
    app = create_app(db_path=db_file, seed=True)
    loop = tornado.ioloop.IOLoop(make_current=False)

    ready = threading.Event()
    port_holder = {}

    def _run():
        asyncio_loop = loop.asyncio_loop
        import asyncio
        asyncio.set_event_loop(asyncio_loop)
        server = tornado.httpserver.HTTPServer(app)
        sockets = tornado.netutil.bind_sockets(0, "127.0.0.1")
        port_holder["port"] = sockets[0].getsockname()[1]
        server.add_sockets(sockets)
        ready.set()
        loop.start()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    ready.wait(timeout=5)
    base_url = f"[http://127.0.0.1](http://127.0.0.1):{port_holder['port']}"
    yield base_url, app.settings["db"]
    loop.add_callback(loop.stop)
    t.join(timeout=3)


def _demo_login(base_url: str, user_id: str) -> str:
    r = requests.post(f"{base_url}/api/auth/demo-login", json={"user_id": user_id}, timeout=5)
    assert r.status_code == 200
    return r.json()["session"]["token"]


# ---------------------------------------------------------------------------
# 1. Ledger Zero-Sum Test (100 simulated loans) & DB Immutability Triggers
# ---------------------------------------------------------------------------

def test_ledger_zero_sum_across_100_loans_and_immutability(tmp_path: Path):
    db = PeerQuadDB(db_path=tmp_path / "zero_sum_100.db")
    with db.serializable_tx() as conn:
        borrower = register_and_verify_user(
            conn,
            email="stress.student@iitd.ac.in",
            role="BORROWER",
            full_name="Stress Student",
            dob="2002-04-10",
            college_name="IIT Delhi",
            pan_number="ABCDE1234F",
            bank_account_number="918273645500",
            bank_ifsc="SBIN0001109",
            academic_year=4,
            monthly_allowance_paise=1_500_000,
            stipend_paise=1_000_000,
            skip_otp_for_seed=True,
        )
        conn.execute(
            "UPDATE student_profiles SET on_time_repayments_count = 5, unlocked_limit_paise = 1000000 WHERE user_id = ?",
            (borrower["id"],),
        )
        lender1 = register_and_verify_user(
            conn,
            email="stress.lender1@alumni.in",
            role="LENDER",
            full_name="Stress Lender 1",
            dob="1995-01-01",
            college_name="IIT Delhi Alumni",
            pan_number="BCDEF2345G",
            bank_account_number="817263544411",
            bank_ifsc="HDFC0000240",
            skip_otp_for_seed=True,
        )
        lender2 = register_and_verify_user(
            conn,
            email="stress.lender2@alumni.in",
            role="LENDER",
            full_name="Stress Lender 2",
            dob="1994-02-02",
            college_name="IIT Delhi Alumni",
            pan_number="CDEFG3456H",
            bank_account_number="817263544422",
            bank_ifsc="ICIC0000401",
            skip_otp_for_seed=True,
        )
        sign_lender_risk_declaration(conn, lender_id=lender1["id"])
        sign_lender_risk_declaration(conn, lender_id=lender2["id"])

        for i in range(100):
            principal = 200_000 + (i % 4) * 50_000
            loan = create_loan_request(
                conn,
                borrower_id=borrower["id"],
                purpose_category="Semester Exam Fee",
                purpose_note=f"Cycle {i}",
                principal_paise=principal,
                tenure_days=30,
            )
            slice1 = 100_000
            slice2 = principal - slice1
            match_loan_slice(conn, lender_id=lender1["id"], loan_request_id=loan["id"], slice_paise=slice1)
            match_loan_slice(conn, lender_id=lender2["id"], loan_request_id=loan["id"], slice_paise=slice2)
            esign_loan(conn, loan_request_id=loan["id"], actor_id=borrower["id"], actor_role="BORROWER")
            esign_loan(conn, loan_request_id=loan["id"], actor_id=lender1["id"], actor_role="LENDER")
            esign_loan(conn, loan_request_id=loan["id"], actor_id=lender2["id"], actor_role="LENDER")
            fund_lenders_escrow(
                conn,
                loan_request_id=loan["id"],
                actor_id=lender1["id"],
                actor_role="LENDER",
                idempotency_key=f"STRESS-ESC-{i}",
            )
            disburse_from_lenders_escrow(
                conn,
                loan_request_id=loan["id"],
                actor_id="SYSTEM",
                actor_role="ADMIN",
                idempotency_key=f"STRESS-DISB-{i}",
            )
            total_due = loan["total_repayment_paise"]
            part1 = total_due // 2
            part2 = total_due - part1
            process_repayment(
                conn,
                loan_request_id=loan["id"],
                actor_id=borrower["id"],
                actor_role="BORROWER",
                amount_paise=part1,
                idempotency_key=f"STRESS-REP1-{i}",
            )
            process_repayment(
                conn,
                loan_request_id=loan["id"],
                actor_id=borrower["id"],
                actor_role="BORROWER",
                amount_paise=part2,
                idempotency_key=f"STRESS-REP2-{i}",
            )

        summary = get_ledger_integrity_summary(conn)
        assert summary["entry_count"] > 1000
        assert summary["total_debits_paise"] == summary["total_credits_paise"]
        assert summary["imbalance_paise"] == 0
        assert summary["is_zero_sum"] is True
        assert summary["lenders_escrow_balance_paise"] == 0
        assert summary["borrowers_escrow_balance_paise"] == 0

        recon = run_three_way_reconciliation(conn, actor_id="SYSTEM", actor_role="ADMIN")
        assert recon["status"] == "MATCHED"
        assert recon["mismatch_paise"] == 0

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE ledger_entries SET amount_paise = 1 WHERE rowid = 1")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM ledger_entries WHERE rowid = 1")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE audit_logs SET action = 'TAMPERED' WHERE rowid = 1")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM audit_logs WHERE rowid = 1")


# ---------------------------------------------------------------------------
# 2. RBI Limit-Cap & 18+ Age Gate Rejection Tests (HTTP 422)
# ---------------------------------------------------------------------------

def test_rbi_limit_caps_and_underage_rejection(live_server):
    base_url, db = live_server

    otp_r = requests.post(f"{base_url}/api/auth/otp/request", json={"email": "minor@iitb.ac.in"}, timeout=5)
    assert otp_r.status_code == 200
    minor_otp = otp_r.json()["demo_otp_preview"]
    minor_dob = (ntp_utc_now().date() - timedelta(days=17 * 365)).isoformat()
    reg_minor = requests.post(
        f"{base_url}/api/auth/register",
        json={
            "email": "minor@iitb.ac.in",
            "role": "BORROWER",
            "full_name": "Minor Student",
            "dob": minor_dob,
            "college_name": "IIT Bombay",
            "pan_number": "ABCDE1234F",
            "bank_account_number": "918273645512",
            "bank_ifsc": "SBIN0001109",
            "otp_code": minor_otp,
        },
        timeout=5,
    )
    assert reg_minor.status_code == 422
    assert reg_minor.json()["error"]["code"] == "UNDERAGE_BLOCKED"

    overview = requests.get(f"{base_url}/api/public/overview", timeout=5).json()
    users = overview["demo_directory"]
    aarav = next(u for u in users if "Aarav" in u["full_name"])
    priya = next(u for u in users if "Priya" in u["full_name"])
    rohan_lender = next(u for u in users if "Rohan" in u["full_name"])

    aarav_tok = _demo_login(base_url, aarav["id"])
    r_starter = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {aarav_tok}"},
        json={
            "purpose_category": "Lab Equipment & Books",
            "purpose_note": "Testing Cycle 1 cap",
            "principal_paise": 300_000,
            "tenure_days": 30,
        },
        timeout=5,
    )
    assert r_starter.status_code == 422

    priya_tok = _demo_login(base_url, priya["id"])
    r_tenure = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {priya_tok}"},
        json={
            "purpose_category": "Lab Equipment & Books",
            "purpose_note": "Excessive tenure test",
            "principal_paise": 200_000,
            "tenure_days": 1200,
        },
        timeout=5,
    )
    assert r_tenure.status_code == 422
    assert r_tenure.json()["error"]["code"] == "RBI_TENURE_CAP_EXCEEDED"

    rohan_tok = _demo_login(base_url, rohan_lender["id"])
    r_loan = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {priya_tok}"},
        json={
            "purpose_category": "Lab Equipment & Books",
            "purpose_note": "Cap check loan",
            "principal_paise": 200_000,
            "tenure_days": 30,
        },
        timeout=5,
    )
    assert r_loan.status_code == 201
    loan_id = r_loan.json()["id"]

    with db.serializable_tx() as conn:
        conn.execute(
            "UPDATE users SET external_p2p_exposure_paise = 99910000, ca_net_worth_paise = 0 WHERE id = ?",
            (rohan_lender["id"],),
        )
    r_ca = requests.post(
        f"{base_url}/api/loans/{loan_id}/match",
        headers={"Authorization": f"Bearer {rohan_tok}", "Idempotency-Key": "CA-BLOCK-1"},
        json={"slice_paise": 100_000},
        timeout=5,
    )
    assert r_ca.status_code == 422
    assert r_ca.json()["error"]["code"] == "CA_CERTIFICATE_REQUIRED"

    with db.serializable_tx() as conn:
        conn.execute("UPDATE users SET external_p2p_exposure_paise = 0 WHERE id = ?", (rohan_lender["id"],))
        conn.execute(
            """
            INSERT INTO loan_matches (id, loan_request_id, lender_id, borrower_id, slice_paise, lender_approved_at, status, created_at)
            VALUES ('MCH-PAIRCAP', ?, ?, ?, 4910000, '2026-12-01T00:00:00Z', 'DISBURSED', '2026-12-01T00:00:00Z')
            """,
            (loan_id, rohan_lender["id"], priya["id"]),
        )
    r_pair = requests.post(
        f"{base_url}/api/loans/{loan_id}/match",
        headers={"Authorization": f"Bearer {rohan_tok}", "Idempotency-Key": "PAIR-BLOCK-1"},
        json={"slice_paise": 100_000},
        timeout=5,
    )
    assert r_pair.status_code == 422
    assert r_pair.json()["error"]["code"] == "RBI_SINGLE_PAIR_CAP_EXCEEDED"


# ---------------------------------------------------------------------------
# 3. Escrow Segregation & T+1 Timeout Tests
# ---------------------------------------------------------------------------

def test_escrow_segregation_and_t1_auto_refund(temp_db: PeerQuadDB):
    with pytest.raises(EscrowComplianceError) as exc1:
        validate_escrow_segregation("LENDERS_ESCROW", "OUTBOUND_PAYOUT")
    assert exc1.value.code == "ESCROW_SEGREGATION_VIOLATION"

    with pytest.raises(EscrowComplianceError) as exc2:
        validate_escrow_segregation("BORROWERS_ESCROW", "OUTBOUND_DISBURSAL")
    assert exc2.value.code == "ESCROW_SEGREGATION_VIOLATION"

    with temp_db.serializable_tx() as conn:
        borrower = conn.execute("SELECT id FROM users WHERE email = 'dev.joshi@iiith.ac.in'").fetchone()["id"]
        lender = conn.execute("SELECT id FROM users WHERE role = 'LENDER' LIMIT 1").fetchone()["id"]
        loan = create_loan_request(
            conn,
            borrower_id=borrower,
            purpose_category="Hostel & Mess Dues",
            purpose_note="T+1 expiry test",
            principal_paise=100_000,
            tenure_days=30,
        )
        match_loan_slice(conn, lender_id=lender, loan_request_id=loan["id"], slice_paise=100_000)
        esign_loan(conn, loan_request_id=loan["id"], actor_id=borrower, actor_role="BORROWER")
        esign_loan(conn, loan_request_id=loan["id"], actor_id=lender, actor_role="LENDER")

        old_ts = (ntp_utc_now() - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fund_lenders_escrow(
            conn,
            loan_request_id=loan["id"],
            actor_id=lender,
            actor_role="LENDER",
            idempotency_key="T1-TEST-FUND",
            funded_at_override=old_ts,
        )

        sweep = sweep_t1_expiries(conn)
        assert sweep["expired_flagged_count"] >= 1
        assert len(sweep["auto_refunded_ids"]) >= 1

        updated_loan = conn.execute("SELECT status FROM loan_requests WHERE id = ?", (loan["id"],)).fetchone()
        assert updated_loan["status"] == "REFUNDED"
        assert get_ledger_integrity_summary(conn)["is_zero_sum"] is True


# ---------------------------------------------------------------------------
# 4. Disbursal Hard-Gate Tests
# ---------------------------------------------------------------------------

def test_disbursal_hard_gates(temp_db: PeerQuadDB):
    with temp_db.serializable_tx() as conn:
        borrower = conn.execute("SELECT id FROM users WHERE email = 'dev.joshi@iiith.ac.in'").fetchone()["id"]
        lender = conn.execute("SELECT id FROM users WHERE role = 'LENDER' LIMIT 1").fetchone()["id"]
        loan = create_loan_request(
            conn,
            borrower_id=borrower,
            purpose_category="Semester Exam Fee",
            purpose_note="Disbursal gate test",
            principal_paise=100_000,
            tenure_days=30,
        )
        match_loan_slice(conn, lender_id=lender, loan_request_id=loan["id"], slice_paise=100_000)

        with pytest.raises(EscrowComplianceError):
            fund_lenders_escrow(
                conn, loan_request_id=loan["id"], actor_id=lender, actor_role="LENDER", idempotency_key="GATE-1"
            )
        with pytest.raises(EscrowComplianceError):
            disburse_from_lenders_escrow(
                conn, loan_request_id=loan["id"], actor_id="USR-ADMIN-MKR", actor_role="ADMIN", idempotency_key="GATE-2"
            )

        esign_loan(conn, loan_request_id=loan["id"], actor_id=borrower, actor_role="BORROWER")
        esign_loan(conn, loan_request_id=loan["id"], actor_id=lender, actor_role="LENDER")
        fund_lenders_escrow(
            conn, loan_request_id=loan["id"], actor_id=lender, actor_role="LENDER", idempotency_key="GATE-3"
        )
        conn.execute("UPDATE users SET risk_declaration_signed_at = NULL WHERE id = ?", (lender,))
        with pytest.raises(EscrowComplianceError) as exc:
            disburse_from_lenders_escrow(
                conn, loan_request_id=loan["id"], actor_id="USR-ADMIN-MKR", actor_role="ADMIN", idempotency_key="GATE-4"
            )
        assert exc.value.code == "DISBURSAL_GATE_RISK_DECLARATION"


# ---------------------------------------------------------------------------
# 5. Security, Privacy, BOLA, Idempotency, Maker-Checker & OTP Rate-Limit Tests
# ---------------------------------------------------------------------------

def test_security_privacy_bola_idempotency_maker_checker_otp_ratelimit(live_server):
    base_url, db = live_server
    overview = requests.get(f"{base_url}/api/public/overview", timeout=5).json()
    users = overview["demo_directory"]

    for u in users:
        assert "password_hash" not in u
        assert "pan_encrypted" not in u
        assert "bank_account_encrypted" not in u
        if u["pan_masked"]:
            assert u["pan_masked"].startswith("XXXXXX")
        if u["bank_account_masked"]:
            assert u["bank_account_masked"].startswith("XXXX")

    aarav = next(u for u in users if "Aarav" in u["full_name"])
    priya = next(u for u in users if "Priya" in u["full_name"])
    rohan = next(u for u in users if "Rohan" in u["full_name"])

    aarav_tok = _demo_login(base_url, aarav["id"])
    priya_tok = _demo_login(base_url, priya["id"])
    rohan_tok = _demo_login(base_url, rohan["id"])

    priya_loans = requests.get(
        f"{base_url}/api/loans", headers={"Authorization": f"Bearer {priya_tok}"}, timeout=5
    ).json()["loans"]
    assert len(priya_loans) >= 1
    priya_loan_id = priya_loans[0]["id"]

    bola_resp = requests.get(
        f"{base_url}/api/loans/{priya_loan_id}",
        headers={"Authorization": f"Bearer {aarav_tok}"},
        timeout=5,
    )
    assert bola_resp.status_code == 403

    own_detail = requests.get(
        f"{base_url}/api/loans/{priya_loan_id}",
        headers={"Authorization": f"Bearer {priya_tok}"},
        timeout=5,
    ).json()
    for m in own_detail["matches"]:
        assert m["lender_id"].startswith("ANON_PEER_LENDER_")
        assert rohan["id"] not in json.dumps(own_detail)

    pdf_resp = requests.get(
        f"{base_url}/api/loans/{priya_loan_id}/agreement.pdf",
        headers={"Authorization": f"Bearer {priya_tok}"},
        timeout=5,
    )
    assert pdf_resp.status_code == 200
    assert pdf_resp.content.startswith(b"%PDF-")

    aarav_loans = requests.get(
        f"{base_url}/api/loans", headers={"Authorization": f"Bearer {aarav_tok}"}, timeout=5
    ).json()["loans"]
    open_loan_id = next(l["id"] for l in aarav_loans if l["status"] == "MATCHED")
    idem_headers = {"Authorization": f"Bearer {rohan_tok}", "Idempotency-Key": "IDEM-MATCH-99"}
    r1 = requests.post(f"{base_url}/api/loans/{open_loan_id}/match", headers=idem_headers, json={"slice_paise": 100_000}, timeout=5)
    assert r1.status_code == 201
    r2 = requests.post(f"{base_url}/api/loans/{open_loan_id}/match", headers=idem_headers, json={"slice_paise": 100_000}, timeout=5)
    assert r2.status_code == 201
    assert r1.json()["match_id"] == r2.json()["match_id"]

    maker_tok = _demo_login(base_url, "USR-ADMIN-MKR")
    checker_tok = _demo_login(base_url, "USR-ADMIN-CHK")
    mc_create = requests.post(
        f"{base_url}/api/admin/maker-checker",
        headers={"Authorization": f"Bearer {maker_tok}"},
        json={
            "action_type": "FEE_CONFIG_UPDATE",
            "target_id": "FEE_BPS",
            "payload": {"fee_bps": 300},
            "reason": "Quarterly verification",
        },
        timeout=5,
    )
    assert mc_create.status_code == 201
    mc_id = mc_create.json()["id"]

    self_approve = requests.post(
        f"{base_url}/api/admin/maker-checker/{mc_id}/decide",
        headers={"Authorization": f"Bearer {maker_tok}"},
        json={"decision": "APPROVED"},
        timeout=5,
    )
    assert self_approve.status_code == 403
    assert self_approve.json()["error"]["code"] == "MAKER_CHECKER_SELF_APPROVAL_FORBIDDEN"

    checker_approve = requests.post(
        f"{base_url}/api/admin/maker-checker/{mc_id}/decide",
        headers={"Authorization": f"Bearer {checker_tok}"},
        json={"decision": "APPROVED"},
        timeout=5,
    )
    assert checker_approve.status_code == 200
    assert checker_approve.json()["status"] == "APPROVED"

    for _ in range(3):
        ok_otp = requests.post(f"{base_url}/api/auth/otp/request", json={"email": "ratelimit@iitb.ac.in"}, timeout=5)
        assert ok_otp.status_code == 200
    blocked_otp = requests.post(f"{base_url}/api/auth/otp/request", json={"email": "ratelimit@iitb.ac.in"}, timeout=5)
    assert blocked_otp.status_code == 429

    unknown_field_resp = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {priya_tok}"},
        json={
            "purpose_category": "Lab Equipment & Books",
            "purpose_note": "Valid note",
            "principal_paise": 100_000,
            "tenure_days": 30,
            "hacked_admin_override": True,
        },
        timeout=5,
    )
    assert unknown_field_resp.status_code == 400
    assert unknown_field_resp.json()["error"]["code"] == "UNKNOWN_FIELDS"

    home = requests.get(f"{base_url}/", timeout=5)
    assert home.headers.get("X-Content-Type-Options") == "nosniff"
    assert home.headers.get("X-Frame-Options") == "DENY"
    assert "Content-Security-Policy" in home.headers


# ---------------------------------------------------------------------------
# 6. Trust Score, Prohibited Copy, Grievance 21d Escalation & DPDP Erasure
# ---------------------------------------------------------------------------

def test_trust_score_grievance_dpdp_erasure_and_ui_copy(temp_db: PeerQuadDB):
    starter = calculate_campus_trust_score(
        academic_year=1,
        college_domain_verified=True,
        monthly_allowance_paise=600_000,
        stipend_paise=0,
        aa_consent_verified=True,
        on_time_repayments_count=0,
    )
    assert starter.unlocked_limit_paise == 200_000

    repeat = calculate_campus_trust_score(
        academic_year=4,
        college_domain_verified=True,
        monthly_allowance_paise=1_000_000,
        stipend_paise=1_500_000,
        aa_consent_verified=True,
        on_time_repayments_count=3,
    )
    assert repeat.grade == "A"
    assert repeat.unlocked_limit_paise == 5_000_000

    with temp_db.read_conn() as conn:
        escalated = conn.execute("SELECT COUNT(*) AS cnt FROM grievance_tickets WHERE status = 'ESCALATED_21D'").fetchone()
        assert int(escalated["cnt"]) >= 1
        npa_returns = get_public_npa_and_rbi_returns(conn)
        assert npa_returns["anti_cug_audit"]["lender_eligibility_policy"] == "OPEN_ANY_KYC_VERIFIED_INDIAN_RESIDENT"
        assert npa_returns["quarterly_rbi_return"]["lsp_fee_routing"] == "PARTNER_NBFC_ESCROW_LSP_INVOICE"

    web_dir = Path(__file__).resolve().parent.parent / "web"
    ui_text = (web_dir / "index.html").read_text(encoding="utf-8").lower() + (web_dir / "app.js").read_text(encoding="utf-8").lower()
    for phrase in PROHIBITED_MARKETING_PHRASES:
        assert phrase not in ui_text, f"Prohibited RBI marketing phrase found in UI: {phrase}"


# ---------------------------------------------------------------------------
# 7. Full End-to-End HTTP Lifecycle, BCP/Auditor Export & DPDP Erasure
# ---------------------------------------------------------------------------

def test_full_http_e2e_lifecycle_and_dpdp_erasure(live_server):
    base_url, db = live_server

    otp_s = requests.post(f"{base_url}/api/auth/otp/request", json={"email": "e2e.student@iitk.ac.in"}, timeout=5)
    assert otp_s.status_code == 200
    s_reg = requests.post(
        f"{base_url}/api/auth/register",
        json={
            "email": "e2e.student@iitk.ac.in",
            "role": "BORROWER",
            "full_name": "E2E Student",
            "dob": "2003-09-12",
            "college_name": "IIT Kanpur",
            "pan_number": "PQRSX1234L",
            "bank_account_number": "918273645999",
            "bank_ifsc": "SBIN0001161",
            "otp_code": otp_s.json()["demo_otp_preview"],
            "academic_year": 3,
            "monthly_allowance_paise": 1_000_000,
        },
        timeout=5,
    )
    assert s_reg.status_code == 201
    b_tok = s_reg.json()["session"]["token"]
    b_id = s_reg.json()["user"]["id"]

    otp_l = requests.post(f"{base_url}/api/auth/otp/request", json={"email": "e2e.lender@openretail.in"}, timeout=5)
    assert otp_l.status_code == 200
    l_reg = requests.post(
        f"{base_url}/api/auth/register",
        json={
            "email": "e2e.lender@openretail.in",
            "role": "LENDER",
            "full_name": "E2E Retail Lender",
            "dob": "1994-05-20",
            "college_name": "Open Marketplace",
            "pan_number": "LMNOP5678Q",
            "bank_account_number": "817263544999",
            "bank_ifsc": "HDFC0000240",
            "otp_code": otp_l.json()["demo_otp_preview"],
        },
        timeout=5,
    )
    assert l_reg.status_code == 201
    l_tok = l_reg.json()["session"]["token"]

    risk_res = requests.post(
        f"{base_url}/api/lender/risk-declaration",
        headers={"Authorization": f"Bearer {l_tok}"},
        json={"accepted_principal_loss_risk": True, "external_p2p_exposure_paise": 0},
        timeout=5,
    )
    assert risk_res.status_code == 200

    prev = requests.post(
        f"{base_url}/api/loans/preview",
        json={"principal_paise": 150_000, "tenure_days": 30, "grade": "B"},
        timeout=5,
    )
    assert prev.status_code == 200
    assert prev.json()["platform_fee_paise"] == 4500

    loan_res = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {b_tok}"},
        json={
            "purpose_category": "Semester Exam Fee",
            "purpose_note": "E2E exam registration fee",
            "principal_paise": 150_000,
            "tenure_days": 30,
            "preferred_repayment_day": 5,
        },
        timeout=5,
    )
    assert loan_res.status_code == 201
    loan_id = loan_res.json()["id"]
    total_due = loan_res.json()["total_repayment_paise"]

    m_res = requests.post(
        f"{base_url}/api/loans/{loan_id}/match",
        headers={"Authorization": f"Bearer {l_tok}", "Idempotency-Key": "E2E-M-1"},
        json={"slice_paise": 150_000},
        timeout=5,
    )
    assert m_res.status_code == 201
    assert m_res.json()["status"] == "LENDER_APPROVED"

    assert requests.post(
        f"{base_url}/api/loans/{loan_id}/esign",
        headers={"Authorization": f"Bearer {b_tok}"},
        json={"accepted_kfs": True},
        timeout=5,
    ).status_code == 200

    l_es = requests.post(
        f"{base_url}/api/loans/{loan_id}/esign",
        headers={"Authorization": f"Bearer {l_tok}"},
        json={"accepted_kfs": True},
        timeout=5,
    )
    assert l_es.status_code == 200
    assert l_es.json()["all_parties_esigned"] is True

    esc = requests.post(
        f"{base_url}/api/loans/{loan_id}/escrow-fund",
        headers={"Authorization": f"Bearer {l_tok}", "Idempotency-Key": "E2E-ESC-1"},
        json={},
        timeout=5,
    )
    assert esc.status_code == 200
    assert esc.json()["status"] == "ESCROW_FUNDED"

    disb = requests.post(
        f"{base_url}/api/loans/{loan_id}/disburse",
        headers={"Authorization": f"Bearer {l_tok}", "Idempotency-Key": "E2E-DISB-1"},
        json={},
        timeout=5,
    )
    assert disb.status_code == 200
    assert disb.json()["status"] == "DISBURSED"

    rep = requests.post(
        f"{base_url}/api/loans/{loan_id}/repay",
        headers={"Authorization": f"Bearer {b_tok}", "Idempotency-Key": "E2E-REP-1"},
        json={"amount_paise": total_due},
        timeout=5,
    )
    assert rep.status_code == 200
    assert rep.json()["status"] == "REPAID"

    aud_tok = _demo_login(base_url, "USR-AUDITOR-1")
    bundle = requests.get(f"{base_url}/api/audit/export", headers={"Authorization": f"Bearer {aud_tok}"}, timeout=5)
    assert bundle.status_code == 200
    b_json = bundle.json()
    assert b_json["ledger_integrity"]["is_zero_sum"] is True
    assert len(b_json["bcp_backup_servicer_portfolio"]["active_and_historical_loans"]) >= 1

    er = requests.post(
        f"{base_url}/api/users/{b_id}/erase",
        headers={"Authorization": f"Bearer {b_tok}"},
        json={},
        timeout=5,
    )
    assert er.status_code == 200
    assert er.json()["status"] == "ERASED"
    me_after = requests.get(f"{base_url}/api/auth/me", headers={"Authorization": f"Bearer {b_tok}"}, timeout=5)
    assert me_after.status_code == 401


# ---------------------------------------------------------------------------
# 8. ₹50k Max Cap, Multi-EMI, RBI-Compliant Shortlist Cart & PWA
# ---------------------------------------------------------------------------

def test_50k_cap_expanded_reasons_multi_emi_shortlist_and_pwa(live_server):
    base_url, db = live_server

    assert requests.get(f"{base_url}/manifest.webmanifest", timeout=5).status_code == 200
    assert requests.get(f"{base_url}/sw.js", timeout=5).status_code == 200
    assert requests.get(f"{base_url}/static/icon.svg", timeout=5).status_code == 200

    overview = requests.get(f"{base_url}/api/public/overview", timeout=5).json()
    assert overview["meta"]["max_campus_cap_paise"] == 5_000_000
    assert "College Trips & Educational Tours" in overview["meta"]["purpose_categories"]
    assert "Other" in overview["meta"]["purpose_categories"]

    users = overview["demo_directory"]
    dev = next(u for u in users if "Dev" in u["full_name"])
    priya = next(u for u in users if "Priya" in u["full_name"])
    megha = next(u for u in users if "Megha" in u["full_name"])

    dev_tok = _demo_login(base_url, dev["id"])
    priya_tok = _demo_login(base_url, priya["id"])
    megha_tok = _demo_login(base_url, megha["id"])

    n_resp = requests.get(f"{base_url}/api/notifications", headers={"Authorization": f"Bearer {priya_tok}"}, timeout=5)
    assert n_resp.status_code == 200
    assert "notifications" in n_resp.json()

    over_50k = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {dev_tok}"},
        json={
            "purpose_category": "College Trips & Educational Tours",
            "purpose_note": "Over-cap test",
            "principal_paise": 5_010_000,
            "tenure_days": 90,
        },
        timeout=5,
    )
    assert over_50k.status_code == 422
    assert over_50k.json()["error"]["code"] == "CAMPUS_BORROWER_CAP_EXCEEDED"

    bad_other = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {dev_tok}"},
        json={
            "purpose_category": "Other",
            "purpose_note": "no",
            "principal_paise": 100_000,
            "tenure_days": 30,
        },
        timeout=5,
    )
    assert bad_other.status_code == 400
    assert bad_other.json()["error"]["code"] == "OTHER_REASON_REQUIRED"

    trip_loan = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {dev_tok}"},
        json={
            "purpose_category": "College Trips & Educational Tours",
            "purpose_note": "International robotics competition & batch trip travel",
            "principal_paise": 4_500_000,
            "tenure_days": 90,
            "installment_count": 3,
        },
        timeout=5,
    )
    assert trip_loan.status_code == 201
    t_id = trip_loan.json()["id"]
    total_due = trip_loan.json()["total_repayment_paise"]

    assert requests.post(
        f"{base_url}/api/loans/{t_id}/match",
        headers={"Authorization": f"Bearer {megha_tok}", "Idempotency-Key": "50K-M-1"},
        json={"slice_paise": 4_500_000},
        timeout=5,
    ).status_code == 201
    assert requests.post(f"{base_url}/api/loans/{t_id}/esign", headers={"Authorization": f"Bearer {dev_tok}"}, json={"accepted_kfs": True}, timeout=5).status_code == 200
    assert requests.post(f"{base_url}/api/loans/{t_id}/esign", headers={"Authorization": f"Bearer {megha_tok}"}, json={"accepted_kfs": True}, timeout=5).status_code == 200
    assert requests.post(f"{base_url}/api/loans/{t_id}/escrow-fund", headers={"Authorization": f"Bearer {megha_tok}", "Idempotency-Key": "50K-ESC-1"}, json={}, timeout=5).status_code == 200
    disb = requests.post(f"{base_url}/api/loans/{t_id}/disburse", headers={"Authorization": f"Bearer {megha_tok}", "Idempotency-Key": "50K-DISB-1"}, json={}, timeout=5)
    assert disb.status_code == 200
    assert len(disb.json()["installments"]) == 3

    emi1 = disb.json()["installments"][0]["total_paise"]
    rep1 = requests.post(
        f"{base_url}/api/loans/{t_id}/repay",
        headers={"Authorization": f"Bearer {dev_tok}", "Idempotency-Key": "50K-REP-1"},
        json={"amount_paise": emi1},
        timeout=5,
    )
    assert rep1.status_code == 200
    assert rep1.json()["status"] == "DISBURSED"

    rep2 = requests.post(
        f"{base_url}/api/loans/{t_id}/repay",
        headers={"Authorization": f"Bearer {dev_tok}", "Idempotency-Key": "50K-REP-2"},
        json={"amount_paise": total_due - emi1},
        timeout=5,
    )
    assert rep2.status_code == 200
    assert rep2.json()["status"] == "REPAID"

    # Blind algorithmic auto-invest without explicit approved_loan_ids must be blocked (HTTP 422)
    blocked_div = requests.post(
        f"{base_url}/api/lender/auto-diversify",
        headers={"Authorization": f"Bearer {megha_tok}", "Idempotency-Key": "AUTO-DIV-BLOCK"},
        json={"total_budget_paise": 500_000, "max_slice_per_loan_paise": 200_000, "min_grade": "C"},
        timeout=5,
    )
    assert blocked_div.status_code == 422
    assert blocked_div.json()["error"]["code"] == "ALGORITHMIC_AUTO_INVEST_PROHIBITED"

    # Step 1: Preview candidate shortlist (non-binding)
    preview_resp = requests.post(
        f"{base_url}/api/lender/shortlist-preview",
        headers={"Authorization": f"Bearer {megha_tok}"},
        json={"total_budget_paise": 500_000, "max_slice_per_loan_paise": 200_000, "min_grade": "C"},
        timeout=5,
    )
    assert preview_resp.status_code == 200
    preview_data = preview_resp.json()
    assert preview_data["mode"] == "PREVIEW_REQUIRES_EXPLICIT_APPROVAL"
    assert preview_data["shortlist_count"] >= 2

    # Step 2: Explicitly confirm lender-selected loans from the cart
    selections = [
        {"loan_request_id": item["loan_request_id"], "slice_paise": item["recommended_slice_paise"]}
        for item in preview_data["shortlist_items"]
    ]
    confirm_resp = requests.post(
        f"{base_url}/api/lender/shortlist-confirm",
        headers={"Authorization": f"Bearer {megha_tok}", "Idempotency-Key": "CART-CONFIRM-1"},
        json={"selections": selections},
        timeout=5,
    )
    assert confirm_resp.status_code == 201
    assert confirm_resp.json()["allocated_count"] >= 2

    ledger = requests.get(f"{base_url}/api/ledger/summary", headers={"Authorization": f"Bearer {megha_tok}"}, timeout=5).json()
    assert ledger["summary"]["is_zero_sum"] is True


# ---------------------------------------------------------------------------
# 9. ₹1,000 Micro-Loan Floor & 3-Tier Progressive KYC Verification
# ---------------------------------------------------------------------------

def test_min_1000_floor_and_progressive_kyc_tiers(live_server):
    base_url, db = live_server

    # 1. Tier 1 Light KYC registration (Email OTP + PAN + UPI VPA only; no upfront bank penny-drop or AA)
    otp_t1 = requests.post(f"{base_url}/api/auth/otp/request", json={"email": "tier1.student@iitm.ac.in"}, timeout=5)
    assert otp_t1.status_code == 200
    t1_reg = requests.post(
        f"{base_url}/api/auth/register",
        json={
            "email": "tier1.student@iitm.ac.in",
            "role": "BORROWER",
            "full_name": "Tier One Student",
            "dob": "2004-06-10",
            "college_name": "IIT Madras",
            "pan_number": "WXYZA1234B",
            "upi_vpa": "tier1.student@okicici",
            "kyc_tier": "TIER_1_LIGHT",
            "aa_consent": False,
            "otp_code": otp_t1.json()["demo_otp_preview"],
            "academic_year": 2,
            "monthly_allowance_paise": 900_000,
        },
        timeout=5,
    )
    assert t1_reg.status_code == 201
    t1_user = t1_reg.json()["user"]
    assert t1_user["kyc_tier"] == "TIER_1_LIGHT"
    assert t1_user["upi_vpa"] == "tier1.student@okicici"
    t1_tok = t1_reg.json()["session"]["token"]

    # 2. Enforce ₹1,000 minimum ticket floor (₹500 must fail with BELOW_MIN_TICKET)
    below_min = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {t1_tok}"},
        json={
            "purpose_category": "Semester Exam Fee",
            "purpose_note": "Sub-1000 loan attempt",
            "principal_paise": 50_000,
            "tenure_days": 30,
        },
        timeout=5,
    )
    assert below_min.status_code == 422
    assert below_min.json()["error"]["code"] == "BELOW_MIN_TICKET"

    # 3. Tier 1 Light KYC blocks borrowing > ₹3,000 with KYC_TIER_UPGRADE_REQUIRED
    over_t1 = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {t1_tok}"},
        json={
            "purpose_category": "Semester Exam Fee",
            "purpose_note": "Above Tier 1 ₹3,000 cap",
            "principal_paise": 350_000,
            "tenure_days": 30,
        },
        timeout=5,
    )
    assert over_t1.status_code == 422
    assert over_t1.json()["error"]["code"] == "KYC_TIER_UPGRADE_REQUIRED"

    # 4. Valid ₹1,500 loan on Tier 1 succeeds
    ok_t1 = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {t1_tok}"},
        json={
            "purpose_category": "Semester Exam Fee",
            "purpose_note": "Tier 1 UPI verified exam fee loan",
            "principal_paise": 150_000,
            "tenure_days": 30,
        },
        timeout=5,
    )
    assert ok_t1.status_code == 201
    t1_loan_id = ok_t1.json()["id"]

    # 5. Enforce ₹1,000 minimum lender slice (₹500 slice must fail with INVALID_SLICE_AMOUNT)
    overview = requests.get(f"{base_url}/api/public/overview", timeout=5).json()
    rohan = next(u for u in overview["demo_directory"] if "Rohan" in u["full_name"])
    rohan_tok = _demo_login(base_url, rohan["id"])

    sub_slice = requests.post(
        f"{base_url}/api/loans/{t1_loan_id}/match",
        headers={"Authorization": f"Bearer {rohan_tok}", "Idempotency-Key": "SUB-SLICE-1"},
        json={"slice_paise": 50_000},
        timeout=5,
    )
    assert sub_slice.status_code == 422
    assert sub_slice.json()["error"]["code"] == "INVALID_SLICE_AMOUNT"

    # 6. Step-up KYC Upgrade: TIER_1_LIGHT -> TIER_2_BANK -> TIER_3_FULL
    up_t2 = requests.post(
        f"{base_url}/api/auth/kyc-upgrade",
        headers={"Authorization": f"Bearer {t1_tok}"},
        json={
            "target_tier": "TIER_2_BANK",
            "bank_account_number": "918273645888",
            "bank_ifsc": "HDFC0001234",
        },
        timeout=5,
    )
    assert up_t2.status_code == 200
    assert up_t2.json()["kyc_tier"] == "TIER_2_BANK"
    assert up_t2.json()["penny_drop_verified"] is True

    # Simulate 2 clean cycles on student profile; Tier 2 still caps borrowing at ₹10,000 until Tier 3 AA
    with db.serializable_tx() as conn:
        conn.execute(
            "UPDATE student_profiles SET on_time_repayments_count = 2, unlocked_limit_paise = 1000000 WHERE user_id = ?",
            (t1_user["id"],),
        )
    over_t2 = requests.post(
        f"{base_url}/api/loans",
        headers={"Authorization": f"Bearer {t1_tok}"},
        json={
            "purpose_category": "Laptop / Tech Upgrade",
            "purpose_note": "Above Tier 2 ₹10,000 cap",
            "principal_paise": 1_200_000,
            "tenure_days": 60,
        },
        timeout=5,
    )
    assert over_t2.status_code == 422
    assert over_t2.json()["error"]["code"] == "KYC_TIER_UPGRADE_REQUIRED"

    up_t3 = requests.post(
        f"{base_url}/api/auth/kyc-upgrade",
        headers={"Authorization": f"Bearer {t1_tok}"},
        json={
            "target_tier": "TIER_3_FULL",
            "aa_consent": True,
        },
        timeout=5,
    )
    assert up_t3.status_code == 200
    assert up_t3.json()["kyc_tier"] == "TIER_3_FULL"
    assert up_t3.json()["unlocked_limit_paise"] == 2_500_000


def test_wsgi_app_entrypoint_exports_and_serves():
    import io
    from peerquad.app import app, application

    assert callable(app)
    assert app is application

    captured = {}

    def start_response(status, hdrs):
        captured["status"] = status
        captured["headers"] = dict(hdrs)

    env = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/api/public/overview",
        "QUERY_STRING": "",
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "HTTP_HOST": "localhost",
        "CONTENT_LENGTH": "0",
        "wsgi.input": io.BytesIO(b""),
    }
    body = b"".join(app(env, start_response))
    assert captured["status"].startswith("200")
    data = json.loads(body.decode("utf-8"))
    assert data["meta"]["max_campus_cap_paise"] == 5_000_000