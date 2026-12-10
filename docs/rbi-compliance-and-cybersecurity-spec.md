# RBI Compliance & Cybersecurity Engineering Specification (Antigravity-Ready)

**Target Application:** Campus Peer-to-Peer (P2P) Micro-Lending Platform (India)  
**Regulatory Baseline:** RBI NBFC-P2P Directions (2025), RBI NBFC Cybersecurity & Technology Risk Directions (2026), RBI Digital Lending Directions (2025), CERT-In Directions (2022), and DPDP Act (2023) & Rules (2025).  
**Intended Use:** Drop this file into your repository at `docs/rbi-compliance-and-cybersecurity-spec.md` and reference it in Google Antigravity Planning Mode via `@docs/rbi-compliance-and-cybersecurity-spec.md`.

> **Important Legal Boundary:** Software compliance does not substitute for a regulatory license. Operating an interest-bearing P2P lending platform in India requires either your own RBI Certificate of Registration (CoR) as an NBFC-P2P (minimum ₹2 crore Net Owned Fund) or a formal commercial partnership with an existing RBI-registered NBFC-P2P whose CoR name appears on every customer touchpoint ([Fintegration RBI NBFC-P2P Guide](https://www.fintegrationfs.com/post/p2p-lending-platform-development-india-nbfc-p2p)).

---

## How to Give This Document to Google Antigravity

1. Save this file to `docs/rbi-compliance-and-cybersecurity-spec.md` inside your project repository.
2. Copy the rule block from **Part 5** into `.agents/rules/rbi-security-guardrails.md` (keep it flat inside `.agents/rules/` so Antigravity discovers it automatically per [Google Antigravity Rules Docs](https://antigravity.google/docs/rules/)).
3. Open **Planning Mode** in Google Antigravity and run this prompt before building or auditing any feature:

```text
Read @AGENTS.md and @docs/rbi-compliance-and-cybersecurity-spec.md.
Audit our current architecture and produce an Implementation Plan that enforces every RBI NBFC-P2P, DPDP Act, CERT-In, and cybersecurity requirement listed in the spec.
For every compliance and security rule, write automated unit or integration tests first, implement the controls, run the full test suite, and attach proof of passing tests in the Walkthrough artifact.
```

---

## Part 1: Master Regulatory Matrix (India)

Every external regulatory mandate below maps directly to a concrete engineering requirement that Antigravity agents must implement and test.

| Regulation / Authority | Primary Mandate | Mandatory Software / Infrastructure Control |
| :--- | :--- | :--- |
| [RBI NBFC-P2P Directions, 2025](https://www.fintegrationfs.com/post/p2p-lending-platform-development-india-nbfc-p2p) & [RBI Master Direction](https://www.rbi.org.in/Scripts/BS_ViewMasDirections.aspx?id=11137) | Dual bank-operated escrow, T+1 settlement, exposure caps, no assured returns, fixed fees, India data localization | Just-in-time funding (no stored wallet), T+1 SLA alerts, real-time SQL limits engine, append-only double-entry ledger, RBI caveat UI, India-only cloud regions |
| [RBI NBFC Cybersecurity, Technology: Risk, Resilience & Assurance Directions, 2026](https://m.rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13592) (replaced [2023 IT Governance Directions](https://autoresilience.ai/compliance-hub/rbi-it-governance-master-direction-2023-india)) | Board IT governance, outsourcing audit access, cryptographic controls, change/patch controls, BCP/DR & IS audit | Maker-checker admin RBAC, immutable admin audit trails, TLS 1.3 + AES-256 encryption, automated DB backups/DR exports, RBI & partner audit-read endpoints |
| [RBI Digital Lending Directions, 2025](https://www.rbi.org.in/Scripts/BS_ViewMasDirections.aspx?id=12848) | Public Directory of Digital Lending Apps (CIMS), explicit consent, transparent disclosures, grievance redressal | Register app metadata with partner RE for CIMS publication, display Key Fact Statement / APR, zero invasive device permissions, 30-day grievance SLA tracker |
| [CERT-In Directions (April 2022)](https://vdhosts.com/in/insights/cert-in-six-hour-incident-reporting-checklist) | 6-hour cyber incident reporting, 180-day ICT logs in India, NIC/NPL NTP clock sync, designated PoC | Enforce NIC/NPL-traceable NTP sync on all servers, retain immutable security/access logs for 180+ days in India, automated security alert webhooks for 6-hour triage |
| [DPDP Act, 2023](https://consentaccess.in/compliance/dpdp-act) & [DPDP Rules, 2025](https://www.dpdpa.com/DPDP_Rules_2025_English_only.pdf) | Explicit informed consent, reasonable security safeguards, 72-hour breach reporting to Board, verifiable parental consent for under-18 | Strict 18+ age verification gate (reject minors), granular consent receipt table, PII encryption & masking, data erasure/anonymization workflow, breach notification log |

---

## Part 2: RBI NBFC-P2P Functional & Ledger Controls

Antigravity agents must enforce these business-logic invariants in the backend and database layer—never only in the frontend UI.

### 1. Dual Bank-Operated Escrow & T+1 Settlement Rule
Under the [2025 NBFC-P2P Directions](https://www.fintegrationfs.com/post/p2p-lending-platform-development-india-nbfc-p2p), funds must move strictly through two separate escrow accounts operated by a bank-promoted trustee—a **Lenders' Escrow Account** (for disbursements) and a **Borrowers' Escrow Account** (for repayments).
- **No Stored-Value Wallet:** Never create a persistent lender wallet balance that holds unallocated funds waiting for future loans. Implement **just-in-time funding**: match borrower and lender first, collect e-signed contracts, then trigger lender transfer into `LENDERS_ESCROW`.
- **Hard Segregation:** The codebase must physically prevent `LENDERS_ESCROW` from funding repayments and `BORROWERS_ESCROW` from funding disbursements.
- **T+1 Automated Timers:** Money cannot remain in either escrow account beyond **T+1 bank working day** ([Fintegration](https://www.fintegrationfs.com/post/p2p-lending-platform-development-india-nbfc-p2p)). Implement a scheduled worker that:
  1. Tracks `escrow_funded_at` on every `escrow_instructions` row.
  2. Triggers an automated disbursement instruction immediately upon full funding and e-sign completion.
  3. Automatically triggers a refund instruction to the lender's verified bank account if a loan fails to close before the T+1 cutoff.
  4. Splits incoming repayments pro-rata across lenders (principal, interest, fixed platform fee) for same-day / T+1 payout.

### 2. Real-Time Limits Engine (Hard Database Gates)
Implement a centralized `LimitsService` called inside a serializable transaction before any match is created ([RBI Master Direction](https://www.rbi.org.in/Scripts/BS_ViewMasDirections.aspx?id=11137); [Fintegration](https://www.fintegrationfs.com/post/p2p-lending-platform-development-india-nbfc-p2p)):
- **Single Lender-to-Same-Borrower Cap:** Block if total active exposure from `lender_id` to `borrower_id` exceeds **₹50,000** (and enforce your tighter campus cap, e.g., **₹10,000** for student borrowers).
- **Aggregate Borrower Cap:** Block if borrower's total active P2P loans exceed **₹10,00,000** (combining internal book + declared external P2P exposure).
- **Aggregate Lender Cap:** Block if lender's total active P2P exposure exceeds **₹50,00,000** across platforms. If a lender's declared + platform exposure exceeds **₹10,00,000**, require an uploaded, non-expired practising Chartered Accountant (CA) certificate verifying minimum net worth of **₹50,00,000**.
- **Loan Maturity Cap:** Reject any loan request with tenure exceeding **36 months** (campus product cap: 15–90 days).
- **Cross-Platform Self-Certification:** Require borrowers and lenders to digitally sign a timestamped exposure declaration confirming adherence to cross-platform RBI limits before matching.

### 3. Matching, Disclosures, Fees & Mandatory UI Gates
- **Hard Disbursal Gates:** Enforce a strict state machine (`REQUESTED -> MATCHED -> LENDER_APPROVED -> ESIGNED -> ESCROW_FUNDED -> DISBURSED -> REPAID | OVERDUE`). No disbursement instruction may fire unless `lender_approved_at` and `all_parties_esigned_at` are non-null.
- **Anti-Closed-User-Group Tracking:** Store `acquisition_source` on every user profile so matching algorithms can prove they do not restrict matches to a closed user group sourced through an affiliate ([Fintegration](https://www.fintegrationfs.com/post/p2p-lending-platform-development-india-nbfc-p2p)).
- **Asymmetric Privacy Disclosures:** Show lenders the borrower's identity (with explicit consent), requested amount, APR, Campus Trust Score/credit grade, and fee breakdown. Show borrowers the lender's amount and rate, but **never** expose the lender's personal identity or contact details.
- **Prohibited Marketing & Mandatory Caveat:** Ban UI copy promising "fixed returns," "assured principal," "credit guarantee," or "withdraw anytime." Render the prescribed RBI registration caveat on the footer, onboarding, and funding screens, and require lenders to check and sign an explicit principal-loss risk declaration before every first funding ([IndiaP2P 2026 Rules](https://www.indiap2p.com/blogs/rbi-p2p-lending-guidelines-2026)).
- **Fixed Fee Engine:** Platform facilitation fees must be a fixed INR amount or fixed percentage of principal disclosed upfront—never conditional on borrower repayment ([Fintegration](https://www.fintegrationfs.com/post/p2p-lending-platform-development-india-nbfc-p2p)).

### 4. Immutable Double-Entry Ledger, NPA & Regulatory Reporting
- **Append-Only Accounting:** Store all money in integer **paise** (`BIGINT`). Every financial event inserts paired `DEBIT` and `CREDIT` rows in `ledger_entries` that sum to zero per `transaction_id`. Database permissions for the application role must revoke `UPDATE` and `DELETE` on `ledger_entries`.
- **Daily 3-Way Reconciliation:** Build a reconciliation module comparing (1) internal `ledger_entries`, (2) escrow bank statement/API feed, and (3) trustee payout report, flagging any mismatch > ₹0.00.
- **Automated Disclosures & Returns:** Expose read-only SQL views for:
  - **Public Monthly NPA Disclosure:** Share of Non-Performing Assets split by aging bucket (`0-30`, `31-60`, `61-90`, `90+` days) and total lender losses borne.
  - **Quarterly RBI Returns:** Loans disbursed, closed, outstanding, escrow balances (split lender vs. borrower), complaint counts, and leverage ratio (due within 15 days of quarter-end).
  - **Monthly Credit Information Company (CIC) Reporting:** Export pipeline for bureau submissions with explicit participant consent.
- **Grievance Redressal Module:** Display the named Grievance Redressal Officer (GRO) and escalation path to RBI. Auto-escalate any open user complaint approaching **21 days** so resolution never breaches the **1-month** statutory ceiling.

---

## Part 3: DPDP Act (2023) & DPDP Rules (2025) Data Privacy Controls

College apps carry unique privacy risks because incoming freshmen can be under 18. Under the [DPDP Act, 2023](https://consentaccess.in/compliance/dpdp-act) and [DPDP Rules, 2025](https://www.dpdpa.com/DPDP_Rules_2025_English_only.pdf) (penalties up to ₹250 crore for major contraventions), build these privacy controls into onboarding and storage:

1. **Strict 18+ Age Gate (Avoid Minor Lending & Rule 10 Complexity):** Rule 10 of the [DPDP Rules, 2025](https://www.dpdpa.com/DPDP_Rules_2025_English_only.pdf) requires verifiable parental consent before processing personal data of any child under 18, and minors cannot enter binding loan contracts under Indian law. Verify Date of Birth during KYC (via PAN/Aadhaar/DigiLocker) and **hard-block** registration for anyone under 18 years old.
2. **Granular Consent Receipt Ledger:** Before collecting KYC, pulling credit bureau reports, or reading Account Aggregator bank statements, display an itemized, plain-language consent notice (available in English and scheduled Indian languages as needed) and log `{user_id, purpose_code, notice_version, consent_timestamp, ip_hash, withdrawn_at}` in `consent_records`.
3. **Zero Invasive Mobile Permissions:** Never request access to contacts, call logs, SMS inbox, photos/media gallery, or background GPS location. Use one-time camera/file picker strictly for KYC document upload or selfie liveness check with explicit user action.
4. **Right to Erasure vs. Statutory Retention:** Support a "Delete Account & Erase Personal Data" workflow that removes marketing/profile data upon request while retaining legally mandated KYC, loan contract, and double-entry ledger records in an archived, access-restricted vault for statutory audit periods.
5. **72-Hour Data Breach Workflow:** Implement an internal Incident Response table and notification template to alert affected Data Principals without delay and report confirmed personal data breaches to the Data Protection Board of India within **72 hours** ([DPDP Rules, 2025](https://www.dpdpa.com/DPDP_Rules_2025_English_only.pdf)).

---

## Part 4: Cybersecurity & RBI 2026 Resilience Controls

Aligned with the [RBI NBFC Cybersecurity, Technology: Risk, Resilience and Assurance Directions, 2026](https://m.rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13592) and [CERT-In 2022 Directions](https://fintechsecurity.in/cert-in-6-hour-incident-reporting-playbook/):

### 1. India Data Residency & Infrastructure Hardening
- **100% India Hosting:** Deploy all compute, PostgreSQL databases, Redis caches, object storage (KYC documents/contracts), centralized logs, backups, and analytics strictly inside Indian cloud regions (e.g., AWS `ap-south-1` Mumbai / `ap-south-2` Hyderabad, or GCP `asia-south1` Mumbai / `asia-south2` Delhi). Block cross-region replication outside India in Terraform/IaC policies.
- **Network Segmentation:** Isolate the database and ledger service inside private subnets with zero public internet ingress. Expose only the API gateway/frontend behind a Web Application Firewall (WAF) and DDoS protection.

### 2. Cryptographic & Secrets Standards
- **In Transit:** Enforce HTTPS with **TLS 1.3** (minimum TLS 1.2 with AEAD ciphers), HSTS headers, and certificate pinning for native mobile builds.
- **At Rest:** Encrypt all databases, backups, and object storage buckets with **AES-256**. Apply envelope encryption (cloud KMS) to sensitive PII columns (`pan_number`, `bank_account_number`, `aadhaar_ref_id`) and store only masked values (e.g., `XXXXXX1234`) in UI responses and application logs.
- **Password & Secret Hygiene:** Hash passwords/PINs with **Argon2id** (or bcrypt cost >= 12). Store API keys, escrow credentials, and signing keys exclusively in a managed Secrets Manager—never in `.env` committed to Git or hardcoded in source files.

### 3. Authentication, Authorization & Maker-Checker Controls
- **User Sessions:** Enforce OTP/Passkey + device binding for high-risk actions (adding bank accounts, approving matches, e-signing). Use short-lived JWT access tokens (<= 15 minutes) with HttpOnly, Secure, SameSite=Strict cookies and rotating refresh tokens.
- **Admin Maker-Checker:** Every privileged admin action (manual KYC override, fee config update, grievance closure, reconciliation adjustment) requires **MFA** plus a two-person **Maker-Checker** approval flow where `checker_id != maker_id`.
- **Object-Level Authorization (BOLA Defense):** Every API route fetching loans, KYC docs, or ledger entries must verify `resource.owner_id === session.user_id` (or explicit `ADMIN` role) on the server.

### 4. API & Application Security (OWASP ASVS / Top 10)
- **Strict Schema Validation:** Validate 100% of API request payloads with `Zod` (TypeScript) or `Pydantic` (Python) before business logic runs; reject unknown fields.
- **Idempotency & Concurrency:** Require an `Idempotency-Key` header on all money-moving, matching, and escrow endpoints to prevent double-funding or duplicate payouts under network retries.
- **Rate Limiting & Anti-Fraud:** Apply per-IP and per-user rate limits on OTP endpoints (max 3/10 min), login attempts (exponential lockout), and loan submission routes.
- **Security Headers & Dependency Hygiene:** Enforce strict `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and automated `npm audit` / SAST / secret-scanning checks in CI.

### 5. CERT-In 6-Hour Reporting, NTP Sync & 180-Day Logging
- **NTP Clock Synchronization:** Configure all servers, containers, and cloud nodes to synchronize clocks with **NIC or NPL NTP servers** (or cloud NTP sources traceable to them) so forensic timelines across microservices match ([CERT-In Checklist](https://vdhosts.com/in/insights/cert-in-six-hour-incident-reporting-checklist)).
- **180-Day Immutable ICT Logs in India:** Ship authentication events, API access logs, admin actions, database audit logs, and WAF alerts to append-only object storage in an Indian region with a **minimum 180-day retention lock** (WORM / Object Lock). Never log raw PANs, OTPs, passwords, or JWT tokens.
- **6-Hour Incident Alerting:** Configure automated SIEM/alert rules for CERT-In Annexure I triggers (brute-force spikes, unauthorized admin access, ledger mismatch, abnormal disbursement velocity, data exfiltration) that immediately page the designated CERT-In Point of Contact with a pre-filled incident ticket timer ([FintechSecurity Playbook](https://fintechsecurity.in/cert-in-6-hour-incident-reporting-playbook/)).

### 6. Auditability, Business Continuity & Outsourcing Rights
- **Biennial CISA IS Audit & RBI Access:** Provide a read-only `AUDITOR` role and exportable JSON/CSV compliance bundles (audit logs, ledger trial balance, user consents, patch history) to support mandatory biennial CISA-certified external IS audits and partner NBFC-P2P / RBI inspection rights ([RBI 2026 Directions](https://m.rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13592); [Fintegration](https://www.fintegrationfs.com/post/p2p-lending-platform-development-india-nbfc-p2p)).
- **Business Continuity Plan (BCP) Export:** Build an automated encrypted export job that packages active loan schedules, e-signed contracts, and ledger balances so a third-party backup servicer can take over existing student loans if the platform ceases operations.

---

## Part 5: Copy-Paste Antigravity Rule File

Create `.agents/rules/rbi-security-guardrails.md` in your workspace and paste the exact block below. Antigravity will automatically inject these guardrails whenever an agent edits backend, schema, auth, or payment code ([Google Antigravity Rules Docs](https://antigravity.google/docs/rules/)).

```markdown
---
trigger: model_decision
description: "Apply whenever creating, editing, or reviewing authentication, KYC, loan matching, escrow, ledger, logging, API routes, or infrastructure code."
---
# RBI Compliance & Cybersecurity Guardrails

1. **Integer Paise & Zero-Sum Ledger:** Store all currency in integer paise (`BIGINT`). Never mutate a raw balance column. Every financial event must write balanced DEBIT/CREDIT rows in `ledger_entries` inside a serializable DB transaction with an `idempotency_key`.
2. **No Wallets & Strict T+1 Escrow:** Model `LENDERS_ESCROW` and `BORROWERS_ESCROW` separately. Block cross-escrow transfers and flag any unsettled escrow instruction older than 1 business day.
3. **Hard RBI & Campus Limits:** Enforce server-side limits before matching: max ₹50,000 single lender-to-borrower (₹10,000 campus default), ₹10L total borrower cap, ₹50L total lender cap (CA certificate required > ₹10L), max 36-month tenure.
4. **Strict 18+ & DPDP Privacy:** Reject any user under 18 years old during KYC. Log explicit versioned consent before KYC/bureau/AA access. Never log raw PAN, Aadhaar, OTPs, passwords, or auth tokens.
5. **Security & Auditability:** Validate all inputs with Zod/Pydantic, enforce server-side ownership checks (anti-BOLA), require Maker-Checker for admin overrides, enforce rate limits on OTP/auth routes, and write every state change to immutable `audit_logs` with UTC NTP-synced timestamps.
6. **Mandatory UI Compliance:** Never generate copy promising guaranteed returns or instant withdrawal. Always display APR, fixed upfront fees (unlinked to repayment), lender risk declaration gate, and the RBI NBFC-P2P caveat.
```

---

## Part 6: Automated Verification Suite for Antigravity

Require Antigravity to write and pass every test below before approving any release Walkthrough:

1. **Ledger Zero-Sum Test:** Verify that across 100 simulated loans (disbursements, partial repayments, prepayments, fixed fees), `SUM(debits) - SUM(credits) === 0` and `UPDATE`/`DELETE` on `ledger_entries` fails at the DB role level.
2. **RBI Limit-Cap Rejection Tests:** Verify HTTP 400/422 rejection when (a) lender-to-borrower exposure exceeds ₹50,000 (or ₹10,000 campus cap), (b) lender exceeds ₹10,00,000 without an active CA net-worth certificate, (c) tenure > 36 months, or (d) borrower age < 18.
3. **Escrow Segregation & T+1 Timeout Tests:** Verify `LENDERS_ESCROW` cannot pay repayments, `BORROWERS_ESCROW` cannot fund disbursements, and an unfunded/unsettled escrow row older than T+1 triggers an automated refund instruction.
4. **Disbursal Hard-Gate Test:** Verify disbursement fails if `lender_approved_at` or `all_parties_esigned_at` is null, or if the lender has not signed the risk declaration.
5. **Security & Privacy Regression Tests:** Verify (a) User A cannot read User B's KYC/loan endpoints (HTTP 403), (b) duplicate `Idempotency-Key` calls do not double-post ledger rows, (c) Admin Maker cannot approve their own Checker request, (d) PII fields are masked in API responses and absent from structured logs, and (e) OTP routes enforce rate limiting (HTTP 429).

---

## Sources

1. Reserve Bank of India — [Master Direction: Non-Banking Financial Company – Peer to Peer Lending Platform (Reserve Bank) Directions](https://www.rbi.org.in/Scripts/BS_ViewMasDirections.aspx?id=11137)
2. Reserve Bank of India (Jul 31, 2026) — [RBI (Non-Banking Financial Companies – Cybersecurity, Technology: Risk, Resilience and Assurance Framework) Directions, 2026](https://m.rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13592)
3. Reserve Bank of India (May 8, 2025) — [RBI (Digital Lending) Directions, 2025](https://www.rbi.org.in/Scripts/BS_ViewMasDirections.aspx?id=12848)
4. Fintegration (Nov 2026) — [P2P Lending Platform Development: India NBFC Guide (2025 Directions & Architecture)](https://www.fintegrationfs.com/post/p2p-lending-platform-development-india-nbfc-p2p)
5. IndiaP2P (Aug 2026) — [RBI P2P Lending Guidelines 2026: NBFC-P2P Rules Explained](https://www.indiap2p.com/blogs/rbi-p2p-lending-guidelines-2026)
6. AutoResilience — [RBI IT Governance Master Direction (2023) & 2026 Replacement Overview](https://autoresilience.ai/compliance-hub/rbi-it-governance-master-direction-2023-india)
7. Ministry of Electronics and Information Technology (Nov 2025) — [Digital Personal Data Protection Rules, 2025 (Official Text)](https://www.dpdpa.com/DPDP_Rules_2025_English_only.pdf)
8. Consent Access — [DPDP Act 2023 & DPDP Rules 2025 Guide](https://consentaccess.in/compliance/dpdp-act)
9. VD Hosts (Nov 2026) — [CERT-In 6-Hour Incident Reporting Checklist for Fintechs & NBFCs](https://vdhosts.com/in/insights/cert-in-six-hour-incident-reporting-checklist)
10. FintechSecurity (Oct 2026) — [CERT-In's 6-Hour Rule: An Incident Reporting Playbook for Fintechs](https://fintechsecurity.in/cert-in-6-hour-incident-reporting-playbook/)
11. Google Antigravity Documentation — [Rules (`AGENTS.md` & `.agents/rules/*.md`)](https://antigravity.google/docs/rules/)
