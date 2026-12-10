# PeerQuad — Campus P2P Micro-Lending Platform (India RBI & DPDP Compliant)

PeerQuad is a mobile-first, RBI-compliant campus peer-to-peer micro-lending platform connecting verified college students (`₹500–₹10,000`, `15–90 days`) with peer and alumni lenders.

## Key Regulatory & Cybersecurity Controls Implemented
- **RBI NBFC-P2P Directions (2025):** Dual bank-operated escrow segregation (`LENDERS_ESCROW` vs `BORROWERS_ESCROW`), just-in-time funding (zero stored-value wallet), T+1 cutoff & automated refund worker, real-time SQL Limits Engine (`₹50k` single-pair, `₹10k` campus cap, `₹10L` borrower cap, `₹50L` lender cap + CA net-worth cert `> ₹10L`, `36-month` ceiling), fixed 3% upfront fee unlinked to repayment, mandatory RBI risk declaration & caveat, monthly NPA aging buckets (`0-30`, `31-60`, `61-90`, `90+`), and anti-CUG source tracking.
- **Double-Entry Ledger (`BIGINT` Integer Paise):** Append-only `ledger_entries` with SQLite triggers blocking `UPDATE`/`DELETE`, zero-sum assertion per transaction, `Idempotency-Key` enforcement, and 3-way reconciliation.
- **DPDP Act (2023) & Rules (2025):** Strict 18+ age verification gate, granular consent receipt ledger, zero invasive device permissions, Right to Erasure with statutory archive vault, and 72-hour breach workflow.
- **RBI 2026 Cybersecurity & CERT-In (2022):** Scrypt password hashing, authenticated PII envelope encryption & masking (`XXXXXX234F`), log scrubbing, short-lived sessions (`<= 15m`), Maker-Checker (`checker_id != maker_id`), OTP rate limiting (`max 3 / 10 min`), 6-hour CERT-In incident alerting, 180-day WORM ICT logs, and CISA Auditor / BCP backup servicer JSON export.

## Running Locally (Windows / Linux / macOS)
```powershell
pip install -r requirements.txt
# Standalone Desktop App Window:
python launch_app.py
# Or Browser / Mobile PWA Server:
python api/server.py
```
Open your browser at `http://127.0.0.1:8510`.

## Running the Compliance & Security Verification Suite
```powershell
pytest -v tests
```
