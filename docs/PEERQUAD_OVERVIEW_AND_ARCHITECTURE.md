# PeerQuad — Product Guide, Security Architecture, Competitive Differentiation & Tech Stack

> **Project Location:** `peerquad/`  
> **Regulatory Baseline:** RBI NBFC-P2P Directions (2025), RBI NBFC Cybersecurity, Technology Risk, Resilience & Assurance Directions (2026), RBI Digital Lending Directions (2025), CERT-In Directions (2022), and DPDP Act (2023) & Rules (2025).

---

## 1. How PeerQuad Works (End-to-End Flow)

PeerQuad is a **campus peer-to-peer (P2P) micro-lending platform** built for verified college students who need short-duration micro-loans (`₹500–₹10,000` for `15–90 days`) for semester exam fees, hostel/mess bills, lab equipment, bus passes, or month-end living expenses—funded by peer and alumni lenders in small diversified slices (`₹500+`).

### Step 1: 18+ Campus Onboarding & KYC (`auth_service.py`)
- **Strict 18+ Age Gate:** Under Rule 10 of the DPDP Rules (2025) and the Indian Contract Act, `enforce_adult_age_gate()` checks Date of Birth during KYC and hard-blocks anyone under 18 years old (`HTTP 422 UNDERAGE_BLOCKED`).
- **College Email OTP Verification:** Borrowers verify an institutional domain email (`.edu`, `.edu.in`, `.ac.in`, `.ernet.in`, `.res.in`) via a 6-digit OTP (`request_email_otp`), rate-limited to **3 requests per 10 minutes** (`HTTP 429` on excess).
- **PAN & Penny-Drop Bank Verification:** Validates 10-character PAN format, 11-character RBI IFSC format, and bank account digits, simulating `₹1` penny-drop verification.
- **Granular DPDP Consent Ledger:** Every participant signs itemized, versioned consent notices stored in `consent_records` with `purpose_code`, `notice_version`, UTC timestamp, and salted IP hash (`hash_ip`).

### Step 2: Campus Trust Score & Progressive Credit Ladder (`trust_score_service.py`)
Instead of rejecting students with thin credit bureau files, `calculate_campus_trust_score()` computes an explainable **0–100 score** and **Risk Grade (`A`–`D`)** from three transparent pillars:
1. **Academic Standing (max 25 pts):** Verified college email domain + academic year (1st–4th/PG).
2. **Cash-Flow Stability (max 35 pts):** Verified monthly parental allowance/internship stipend + Account Aggregator consent.
3. **Platform Repayment Streak (max 40 pts):** Clean on-time repayments add points; late repayments deduct points.

**Progressive Limit Unlocking (prevents Cycle 1 over-lending):**
- **Cycle 1 Starter Tier:** Capped at **₹2,000** (`CAMPUS_STARTER_CAP_PAISE = 200_000`).
- **Tier 2 (1–2 clean repayments):** Unlocks **₹5,000** (`CAMPUS_TIER2_CAP_PAISE = 500_000`).
- **Max Campus Tier (3+ clean repayments & score ≥ 70):** Unlocks **₹10,000** (`CAMPUS_MAX_BORROWER_CAP_PAISE = 1_000_000`).
- **Risk-Based Transparent APR:** Grade A (`14.00% APR`), Grade B (`18.00% APR`), Grade C (`21.00% APR`), Grade D (`24.00% APR`).

### Step 3: Micro-Loan Request & Key Fact Statement (`loan_service.py`)
- Students choose a preset or custom ticket (`₹500–₹10,000`, `15–90 days`) and **sync their due date** to their monthly allowance or stipend inflow day.
- Before submitting, the UI displays a live **Key Fact Statement (KFS)** calculated strictly in integer paise:
  - **Sanctioned Principal** (e.g., `₹1,500`)
  - **Fixed Upfront Platform Fee (3.00%)** (e.g., `₹45` — fixed upfront, never hidden, and never conditional on repayment)
  - **Lender Interest** (e.g., `₹22.19` for 30 days at 18% APR)
  - **Total Repayment Due** (`₹1,567.19`)

### Step 4: Marketplace Matching & Asymmetric Privacy (`limits_service.py`, `loan_service.py`)
- **Mandatory Lender Risk Declaration:** Before funding any loan, lenders must sign an explicit principal-loss risk declaration and cross-platform exposure self-certification.
- **Real-Time SQL Limits Engine (`validate_match_limits`):** Inside a serializable database transaction, PeerQuad blocks any match violating:
  - `₹50,000` single lender-to-same-borrower cap (RBI hard limit)
  - `₹10,000` campus borrower cap (or lower starter tier cap)
  - `₹10,00,000` aggregate borrower cap (internal + declared external P2P exposure)
  - `₹50,00,000` aggregate lender cap (with a valid, non-expired practicing CA net-worth certificate `>= ₹50,00,000` required whenever total lending exceeds `₹10,00,000`)
  - `36 months` (`1,080 days`) RBI maximum maturity (`15–90 days` campus range)
- **Asymmetric Privacy:** Lenders see the consented borrower's name, college, purpose, Trust Grade, and repayment streak. Borrowers **never** see the lender's personal identity or contact details (rendered only as `Verified Peer Lender #1`, `#2`, etc.).

### Step 5: Digital e-Sign & Dynamic PDF Contract (`loan_service.py`, `pdf_service.py`)
- Once 100% of the principal is matched (`LENDER_APPROVED`), both the student borrower and every matched lender must e-Sign (`ESIGNED`, setting `all_parties_esigned_at`).
- Either party can download a dynamically generated **ReportLab PDF Loan Agreement & Key Fact Statement** (`/api/loans/{id}/agreement.pdf`) containing the Partner NBFC-P2P CoR, CIMS DLA ID, KFS breakdown, anonymized lender slices, escrow terms, GRO contact, and RBI caveat.

### Step 6: Dual Bank-Operated Escrow & T+1 Settlement (`escrow_service.py`, `ledger_service.py`)
- **Zero Stored-Value Wallet:** Lender cash never sits idle in an in-app wallet waiting for borrowers. Funds move **just-in-time** only after matching and all-party e-Signing (`ESIGNED`).
- **Hard Escrow Segregation (`validate_escrow_segregation`):**
  - `LENDERS_ESCROW`: Strictly handles `INBOUND_FUNDING`, `OUTBOUND_DISBURSAL`, and `T1_REFUND`.
  - `BORROWERS_ESCROW`: Strictly handles `INBOUND_REPAYMENT` and `OUTBOUND_PAYOUT`.
  - Any cross-escrow attempt raises `ESCROW_SEGREGATION_VIOLATION` (`HTTP 422`).
- **Disbursal Hard Gates (`verify_disbursal_hard_gates`):** Disbursal cannot execute unless `lender_approved_at`, `all_parties_esigned_at`, and every matched lender's `risk_declaration_signed_at` are non-null.
- **Automated T+1 Expiry Sweeper (`sweep_t1_expiries`):** Flags any unsettled escrow instruction older than 1 business day (`86,400 seconds`) as `T1_EXPIRED_FLAGGED` and triggers an automated `T1_REFUND` back to the lender's verified bank account with balanced double-entry ledger entries.

### Step 7: UPI Repayments, Reminders & Pro-Rata Payouts (`loan_service.py`)
- Upon disbursal, PeerQuad creates a repayment installment with a **UPI Intent Link (`upi://pay?...`)** pointing to the Borrowers' Escrow account.
- `evaluate_repayment_reminders()` updates automated non-coercive reminder stages (`T_MINUS_3`, `T_MINUS_1`, `DUE_TODAY`, `OVERDUE`).
- When the student repays (`process_repayment`), funds enter `BORROWERS_ESCROW`, settle the fixed fee receivable, split principal + interest **pro-rata across all participating lenders**, pay out within T+1, and update the student's `Campus Trust Score` and unlocked limit tier.

### Step 8: Continuous Governance, Reconciliation & Audit (`compliance_service.py`)
- **3-Way Reconciliation:** Compares internal `ledger_entries` escrow balances against simulated bank escrow statements and trustee payout reports (`MATCHED` vs `MISMATCH_ALERT`).
- **Public Monthly NPA & RBI Returns:** Categorizes overdue loans into `0–30`, `31–60`, `61–90`, and `90+` day buckets, tracks anti-closed-user-group `acquisition_source` diversity, and summarizes quarterly RBI return metrics.
- **Two-Person Maker-Checker:** Privileged admin actions (`KYC_OVERRIDE`, `FEE_CONFIG_UPDATE`, `GRIEVANCE_CLOSE`, `RECON_ADJUSTMENT`) require `checker_id != maker_id` (`HTTP 403` on self-approval).
- **Grievance Redressal (30-Day SLA):** Displays the named Grievance Redressal Officer (GRO) and RBI Ombudsman link (`cms.rbi.org.in`), automatically escalating tickets aged **≥ 21 days** (`ESCALATED_21D`).
- **CISA IS Audit & BCP Backup Servicer Export:** Read-only `AUDITOR` / `ADMIN` endpoint (`/api/audit/export`) packages active loans, repayment schedules, consent receipts, reconciliation runs, security incidents, and trial balance into a structured JSON bundle.

---

## 2. Key Advantages

### For College Students (Borrowers)
- **Built for Thin-File Students:** Evaluates verified college identity, academic standing, allowance/stipend inflows, and platform repayment streak instead of requiring a salary slip or CIBIL score.
- **Predictable, Honest Pricing:** Transparent Key Fact Statement upfront (`3%` fixed fee + disclosed APR), zero compounding penalty traps or surprise deductions.
- **Inflow-Synced Repayments:** Due dates align with monthly parental allowance, scholarship, or internship stipend dates.
- **Zero Invasive Permissions:** Never requests phone contacts, SMS inbox, call logs, photo gallery, or background GPS.
- **Guided Credit Growth:** Cycle 1 starts safely at `₹500–₹2,000` and rewards clean repayments by unlocking `₹5,000` and `₹10,000` limits with lower APR bands.

### For Peer & Alumni Lenders
- **Micro-Slice Diversification:** Lenders can spread capital across `₹500` slices on multiple verified students instead of risking large single tickets.
- **Clear Risk Transparency:** Every listing displays verified college status, Trust Grade (`A`–`D`), score breakdown, and clean repayment count.
- **No Idle Cash Trap:** Just-in-time matching + T+1 automated refund ensures lender money is never parked indefinitely in a wallet.
- **Automated Pro-Rata Servicing:** Repayments are automatically split and routed through `BORROWERS_ESCROW` per lender slice.

### For Platform Operators & Partner NBFC-P2P
- **Compliance-First Architecture:** Designed for **Tech Partner MVP Mode** alongside an RBI-registered NBFC-P2P (displaying Partner CoR and CIMS DLA ID on every screen) without needing `₹2 crore` NOF upfront to build and validate the software stack.
- **Audit-Ready Double-Entry Core:** Zero-sum ledger invariants and 3-way reconciliation eliminate balance drift.

---

## 3. Security, Privacy & Regulatory Controls

| Security / Compliance Domain | Concrete Implementation in PeerQuad |
| :--- | :--- |
| **Zero-Sum Double-Entry Ledger** | All money stored as integer **paise** (`INTEGER`/`BIGINT`); every movement writes balanced `DEBIT`/`CREDIT` rows in `ledger_entries` inside `BEGIN IMMEDIATE` serializable transactions (`SUM(DEBIT) == SUM(CREDIT)`). |
| **Database Immutability Triggers** | SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers (`RAISE(ABORT, ...)`) physically block tampering on `ledger_entries`, `audit_logs`, and `ict_security_logs`. |
| **Idempotency Enforcement** | Mandatory `Idempotency-Key` header on matching, escrow funding, disbursal, and repayment routes prevents duplicate ledger postings under network retries. |
| **PII Encryption & Masking** | Passwords hashed with memory-hard `scrypt`; PAN & bank account numbers envelope-encrypted (`encrypt_pii`) with HMAC-SHA256 integrity tags; API responses only expose masked strings (`XXXXXX234F`, `XXXXXXXX5501`). |
| **Structured Log Scrubbing** | `scrub_pii()` / `scrub_json()` strips raw PANs, Aadhaar numbers, OTPs, passwords, and tokens from `audit_logs` and 180-day `ict_security_logs`. |
| **Anti-BOLA & RBAC** | Every protected route enforces session role checks and server-side resource ownership checks (`HTTP 403` for cross-user loan/erasure access). |
| **Strict Schema & Rate Limits** | `validate_strict_payload()` rejects unknown JSON fields (`HTTP 400`); OTP requests capped at `3 / 10 min` (`HTTP 429`); short-lived session tokens (`<= 15 min` / `900s`) with `HttpOnly; SameSite=Strict` cookies. |
| **OWASP HTTP Security Headers** | Enforces `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Strict-Transport-Security`, `Referrer-Policy`, and `Cache-Control: no-store` on API routes. |
| **DPDP Act (2023) & Rules (2025)** | Strict `18+` gate, granular consent receipts (`consent_records`), **Right to Erasure** (`erase_user_personal_data` anonymizing user PII while archiving statutory KYC records in `archived_statutory_vault`), and **72-hour** breach deadline tracking. |
| **CERT-In (2022) & RBI 2026 Cyber** | NIC/NPL-traceable UTC timestamps (`ntp_utc_iso`), **6-hour** CERT-In incident deadline tracking (`security_incidents`), **180-day** WORM ICT log retention in `IN-MUMBAI (ap-south-1)`, and **Maker-Checker** two-person admin control. |
| **Anti-Overpromising UI Guard** | Automated test scans UI assets to confirm prohibited phrases (`"guaranteed return"`, `"fixed return"`, `"assured principal"`, `"instant withdrawal"`, `"withdraw anytime"`) never appear. |

---

## 4. How PeerQuad Differs from Competitors

| Dimension | Traditional Banks / Credit Cards | Predatory Instant-Loan Apps | Generic Retail P2P Platforms | **PeerQuad** |
| :--- | :--- | :--- | :--- | :--- |
| **Target Eligibility** | Requires CIBIL score, salary slip, or collateral; rejects most college students | Targets desperate borrowers with minimal KYC | Targets salaried adults with large tickets (`₹25k–₹5L+`) | **Built for verified college students** (`₹500–₹10,000`, `15–90 days`) using Campus Trust Score |
| **Fees & Transparency** | Complex processing fees & late penalties | Hidden upfront deductions, astronomical APRs, opaque rollover fees | Variable platform fees | **Fixed 3% upfront fee** + Key Fact Statement PDF shown before e-Sign; zero hidden charges |
| **Device Privacy (DPDP)** | Heavy paper/branch KYC | Often scrape contacts, SMS inbox, call logs, and photos for harassment | Standard mobile app permissions | **Zero invasive permissions**; strict 18+ gate, granular consent ledger & Right to Erasure |
| **Fund Flow & Wallet Rule** | Bank balance sheet | Direct NBFC/unregulated disbursement | Some legacy platforms held idle lender pools | **Just-in-time Dual Escrow (`LENDERS_ESCROW` & `BORROWERS_ESCROW`)** with **T+1 automated refund** |
| **Due Date Design** | Fixed rigid monthly billing cycle | Aggressive 7-day / 14-day traps | Fixed EMI dates | **Inflow-synced due dates** aligned with student allowance, scholarship, or stipend day |
| **Ledger & Audit Rigor** | Core banking systems | Often mutable databases with weak audit trails | Varies by vendor | **Append-only integer-paise double-entry ledger** + DB immutability triggers + 3-way reconciliation |

---

## 5. Technologies Used to Build PeerQuad

### Backend & Core Services
- **Python 3.11.4:** Core application, financial domain engines, and integer-paise arithmetic (`BIGINT` semantics, zero float math for INR).
- **Tornado (`tornado.web`, `tornado.ioloop`, `tornado.httpserver`):** Lightweight async HTTP/REST API server and static web asset host with custom security headers and cookie handling.
- **SQLite 3 (WAL Mode + Triggers + Views):** Relational database configured with `PRAGMA foreign_keys = ON`, `BEGIN IMMEDIATE` serializable write transactions, `BEFORE UPDATE`/`BEFORE DELETE` immutability triggers, and read-only compliance views (`v_public_monthly_npa`, `v_ledger_trial_balance`).
- **ReportLab (`reportlab.platypus`):** Server-side dynamic PDF generator producing downloadable Key Fact Statements and Digital Loan Agreements.
- **Python Cryptographic & Standard Libraries (`hashlib.scrypt`, `hmac`, `secrets`, `re`, `json`, `uuid`):** Memory-hard password hashing, authenticated PII envelope encryption, regex PAN/IFSC validation, PII log scrubbing, and NIC/NPL-aligned UTC timestamping.

### Frontend UI / UX
- **Semantic HTML5 & Responsive CSS3:** Clean, institutional light-mode design system with mobile-first grids, visual credit-tier progress bars, live KFS calculators, and zero third-party ad/analytics trackers.
- **Vanilla JavaScript (ES6+):** Single-page modular dashboard interacting with the REST API via `Fetch API` (`credentials: "same-origin"`, `Idempotency-Key` headers), real-time KFS preview math in integer paise, and instant persona switching for borrower, lender, admin, and auditor workflows.

### Testing & Verification
- **Pytest + Requests + Headless Chrome:** Automated verification suite in `peerquad/tests/test_rbi_compliance.py` validating 100-loan zero-sum ledger stress tests, DB trigger immutability, RBI cap rejections (`HTTP 422`), T+1 escrow timeout auto-refunds, disbursal hard gates, anti-BOLA (`HTTP 403`), idempotency, Maker-Checker enforcement, OTP rate limiting (`HTTP 429`), DPDP Right to Erasure, prohibited UI copy scans, and full HTTP E2E lifecycle flows.
