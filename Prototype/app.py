import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

from flask import Flask, jsonify, render_template, request
from pypdf import PdfReader

from engine import chain_entry, evaluate_invoice, scan_and_strip_injections, validate_graph, verify_chain

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

BASE_DIR = Path(__file__).parent
GRAPH = json.loads((BASE_DIR / "graphs" / "invoice_gate.json").read_text(encoding="utf-8"))
GRAPH_ERRORS = validate_graph(GRAPH)
if GRAPH_ERRORS:
    raise RuntimeError(f"Invalid InvoiceGate graph: {GRAPH_ERRORS}")

SAMPLES_DIR = BASE_DIR / "samples"
PURCHASE_ORDERS = json.loads((SAMPLES_DIR / "purchase_orders.json").read_text(encoding="utf-8"))
GOODS_RECEIPTS = json.loads((SAMPLES_DIR / "goods_receipts.json").read_text(encoding="utf-8"))
INVOICE_HISTORY = json.loads((SAMPLES_DIR / "invoice_history.json").read_text(encoding="utf-8"))

RUNS: Dict[str, Dict[str, Any]] = dict()
TTL_SECONDS = 3600


def purge_expired_runs() -> None:
    now = time.time()
    for rid in [k for k, v in RUNS.items() if now - v["created_at"] > TTL_SECONDS]:
        del RUNS[rid]


def read_pdf_text(file_storage) -> str:
    reader = PdfReader(file_storage)
    return "\n".join(page.extract_text() or "" for page in reader.pages)


NUM = r"(\d[\d,]*(?:\.\d+)?)"
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _num(raw: str) -> float:
    return float(raw.replace(",", ""))


def _extract_layout_a(clean_text: str) -> Dict[str, Any]:
    """Layout A: 'TAX INVOICE: ...' header lines and 'LINE-n | desc | qty | unit | total' rows."""
    extracted: Dict[str, Any] = {"lines": list()}
    patterns = {
        "invoice_number": r"TAX INVOICE:[ \t]*([A-Z0-9-]+)",
        "vendor": r"Supplier:[ \t]*(.+)",
        "po_number": r"PO Reference:[ \t]*([A-Z0-9-]+)",
        "invoice_date": r"Invoice Date:[ \t]*(\d{4}-\d{2}-\d{2})",
    }
    for key, pat in patterns.items():
        m = re.search(pat, clean_text, flags=re.IGNORECASE)
        if m:
            extracted[key] = {"value": m.group(1).strip(), "quote": m.group(0).strip()}
    m = re.search(r"Invoice Total[ \t]*\(([A-Z]{3})\):[ \t]*" + NUM, clean_text, flags=re.IGNORECASE)
    if m:
        extracted["total"] = {"value": _num(m.group(2)), "quote": m.group(0).strip()}
        extracted["currency"] = {"value": m.group(1).upper(), "quote": m.group(0).strip()}
    line_pat = re.compile(r"LINE-(\d+)\s*\|\s*([^|]+?)\s*\|\s*" + NUM + r"\s*\|\s*" + NUM + r"\s*\|\s*" + NUM, flags=re.IGNORECASE)
    for m in line_pat.finditer(clean_text):
        extracted["lines"].append({
            "line_no": int(m.group(1)), "description": m.group(2).strip(),
            "qty": _num(m.group(3)), "unit_price": _num(m.group(4)), "line_total": _num(m.group(5)),
            "quote": m.group(0).strip(),
        })
    return extracted


def _extract_layout_b(clean_text: str) -> Dict[str, Any]:
    """Layout B: 'COMMERCIAL INVOICE' with 'Invoice No', 'Vendor', 'Customer PO', 'Invoice Date: 10 Dec 2026',
    numbered item rows 'n Description qty unit amount' and 'TOTAL DUE (CUR) amount'."""
    extracted: Dict[str, Any] = {"lines": list()}
    patterns = {
        "invoice_number": r"Invoice No\.?:?[ \t]*([A-Z0-9-]+)",
        "vendor": r"Vendor:[ \t]*(.+)",
        "po_number": r"Customer PO:[ \t]*([A-Z0-9-]+)",
    }
    for key, pat in patterns.items():
        m = re.search(pat, clean_text, flags=re.IGNORECASE)
        if m:
            extracted[key] = {"value": m.group(1).strip(), "quote": m.group(0).strip()}
    m = re.search(r"Invoice Date:[ \t]*(\d{1,2})\s+([A-Za-z]{3})[A-Za-z]*\s+(\d{4})", clean_text, flags=re.IGNORECASE)
    if m:
        mon = MONTHS.get(m.group(2).lower())
        iso = f"{int(m.group(3)):04d}-{mon:02d}-{int(m.group(1)):02d}" if mon else m.group(0).strip()
        extracted["invoice_date"] = {"value": iso, "quote": m.group(0).strip()}
    m = re.search(r"TOTAL DUE[ \t]*\(?([A-Z]{3})\)?[ \t]*:?[ \t]*" + NUM, clean_text, flags=re.IGNORECASE)
    if m:
        extracted["total"] = {"value": _num(m.group(2)), "quote": m.group(0).strip()}
        extracted["currency"] = {"value": m.group(1).upper(), "quote": m.group(0).strip()}
    row_pat = re.compile(r"^[ \t]*(\d{1,3})[ \t]+(.+?)[ \t]+" + NUM + r"[ \t]+" + NUM + r"[ \t]+" + NUM + r"[ \t]*$", flags=re.MULTILINE)
    for m in row_pat.finditer(clean_text):
        extracted["lines"].append({
            "line_no": int(m.group(1)), "description": m.group(2).strip(),
            "qty": _num(m.group(3)), "unit_price": _num(m.group(4)), "line_total": _num(m.group(5)),
            "quote": m.group(0).strip(),
        })
    if not extracted["lines"]:
        # Table cells often come out one per line: item, description, qty, unit price, amount.
        rows = [r.strip() for r in clean_text.splitlines()]
        num_re = re.compile("^" + NUM + "$")
        i = 0
        while i + 4 < len(rows):
            item, desc, q, u, t = rows[i:i + 5]
            if re.fullmatch(r"\d{1,3}", item) and desc and not num_re.match(desc) and num_re.match(q) and num_re.match(u) and num_re.match(t):
                extracted["lines"].append({
                    "line_no": int(item), "description": desc,
                    "qty": _num(q), "unit_price": _num(u), "line_total": _num(t),
                    "quote": " ".join(rows[i:i + 5]),
                })
                i += 5
            else:
                i += 1
    return extracted


def deterministic_extract_invoice(clean_text: str) -> Dict[str, Any]:
    """Pick the layout by its fixed marker; an unknown layout extracts nothing and every check shows Missing."""
    if re.search(r"TAX INVOICE:", clean_text, flags=re.IGNORECASE):
        extracted, layout = _extract_layout_a(clean_text), "A"
    elif re.search(r"COMMERCIAL INVOICE", clean_text, flags=re.IGNORECASE):
        extracted, layout = _extract_layout_b(clean_text), "B"
    else:
        extracted, layout = {"lines": list()}, "unknown"
    extracted["layout"] = layout
    return extracted


@app.get("/")
def index():
    return render_template("index.html", graph=GRAPH)


@app.get("/health")
def health():
    return jsonify({"status": "ok", "service_id": GRAPH["service_id"], "rule_count": len(GRAPH["rules"])})


@app.get("/sample-invoices")
def sample_invoices():
    inv_dir = SAMPLES_DIR / "invoices"
    files = sorted([p.name for p in inv_dir.glob("*.pdf")]) if inv_dir.exists() else list()
    return jsonify({"sample_invoices": files})


@app.post("/audit")
def audit_invoice():
    purge_expired_runs()
    if request.form.get("consent") != "yes":
        return jsonify({"error": "Applicant/AP operator consent confirmation is required"}), 400

    sample_name = (request.form.get("sample_filename") or "").strip()
    uploaded = request.files.get("invoice_pdf")
    try:
        if uploaded and uploaded.filename:
            filename, raw_text = uploaded.filename, read_pdf_text(uploaded)
        elif sample_name:
            safe_path = SAMPLES_DIR / "invoices" / Path(sample_name).name
            if not safe_path.exists():
                return jsonify({"error": f"Sample invoice '{sample_name}' not found"}), 404
            filename = safe_path.name
            with safe_path.open("rb") as fh:
                raw_text = read_pdf_text(fh)
        else:
            return jsonify({"error": "Upload a PDF invoice or select one of the sample invoices"}), 400
    except Exception:
        return jsonify({"error": "Unreadable or corrupt PDF file. Please upload a valid unlocked PDF."}), 400

    run_id = uuid.uuid4().hex[:8]
    audit_chain: List[Dict[str, Any]] = list()
    chain_entry(audit_chain, "0_INTAKE", "system", f"Started audit run {run_id} for {filename}")

    safe_text, injection_hits = scan_and_strip_injections(raw_text)
    if injection_hits:
        chain_entry(audit_chain, "1_QUARANTINE", "safety_scanner", f"{filename}: flagged {len(injection_hits)} injection line(s)")
    else:
        chain_entry(audit_chain, "1_DOC_SCAN", "safety_scanner", f"{filename}: clean scan")

    extracted = deterministic_extract_invoice(safe_text)
    chain_entry(audit_chain, "2_EXTRACT", "deterministic_quote_extractor", f"Extracted {len(extracted.get('lines', list()))} line(s); layout {extracted['layout']}")

    result = evaluate_invoice(GRAPH, extracted, safe_text, PURCHASE_ORDERS, GOODS_RECEIPTS, INVOICE_HISTORY, injection_hits)
    chain_entry(audit_chain, "3_ORCHESTRATE", "rules_engine", f"Evaluated {len(GRAPH['nodes'])} nodes; status={result['gate_status']}")

    chain_ok, chain_msg = verify_chain(audit_chain)
    RUNS[run_id] = {"run_id": run_id, "filename": filename, "created_at": time.time(), "result": result, "audit": audit_chain, "approved": False, "approved_by": None}
    return jsonify({"run_id": run_id, "filename": filename, "result": result, "audit": audit_chain, "chain_valid": chain_ok, "chain_status": chain_msg})


@app.post("/approve")
def approve_invoice():
    purge_expired_runs()
    data = request.get_json(silent=True) or dict()
    run_id = (data.get("run_id") or "").strip()
    reviewer = re.sub(r"\s+", " ", (data.get("reviewer_name") or "")).strip()
    confirmed = bool(data.get("ap_review_confirmed"))
    override = bool(data.get("override_quarantine"))

    run = RUNS.get(run_id)
    if not run:
        return jsonify({"error": "Run ID not found or expired"}), 404
    if not reviewer:
        return jsonify({"error": "Named AP reviewer is required"}), 400
    if not confirmed:
        return jsonify({"error": "Explicit confirmation checkbox must be ticked"}), 400

    if run["approved"]:
        return jsonify({"error": "Run already approved; no second approval recorded."}), 409
    res = run["result"]
    if res["blocking_rules"]:
        return jsonify({"error": f"Cannot approve: blocking rules ({', '.join(res['blocking_rules'])})", "blocking_rules": res["blocking_rules"]}), 409
    if res["quarantined"] and not override:
        return jsonify({"error": "Run is quarantined due to flagged injection text. Tick quarantine override to proceed."}), 409

    run["approved"] = True
    run["approved_by"] = reviewer
    chain_entry(run["audit"], "4_HUMAN_APPROVAL", reviewer, f"Approved evidence packet (override={override}; no payment or ERP write)")
    chain_ok, chain_msg = verify_chain(run["audit"])
    return jsonify({"status": "approved_for_handoff", "run_id": run_id, "reviewer": reviewer, "audit": run["audit"], "chain_valid": chain_ok, "chain_status": chain_msg})


@app.get("/packet/<run_id>")
def download_packet(run_id: str):
    purge_expired_runs()
    run = RUNS.get(run_id)
    if not run:
        return jsonify({"error": "Run ID not found or expired"}), 404
    if not run["approved"]:
        return jsonify({"error": "Evidence packet is locked until named human AP approval is recorded"}), 403

    chain_ok, chain_msg = verify_chain(run["audit"])
    packet = {
        "packet_type": "InvoiceGate Three-Way Match Audit Evidence Packet",
        "run_id": run["run_id"],
        "source_invoice_file": run["filename"],
        "approved_by": run["approved_by"],
        "governance_notice": "Audit evidence packet only. InvoiceGate never initiates payments or writes to an ERP.",
        "invoice_header": run["result"]["invoice_header"],
        "verified_lines": run["result"]["verified_lines"],
        "checklist": run["result"]["checklist"],
        "audit_chain_status": chain_msg,
        "chain_valid": chain_ok,
        "final_audit_hash": run["audit"][-1]["hash"],
        "audit_chain": run["audit"],
    }
    resp = jsonify(packet)
    resp.headers["Content-Disposition"] = f'attachment; filename="invoicegate_packet_{run_id}.json"'
    return resp


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
