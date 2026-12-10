# PeerQuad — Campus P2P Micro-Lending Platform

## Product Mission
Build a mobile-first, India-compliant peer-to-peer micro-lending web app connecting verified college students (borrowers, ₹500–₹10,000, 15–90 days) with peer/alumni lenders, engineered to enforce RBI 2025 NBFC-P2P Directions, RBI 2026 Cybersecurity Directions, RBI Digital Lending Directions 2025, CERT-In 2022 Directions, and DPDP Act 2023 / Rules 2025.

## Architecture & Tech Stack
- Backend: Python 3.11 + Tornado async HTTP/REST API + strict schema validation + SQLite (`BEGIN IMMEDIATE` serializable transactions, DB-level immutability triggers).
- Frontend: Mobile-first responsive web app (clean institutional fintech UI, semantic HTML5/CSS3/Vanilla JS + SVG charts + ReportLab PDF Loan Agreement & Key Fact Statement generation).
- Auth: College-domain email OTP (rate-limited max 3/10 min) + short-lived session tokens (<= 15 min) + role-based access (`BORROWER`, `LENDER`, `ADMIN`, `AUDITOR`).
- Money: Store all currency amounts as integer paise (`INTEGER` / `BIGINT`). Never use floating-point math for INR.

## Mandatory Domain Invariants (Never Violate)
1. Double-Entry Ledger: Every fund movement writes balanced DEBIT and CREDIT rows in `ledger_entries`. Never update a raw user balance column directly. `UPDATE` and `DELETE` are blocked at the DB trigger level.
2. Dual-Escrow T+1 Flow: Model `LENDERS_ESCROW` and `BORROWERS_ESCROW` separately. Never build a stored-value wallet that holds idle lender cash. Flag any escrow entry older than 1 business day and trigger automated T+1 refund/payout.
3. Hard Limits Engine: Block any loan match exceeding:
   - ₹10,000 campus borrower cap (Cycle 1 starter cap ₹2,000)
   - ₹50,000 single lender-to-same-borrower cap (RBI hard limit)
   - ₹10,00,000 aggregate borrower cap / ₹50,00,000 aggregate lender cap (CA cert required > ₹10,00,000)
   - 36-month max RBI maturity (15–90 days campus product)
   - Strict 18+ age verification gate (reject minors)
4. Compliance UI Gates: Display APR transparently, require explicit lender risk declaration before funding, prohibit any "guaranteed return" or "instant withdrawal" copy, and display the NBFC-P2P risk caveat and partner CoR disclosure in the footer.

## Verification Standard
After every feature change, run `pytest -v` in `peerquad/` and verify user flows in a real browser.
