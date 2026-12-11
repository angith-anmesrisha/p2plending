"""Deterministic seed script: 5 verified students (across Progressive KYC tiers), 3 lenders, Admins, Auditor, and lifecycle loans."""

from __future__ import annotations

from datetime import timedelta

from peerquad.config import ntp_utc_now
from peerquad.db.database import PeerQuadDB
from peerquad.services.audit_service import record_audit
from peerquad.services.auth_service import (
    register_and_verify_user,
    sign_lender_risk_declaration,
)
from peerquad.services.compliance_service import (
    create_grievance,
    create_maker_request,
    run_three_way_reconciliation,
    sweep_grievance_sla,
)
from peerquad.services.crypto_service import hash_password
from peerquad.services.escrow_service import disburse_from_lenders_escrow, fund_lenders_escrow
from peerquad.services.loan_service import (
    create_loan_request,
    esign_loan,
    match_loan_slice,
    process_repayment,
)
from peerquad.services.trust_score_service import calculate_campus_trust_score


def seed_demo_data(db: PeerQuadDB, force: bool = False) -> dict:
    """Populate database with 5 verified students, 3 peer lenders, Admins, Auditor, and compliant sample loans."""
    with db.serializable_tx() as conn:
        existing = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
        if existing > 0 and not force:
            return {"seeded": False, "user_count": int(existing)}

        now = ntp_utc_now()
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

        # 1. Seed Admin Maker, Admin Checker, and Read-Only CISA Auditor
        privileged_users = [
            ("USR-ADMIN-MKR", "maker.admin@peerquad.in", "ADMIN", "Siddharth Rao (Compliance Maker)", "1991-04-12"),
            ("USR-ADMIN-CHK", "checker.admin@peerquad.in", "ADMIN", "Ananya Iyer (Compliance Checker)", "1989-11-03"),
            ("USR-AUDITOR-1", "cisa.audit@peerquad.in", "AUDITOR", "Vikram Menon (CISA External Auditor)", "1985-07-19"),
        ]
        for uid, email, role, name, dob in privileged_users:
            conn.execute(
                """
                INSERT INTO users (
                    id, email, role, full_name, dob, age_verified, college_name,
                    college_domain_verified, acquisition_source, password_hash,
                    pan_masked, bank_account_masked, penny_drop_verified, kyc_tier, kyc_status, created_at
                ) VALUES (?, ?, ?, ?, ?, 1, 'PeerQuad Compliance', 1, 'INTERNAL', ?, 'XXXXXX999Z', 'XXXXXXXX0001', 1, 'TIER_3_FULL', 'VERIFIED', ?)
                """,
                (uid, email, role, name, dob, hash_password("PeerQuadAdmin#2026"), now_iso),
            )

        # 2. Seed 5 Verified Student Borrowers across Progressive KYC Tiers
        students_spec = [
            {
                "email": "aarav.verma@iitb.ac.in",
                "name": "Aarav Verma",
                "dob": "2005-03-14",
                "college": "IIT Bombay",
                "pan": "ABCDE1234F",
                "upi": "aarav.verma@okicici",
                "acct": "918273645501",
                "ifsc": "SBIN0001109",
                "kyc_tier": "TIER_3_FULL",
                "aa_consent": True,
                "year": 2,
                "allowance": 800_000,   # ₹8,000/mo
                "stipend": 0,
                "inflow_day": 5,
                "clean_cycles": 0,      # Starter Cycle 1 (₹2,000 cap)
                "acq": "CAMPUS_CLUB_EVENT",
            },
            {
                "email": "priya.nair@bits-pilani.ac.in",
                "name": "Priya Nair",
                "dob": "2003-08-22",
                "college": "BITS Pilani",
                "pan": "BCDEF2345G",
                "upi": "priya.nair@okhdfcbank",
                "acct": "918273645502",
                "ifsc": "HDFC0000240",
                "kyc_tier": "TIER_3_FULL",
                "aa_consent": True,
                "year": 4,
                "allowance": 1_000_000, # ₹10,000/mo
                "stipend": 1_500_000,   # ₹15,000/mo internship stipend
                "inflow_day": 1,
                "clean_cycles": 4,      # Repeat verified student (₹50,000 cap, Grade A)
                "acq": "CAMPUS_ORGANIC",
            },
            {
                "email": "kabir.sharma@nitk.edu.in",
                "name": "Kabir Sharma",
                "dob": "2004-01-10",
                "college": "NIT Surathkal",
                "pan": "CDEFG3456H",
                "upi": "kabir.sharma@oksbi",
                "acct": "918273645503",
                "ifsc": "ICIC0000401",
                "kyc_tier": "TIER_3_FULL",
                "aa_consent": True,
                "year": 3,
                "allowance": 700_000,
                "stipend": 800_000,
                "inflow_day": 7,
                "clean_cycles": 2,      # Unlocked ₹25,000 cap
                "acq": "PEER_REFERRAL",
            },
            {
                "email": "sneha.patel@du.ac.in",
                "name": "Sneha Patel",
                "dob": "2005-11-28",
                "college": "University of Delhi",
                "pan": "DEFGH4567J",
                "upi": "sneha.patel@okaxis",
                "acct": None,
                "ifsc": None,
                "kyc_tier": "TIER_1_LIGHT",
                "aa_consent": False,
                "year": 1,
                "allowance": 600_000,
                "stipend": 0,
                "inflow_day": 5,
                "clean_cycles": 0,      # Tier 1 Light KYC + Starter Cycle 1 (₹2,000 cap)
                "acq": "CAMPUS_ORGANIC",
            },
            {
                "email": "dev.joshi@iiith.ac.in",
                "name": "Dev Joshi",
                "dob": "2003-05-17",
                "college": "IIIT Hyderabad",
                "pan": "EFGHJ5678K",
                "upi": "dev.joshi@okicici",
                "acct": "918273645505",
                "ifsc": "KKBK0000902",
                "kyc_tier": "TIER_3_FULL",
                "aa_consent": True,
                "year": 4,
                "allowance": 900_000,
                "stipend": 1_200_000,
                "inflow_day": 3,
                "clean_cycles": 3,      # Unlocked ₹50,000 cap
                "acq": "ALUMNI_NEWSLETTER",
            },
        ]

        student_ids = []
        for s in students_spec:
            res = register_and_verify_user(
                conn,
                email=s["email"],
                role="BORROWER",
                full_name=s["name"],
                dob=s["dob"],
                college_name=s["college"],
                pan_number=s["pan"],
                upi_vpa=s["upi"],
                bank_account_number=s["acct"],
                bank_ifsc=s["ifsc"],
                kyc_tier=s["kyc_tier"],
                acquisition_source=s["acq"],
                academic_year=s["year"],
                monthly_allowance_paise=s["allowance"],
                stipend_paise=s["stipend"],
                inflow_day_of_month=s["inflow_day"],
                aa_consent=s["aa_consent"],
                skip_otp_for_seed=True,
            )
            uid = res["id"]
            if s["clean_cycles"] > 0:
                score_res = calculate_campus_trust_score(
                    academic_year=s["year"],
                    college_domain_verified=True,
                    monthly_allowance_paise=s["allowance"],
                    stipend_paise=s["stipend"],
                    aa_consent_verified=s["aa_consent"],
                    on_time_repayments_count=s["clean_cycles"],
                    late_repayments_count=0,
                )
                conn.execute(
                    """
                    UPDATE student_profiles
                    SET on_time_repayments_count = ?, campus_trust_score = ?,
                        risk_grade = ?, unlocked_limit_paise = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (
                        s["clean_cycles"],
                        score_res.score,
                        score_res.grade,
                        score_res.unlocked_limit_paise,
                        now_iso,
                        uid,
                    ),
                )
            student_ids.append(uid)

        # 3. Seed 3 Peer / Alumni Lenders
        lenders_spec = [
            {
                "email": "rohan.kulkarni@alumni.iitb.ac.in",
                "name": "Rohan Kulkarni (Alumni SRE)",
                "dob": "1997-06-15",
                "college": "IIT Bombay Alumni",
                "pan": "FGHIJ6789L",
                "acct": "817263544401",
                "ifsc": "HDFC0001020",
                "acq": "ALUMNI_NETWORK",
                "ext_exp": 0,
                "ca_nw": 0,
                "ca_exp": None,
            },
            {
                "email": "megha.singh@finpro.in",
                "name": "Megha Singh (Product Manager)",
                "dob": "1995-09-21",
                "college": "BITS Pilani Alumni",
                "pan": "GHIJK7890M",
                "acct": "817263544402",
                "ifsc": "ICIC0002010",
                "acq": "ORGANIC_WEB",
                "ext_exp": 5_000_000,   # ₹50,000 external P2P exposure
                "ca_nw": 750_000_000,   # ₹75L CA-certified net worth
                "ca_exp": (now + timedelta(days=300)).date().isoformat(),
            },
            {
                "email": "arjun.menon@senior.iiith.ac.in",
                "name": "Arjun Menon (M.Tech TA)",
                "dob": "2001-12-05",
                "college": "IIIT Hyderabad",
                "pan": "HIJKL8901N",
                "acct": "817263544403",
                "ifsc": "SBIN0004411",
                "acq": "CAMPUS_ORGANIC",
                "ext_exp": 0,
                "ca_nw": 0,
                "ca_exp": None,
            },
        ]

        lender_ids = []
        for l in lenders_spec:
            res = register_and_verify_user(
                conn,
                email=l["email"],
                role="LENDER",
                full_name=l["name"],
                dob=l["dob"],
                college_name=l["college"],
                pan_number=l["pan"],
                bank_account_number=l["acct"],
                bank_ifsc=l["ifsc"],
                kyc_tier="TIER_2_BANK",
                acquisition_source=l["acq"],
                aa_consent=False,
                skip_otp_for_seed=True,
            )
            sign_lender_risk_declaration(
                conn,
                lender_id=res["id"],
                external_p2p_exposure_paise=l["ext_exp"],
                ca_net_worth_paise=l["ca_nw"],
                ca_cert_expiry=l["ca_exp"],
            )
            lender_ids.append(res["id"])

        # 4. Seed Realistic Loan Lifecycle Examples (respecting ₹1,000 minimum loan & slice floor)
        # Loan 1: Open in Marketplace (Starter ₹2,000 by Aarav for Semester Exam Fee, 30 days)
        l1 = create_loan_request(
            conn,
            borrower_id=student_ids[0],
            purpose_category="Semester Exam Fee",
            purpose_note="Even-semester exam registration & lab manual fee before Friday deadline.",
            principal_paise=200_000,  # ₹2,000
            tenure_days=30,
            preferred_repayment_day=5,
        )
        # Partially fund ₹1,000 slice by Lender 1 so students see live slice progress
        match_loan_slice(conn, lender_id=lender_ids[0], loan_request_id=l1["id"], slice_paise=100_000)

        # Loan 2: Open in Marketplace (₹12,000 by Kabir for College Trips & Educational Tours, 60 days, 2 EMIs)
        create_loan_request(
            conn,
            borrower_id=student_ids[2],
            purpose_category="College Trips & Educational Tours",
            purpose_note="Final-year industrial field visit & Coorg college batch trip share.",
            principal_paise=1_200_000,  # ₹12,000
            tenure_days=60,
            installment_count=2,
            preferred_repayment_day=7,
        )

        # Loan 3: Open in Marketplace (₹3,000 by Dev for Friends Nightout & Campus Hangouts, 30 days)
        create_loan_request(
            conn,
            borrower_id=student_ids[4],
            purpose_category="Friends Nightout & Campus Hangouts",
            purpose_note="Batch farewell dinner & friends nightout split before stipend credit.",
            principal_paise=300_000,  # ₹3,000
            tenure_days=30,
            preferred_repayment_day=3,
        )

        # Loan 4: Open in Marketplace (₹22,000 by Priya for Laptop / Tech Upgrade, 90 days, 3 EMIs)
        create_loan_request(
            conn,
            borrower_id=student_ids[1],
            purpose_category="Laptop / Tech Upgrade",
            purpose_note="RAM/SSD upgrade & GPU cloud credits for thesis experiments.",
            principal_paise=2_200_000,  # ₹22,000
            tenure_days=90,
            installment_count=3,
            preferred_repayment_day=1,
        )

        # Loan 5: Active Disbursed Loan (₹6,000 by Priya Nair, split across 2 lenders, ready for repayment demo)
        l3 = create_loan_request(
            conn,
            borrower_id=student_ids[1],
            purpose_category="Lab Equipment & Books",
            purpose_note="Embedded systems microcontroller kit for final-year capstone project.",
            principal_paise=600_000,  # ₹6,000
            tenure_days=60,
            installment_count=2,
            preferred_repayment_day=1,
        )
        match_loan_slice(conn, lender_id=lender_ids[0], loan_request_id=l3["id"], slice_paise=400_000)
        match_loan_slice(conn, lender_id=lender_ids[1], loan_request_id=l3["id"], slice_paise=200_000)
        esign_loan(conn, loan_request_id=l3["id"], actor_id=student_ids[1], actor_role="BORROWER")
        esign_loan(conn, loan_request_id=l3["id"], actor_id=lender_ids[0], actor_role="LENDER")
        esign_loan(conn, loan_request_id=l3["id"], actor_id=lender_ids[1], actor_role="LENDER")
        fund_lenders_escrow(
            conn,
            loan_request_id=l3["id"],
            actor_id=lender_ids[0],
            actor_role="LENDER",
            idempotency_key="SEED-ESC-L3",
        )
        disburse_from_lenders_escrow(
            conn,
            loan_request_id=l3["id"],
            actor_id="USR-ADMIN-MKR",
            actor_role="ADMIN",
            idempotency_key="SEED-DISB-L3",
        )

        # Loan 6: Fully Repaid Historical Loan (₹2,000 by Dev Joshi -> shows clean double-entry repayment)
        l4 = create_loan_request(
            conn,
            borrower_id=student_ids[4],
            purpose_category="Bus Pass / Transit",
            purpose_note="Quarterly metro & campus shuttle pass.",
            principal_paise=200_000,
            tenure_days=30,
            preferred_repayment_day=3,
        )
        match_loan_slice(conn, lender_id=lender_ids[2], loan_request_id=l4["id"], slice_paise=200_000)
        esign_loan(conn, loan_request_id=l4["id"], actor_id=student_ids[4], actor_role="BORROWER")
        esign_loan(conn, loan_request_id=l4["id"], actor_id=lender_ids[2], actor_role="LENDER")
        fund_lenders_escrow(
            conn,
            loan_request_id=l4["id"],
            actor_id=lender_ids[2],
            actor_role="LENDER",
            idempotency_key="SEED-ESC-L4",
        )
        disburse_from_lenders_escrow(
            conn,
            loan_request_id=l4["id"],
            actor_id="USR-ADMIN-MKR",
            actor_role="ADMIN",
            idempotency_key="SEED-DISB-L4",
        )
        l4_inst = conn.execute(
            "SELECT total_paise FROM repayment_installments WHERE loan_request_id = ?",
            (l4["id"],),
        ).fetchone()
        process_repayment(
            conn,
            loan_request_id=l4["id"],
            actor_id=student_ids[4],
            actor_role="BORROWER",
            amount_paise=int(l4_inst["total_paise"]),
            idempotency_key="SEED-REP-L4",
        )

        # 5. Sample Grievance Tickets (1 recent + 1 aged 23 days to demonstrate 21-day auto-escalation)
        create_grievance(
            conn,
            user_id=student_ids[3],
            category="KYC_DELAY",
            subject="UPI VPA handle check took 3 minutes",
            description="Reporting minor delay during peak evening UPI switch window.",
        )
        old_date = (now - timedelta(days=23)).strftime("%Y-%m-%dT%H:%M:%SZ")
        create_grievance(
            conn,
            user_id=lender_ids[0],
            category="STATEMENT_QUERY",
            subject="Requesting TDS / interest summary PDF for FY26",
            description="Need downloadable interest certificate for alumni lending slices.",
            created_at_override=old_date,
        )
        sweep_grievance_sla(conn)

        # 6. Pending Maker-Checker Request (for Admin Checker to review)
        create_maker_request(
            conn,
            maker_id="USR-ADMIN-MKR",
            action_type="FEE_CONFIG_UPDATE",
            target_id="PLATFORM_FEE_BPS",
            payload={"fee_bps": 300},
            reason="Confirm quarterly fixed 3.00% upfront facilitation fee schedule (unlinked to repayment).",
        )

        # 7. Run initial 3-way reconciliation
        run_three_way_reconciliation(conn, actor_id="USR-ADMIN-MKR", actor_role="ADMIN")

        record_audit(
            conn,
            actor_id="SYSTEM_SEED",
            actor_role="SYSTEM",
            action="DEMO_SANDBOX_INITIALIZED",
            entity_type="PLATFORM",
            entity_id="PEERQUAD",
            metadata={"students": 5, "lenders": 3},
        )

        return {"seeded": True, "students": len(student_ids), "lenders": len(lender_ids)}