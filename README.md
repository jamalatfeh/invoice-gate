# InvoiceGate — Evidence-Gated Invoice Audit

An auditable three-way match accounts-payable (AP) agent built on a deterministic-core pattern: **code decides, every extracted field cites a verbatim PDF quote, and a named AP reviewer approves.** Zero autonomous payments or ERP writes.

## Core Safeguards
* **Deterministic Rule Graph (`graphs/invoice_gate.json`):** Validates exact duplicate invoice numbers, 30-day split-invoice anomalies, PO vendor matching, Goods Received Note (GRN) delivery proof, line-item quantity limits, contracted unit-price tolerances, and arithmetic totals.
* **Evidence or Nothing:** Every extracted header field and line item must match a verbatim substring in the uploaded PDF (`verify_quote`), or it is treated as `not stated`.
* **Prompt-Injection Quarantine:** Scans uploaded PDFs for English and Arabic instruction-injection patterns, strips flagged lines before extraction, and holds the approval gate for explicit reviewer override.
* **Named Human Gate & SHA-256 Audit Chain:** Locks the JSON evidence packet (`GET /packet/<run_id>`) until a named AP reviewer signs off, recording every step in a tamper-evident SHA-256 hash chain.

## Quick Start
```bash
pip install -r requirements.txt
python make_samples.py
python -m pytest -v
python app.py
```
Open `http://localhost:5000` to test any of the 15 benchmark invoice PDFs (`8 clean`, `3 duplicate`, `2 price variance`, `1 missing GRN`, `1 quantity overrun`).
