"""Core configuration, regulatory constants, and India residency settings for PeerQuad."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
_DEFAULT_DB = "/tmp/peerquad.db" if os.environ.get("VERCEL") else str(DATA_DIR / "peerquad.db")
DB_PATH = Path(os.environ.get("PEERQUAD_DB_PATH", _DEFAULT_DB))

# App & Partner NBFC-P2P Disclosure (RBI 2025 NBFC-P2P Directions)
APP_NAME = "PeerQuad"
APP_TAGLINE = "Transparent Campus Peer-to-Peer Micro-Lending"
PARTNER_NBFC_NAME = "Sahyog Campus FinTech NBFC-P2P Pvt. Ltd."
PARTNER_NBFC_COR = "RBI CoR No. N-13.02419 (Tech Partner MVP Mode)"
CIMS_DLA_ID = "DLA-IN-2026-PEERQUAD-0042"

# India Data Residency & CERT-In / NIC-NPL NTP Settings
CLOUD_REGION = "IN-MUMBAI (ap-south-1)"
BACKUP_REGION = "IN-HYDERABAD (ap-south-2)"
NTP_SOURCE = "time.nplindia.org / 1.in.pool.ntp.org (NIC/NPL Traceable UTC)"
ICT_LOG_RETENTION_DAYS = 180
CERT_IN_REPORT_HOURS = 6
DPDP_BREACH_REPORT_HOURS = 72
GRIEVANCE_ESCALATION_DAYS = 21
GRIEVANCE_STATUTORY_MAX_DAYS = 30

# Grievance Redressal Officer (RBI Digital Lending Directions 2025)
GRO_NAME = "Meera Deshmukh"
GRO_EMAIL = "grievance@peerquad.in"
GRO_PHONE = "+91-22-4890-7712"
RBI_OMBUDSMAN_URL = "https://cms.rbi.org.in"

# RBI Mandatory Caveat (must appear on footer, onboarding, and funding screens)
RBI_CAVEAT_TEXT = (
    "RBI Caveat: Reserve Bank of India does not accept any responsibility for the correctness "
    "of any of the statements or representations made or opinions expressed by the NBFC-P2P "
    f"({PARTNER_NBFC_NAME}, {PARTNER_NBFC_COR}), and does not provide any assurance for the "
    "repayment of loans lent on it. Peer-to-peer lending carries principal loss risk."
)

# Prohibited Marketing Copy (automated compliance check bans these phrases in UI)
PROHIBITED_MARKETING_PHRASES = [
    "guaranteed return",
    "guaranteed returns",
    "fixed return",
    "fixed returns",
    "assured principal",
    "credit guarantee",
    "instant withdrawal",
    "withdraw anytime",
    "safe fixed returns",
]

# Monetary & Regulatory Hard Limits (ALL CURRENCY IN INTEGER PAISE: 1 INR = 100 PAISE)
PAISE_PER_INR = 100
CAMPUS_MIN_LOAN_PAISE = 100_000                # ₹1,000 floor for positive unit economics
CAMPUS_STARTER_CAP_PAISE = 200_000             # ₹2,000 (Cycle 1 starter limit)
CAMPUS_TIER2_CAP_PAISE = 1_000_000             # ₹10,000 (after 1 clean repayment)
CAMPUS_TIER3_CAP_PAISE = 2_500_000             # ₹25,000 (after 2 clean repayments)
CAMPUS_MAX_BORROWER_CAP_PAISE = 5_000_000      # ₹50,000 max campus & single-pair cap
MIN_LENDER_SLICE_PAISE = 100_000               # ₹1,000 minimum slice diversification

# Progressive KYC Tier Thresholds
KYC_TIERS = ("TIER_1_LIGHT", "TIER_2_BANK", "TIER_3_FULL")
KYC_TIER1_MAX_LOAN_PAISE = 300_000             # ₹3,000 max for Tier 1 (College Email + PAN + UPI VPA)
KYC_TIER2_MAX_LOAN_PAISE = 1_000_000           # ₹10,000 max for Tier 2 (+ ₹1 Bank Penny-Drop)
KYC_TIER3_MAX_LOAN_PAISE = 5_000_000           # ₹50,000 max for Tier 3 (+ Account Aggregator + Aadhaar e-Sign)

RBI_SINGLE_PAIR_CAP_PAISE = 5_000_000          # ₹50,000 single lender-to-borrower cap
RBI_AGGREGATE_BORROWER_CAP_PAISE = 100_000_000 # ₹10,00,000 aggregate borrower cap
RBI_AGGREGATE_LENDER_CAP_PAISE = 500_000_000   # ₹50,00,000 aggregate lender cap
RBI_CA_CERT_THRESHOLD_PAISE = 100_000_000      # ₹10,00,000 threshold requiring CA net worth cert
RBI_CA_MIN_NET_WORTH_PAISE = 500_000_000       # ₹50,00,000 minimum CA-certified net worth

CAMPUS_MIN_TENURE_DAYS = 15
CAMPUS_MAX_TENURE_DAYS = 180                   # 15-180 days (6 months) campus product range
RBI_MAX_TENURE_DAYS = 36 * 30                  # 36 months hard RBI cap (1080 days)

LOAN_PURPOSE_CATEGORIES = [
    "Semester Exam Fee",
    "Hostel & Mess Dues",
    "Lab Equipment & Books",
    "Bus Pass / Transit",
    "College Trips & Educational Tours",
    "Friends Nightout & Campus Hangouts",
    "Entertainment, Concerts & Fests",
    "Laptop / Tech Upgrade",
    "Medical / Emergency",
    "Other",
]

# Fixed Platform Facilitation Fee (unlinked to repayment outcomes)
FIXED_PLATFORM_FEE_BPS = 300                   # 3.00% upfront fixed fee on principal

# Escrow & Session Security
T_PLUS_1_SECONDS = 86_400                      # 1 business day T+1 cutoff
SESSION_TTL_SECONDS = 900                      # <= 15 minutes short-lived access token
OTP_RATE_LIMIT_MAX = 3                         # max 3 OTP requests per 10 minutes
OTP_RATE_LIMIT_WINDOW_SECONDS = 600
LOGIN_MAX_FAILURES = 5

# Valid Loan State Transitions
LOAN_STATES = [
    "REQUESTED",
    "MATCHED",
    "LENDER_APPROVED",
    "ESIGNED",
    "ESCROW_FUNDED",
    "DISBURSED",
    "REPAID",
    "OVERDUE",
    "REFUNDED",
    "CANCELLED",
]

ALLOWED_TRANSITIONS = {
    "REQUESTED": {"MATCHED", "LENDER_APPROVED", "CANCELLED"},
    "MATCHED": {"MATCHED", "LENDER_APPROVED", "REFUNDED", "CANCELLED"},
    "LENDER_APPROVED": {"ESIGNED", "REFUNDED"},
    "ESIGNED": {"ESCROW_FUNDED", "REFUNDED"},
    "ESCROW_FUNDED": {"DISBURSED", "REFUNDED"},
    "DISBURSED": {"REPAID", "OVERDUE"},
    "OVERDUE": {"REPAID"},
    "REPAID": set(),
    "REFUNDED": set(),
    "CANCELLED": set(),
}


def ntp_utc_now() -> datetime:
    """Return NIC/NPL-traceable UTC timestamp (single canonical clock for forensic audit)."""
    return datetime.now(timezone.utc)


def ntp_utc_iso() -> str:
    """Return ISO-8601 UTC string with Z suffix."""
    return ntp_utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def format_inr(paise: int) -> str:
    """Format integer paise into Indian Rupee string without float arithmetic."""
    if not isinstance(paise, int):
        raise TypeError("Currency values must be integer paise.")
    sign = "-" if paise < 0 else ""
    abs_p = abs(paise)
    rupees, rem_paise = divmod(abs_p, 100)
    s = str(rupees)
    if len(s) > 3:
        last3 = s[-3:]
        rest = s[:-3]
        groups = []
        while len(rest) > 2:
            groups.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.append(rest)
        formatted_rupees = ",".join(reversed(groups)) + "," + last3
    else:
        formatted_rupees = s
    if rem_paise == 0:
        return f"{sign}₹{formatted_rupees}"
    return f"{sign}₹{formatted_rupees}.{rem_paise:02d}"