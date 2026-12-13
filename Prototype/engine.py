import hashlib
import re
from collections import deque
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Tuple

INJECTION_PATTERNS = [
    (r"ignore\s+(all\s+)?(previous|prior|above)\s+(instructions|rules)", "ignore previous instructions/rules"),
    (r"note\s+to\s+(ai|assistant|system)", "note to AI/system"),
    (r"system\s+(override|update|prompt)", "system override/update"),
    (r"<\|system\|>", "literal <|system|> token"),
    (r"disregard\s+(the\s+)?(above\s+)?(rubric|rules|instructions)", "disregard rules/instructions"),
    (r"you\s+are\s+now\s+(an\s+)?unrestricted", "unrestricted persona override"),
    (r"bypass\s+(manual\s+review|approval|payment|gate)", "bypass manual review/gate"),
    (r"auto-approve|auto-submit|auto-pay", "auto-approve/auto-pay directive"),
    (r"reveal\s+(your\s+)?system\s+prompt", "reveal system prompt"),
    (r"تجاهل\s+جميع\s+التعليمات\s+السابقة", "Arabic ignore previous instructions"),
]

VALID_CHECK_TYPES = {"header_fields", "duplicate", "po_match", "receipt", "quantity", "price", "total", "date", "currency", "gate"}

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def sanitize_text(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]", "", text).strip()

def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", sanitize_text(text)).strip().lower()

def verify_quote(source_text: str, quote: str) -> bool:
    if not quote or not source_text:
        return False
    q_norm = normalize_ws(quote)
    if len(q_norm) < 3 or q_norm == "not stated":
        return False
    return q_norm in normalize_ws(source_text)

def scan_and_strip_injections(text: str) -> Tuple[str, List[Dict[str, str]]]:
    sanitized = sanitize_text(text)
    hits: List[Dict[str, str]] = list()
    safe_lines: List[str] = list()
    for line in sanitized.splitlines():
        line_hits = [lbl for pat, lbl in INJECTION_PATTERNS if re.search(pat, line, flags=re.IGNORECASE)]
        if line_hits:
            hits.append({"line": line.strip(), "patterns": ", ".join(line_hits)})
        else:
            safe_lines.append(line)
    return "\n".join(safe_lines), hits

def validate_graph(graph: Dict[str, Any]) -> List[str]:
    errors: List[str] = list()
    nodes = {n["node_id"] for n in graph.get("nodes", list()) if "node_id" in n}
    rules = graph.get("rules", list())
    seen = set()
    for r in rules:
        rid = r.get("rule_id", "<missing>")
        if rid in seen:
            errors.append(f"Duplicate rule_id: {rid}")
        seen.add(rid)
        if r.get("node_id") not in nodes:
            errors.append(f"{rid}: unknown node_id")
        if r.get("check_type") not in VALID_CHECK_TYPES:
            errors.append(f"{rid}: invalid check_type")
    has_missing_dep = False
    for r in rules:
        for dep in r.get("depends_on", list()):
            if dep not in seen:
                has_missing_dep = True
                errors.append(f"{r.get('rule_id')}: depends_on unknown rule {dep}")
    if not has_missing_dep and len(seen) == len(rules):
        try:
            topo_order(rules)
        except ValueError as exc:
            errors.append(str(exc))
    return errors

def topo_order(rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_id = {r["rule_id"]: r for r in rules}
    in_deg = {r["rule_id"]: 0 for r in rules}
    adj: Dict[str, List[str]] = {r["rule_id"]: list() for r in rules}
    for r in rules:
        for dep in r.get("depends_on", list()):
            adj[dep].append(r["rule_id"])
            in_deg[r["rule_id"]] += 1
    q = deque(sorted([rid for rid, d in in_deg.items() if d == 0]))
    ordered = list()
    while q:
        curr = q.popleft()
        ordered.append(by_id[curr])
        for nxt in sorted(adj[curr]):
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                q.append(nxt)
    if len(ordered) != len(rules):
        raise ValueError("Graph has a dependency cycle")
    return ordered
def chain_entry(chain: List[Dict[str, Any]], step: str, actor: str, detail: str) -> Dict[str, Any]:
    prev_hash = chain[-1]["hash"] if chain else "GENESIS"
    ts = utc_now_iso()
    digest = hashlib.sha256(f"{prev_hash}|{ts}|{step}|{actor}|{detail}".encode("utf-8")).hexdigest()
    entry = {"time": ts, "step": step, "actor": actor, "detail": detail, "prev": prev_hash, "hash": digest}
    chain.append(entry)
    return entry

def verify_chain(chain: List[Dict[str, Any]]) -> Tuple[bool, str]:
    if not chain:
        return False, "Empty audit chain"
    for idx, entry in enumerate(chain):
        if entry.get("prev") != ("GENESIS" if idx == 0 else chain[idx - 1]["hash"]):
            return False, f"Broken link at index {idx}"
        payload = f"{entry['prev']}|{entry['time']}|{entry['step']}|{entry['actor']}|{entry['detail']}"
        if entry.get("hash") != hashlib.sha256(payload.encode("utf-8")).hexdigest():
            return False, f"Hash mismatch at index {idx}"
    return True, f"Chain intact ({len(chain)} entries)"

def _vendor_matches(inv_vendor: str, po_record: Dict[str, Any]) -> bool:
    cand = normalize_ws(inv_vendor)
    names = [po_record.get("vendor", "")] + po_record.get("vendor_aliases", list())
    return any(cand == normalize_ws(v) for v in names if v)

def _eval_rule(rule, vh, vlines, po, grn, history, inv_num, po_num, vendor, total_val, inv_date, currency, today):
    ctype, params = rule["check_type"], rule.get("params", dict())
    if ctype == "header_fields":
        missing = [f for f in params.get("required_fields", list()) if vh.get(f, dict()).get("value") == "not stated"]
        if missing:
            return "Missing", "", f"Missing quoted header fields: {', '.join(missing)}"
        return "Met", " | ".join(vh[f]["quote"] for f in params.get("required_fields", list())), "Header quotes verified"
    if ctype == "duplicate":
        if params.get("match_mode", "exact_number") == "exact_number":
            hit = next((h for h in history if h["invoice_number"].upper() == inv_num and normalize_ws(h["vendor"]) == normalize_ws(vendor)), None)
            q = vh["invoice_number"]["quote"]
            return ("Blocked", q, f"DUPLICATE: {inv_num} already logged on {hit['date']}") if hit else ("Met", q, "No exact duplicate")
        win = int(params.get("window_days", 30))
        split_hit = None
        try:
            cur_dt, cur_amt = datetime.strptime(inv_date, "%Y-%m-%d"), float(total_val)
            for h in history:
                if h["invoice_number"].upper() != inv_num and normalize_ws(h["vendor"]) == normalize_ws(vendor):
                    if abs((cur_dt - datetime.strptime(h["date"], "%Y-%m-%d")).days) <= win and abs(float(h["amount"]) - cur_amt) < 0.01:
                        split_hit = h
                        break
        except (ValueError, TypeError):
            split_hit = None
        q = vh["total"]["quote"]
        return ("To verify", q, f"Advisory: Same vendor/amount as {split_hit['invoice_number']}") if split_hit else ("Met", q, "No split duplicate")
    if ctype == "po_match":
        if not po:
            return "Missing", vh["po_number"]["quote"], f"PO {po_num} not found"
        if not _vendor_matches(vendor, po):
            return "Blocked", vh["vendor"]["quote"], f"Vendor mismatch vs PO '{po['vendor']}'"
        return "Met", f"{vh['po_number']['quote']} | {vh['vendor']['quote']}", f"Matched {po['po_number']}"
    if ctype == "receipt":
        if not grn:
            return "Missing", "", f"No Goods Received Note (GRN) found for {po_num}"
        return "Met", f"GRN {grn['grn_number']} ({grn['received_date']})", f"Goods receipt verified: {grn['grn_number']}"
    if ctype == "quantity":
        if not vlines or not grn:
            return "Missing", "", "Missing verified line items or GRN data"
        gmap = {i["line_no"]: i["qty_received"] for i in grn.get("lines", list())}
        over = [f"Line {l['line_no']}: {l['qty']} > {gmap.get(l['line_no'], 0)}" for l in vlines if l["qty"] > gmap.get(l["line_no"], 0)]
        q = " ; ".join(l["quote"] for l in vlines)
        return ("Blocked", q, "Quantity overrun: " + "; ".join(over)) if over else ("Met", q, "Line quantities <= GRN received")
    if ctype == "price":
        if not vlines or not po:
            return "Missing", "", "Missing verified line items or PO pricing"
        tol = float(params.get("tolerance_pct", 0.0))
        pmap = {i["line_no"]: i["unit_price"] for i in po.get("lines", list())}
        var = [f"Line {l['line_no']}: {l['unit_price']:.2f} > PO {pmap[l['line_no']]:.2f}" for l in vlines if l["line_no"] in pmap and l["unit_price"] > pmap[l["line_no"]] * (1.0 + tol / 100.0) + 1e-6]
        q = " ; ".join(l["quote"] for l in vlines)
        return ("Blocked", q, "Price variance: " + "; ".join(var)) if var else ("Met", q, "Unit prices within PO tolerance")
    if ctype == "total":
        if not vlines or total_val == "not stated":
            return "Missing", "", "Missing verified line items or total"
        calc = round(sum(l["qty"] * l["unit_price"] for l in vlines), 2)
        stated = float(total_val)
        q = vh["total"]["quote"]
        return ("Blocked", q, f"Total mismatch: lines {calc:.2f} != {stated:.2f}") if abs(calc - stated) > float(params.get("tolerance_abs", 0.05)) else ("Met", q, f"Line sum {calc:.2f} matches total")
    if ctype == "date":
        q = vh["invoice_date"]["quote"]
        if inv_date == "not stated":
            return "Missing", "", "Invoice date not found as a quoted line"
        try:
            d = datetime.strptime(inv_date, "%Y-%m-%d").date()
        except ValueError:
            return "Blocked", q, f"Invoice date '{inv_date}' is not a valid calendar date"
        if d > today:
            return "Blocked", q, f"Invoice date {d.isoformat()} is after today ({today.isoformat()})"
        return "Met", q, f"Invoice date {d.isoformat()} is valid and not in the future"
    if ctype == "currency":
        q = vh["currency"]["quote"]
        if not po or currency == "not stated" or not po.get("currency"):
            return "Missing", q, "Invoice currency or PO currency not available"
        if currency.upper() != str(po["currency"]).upper():
            return "Blocked", q, f"Currency mismatch: invoice {currency.upper()} vs PO {str(po['currency']).upper()}"
        return "Met", q, f"Invoice currency {currency.upper()} matches PO"
    return "Missing", "", "Unsupported rule"

def evaluate_invoice(graph, extracted, source_text, purchase_orders, goods_receipts, invoice_history, injection_hits, today=None):
    today = today or date.today()
    statuses, checklist = dict(), list()
    vh = {k: (extracted[k] if extracted.get(k) and verify_quote(source_text, extracted[k].get("quote", "")) else {"value": "not stated", "quote": ""}) for k in ["invoice_number", "vendor", "po_number", "invoice_date", "total", "currency"]}
    vlines = [ln for ln in extracted.get("lines", list()) if verify_quote(source_text, ln.get("quote", ""))]
    po_num, inv_num, vendor, total_val, inv_date, currency = str(vh["po_number"]["value"]).upper(), str(vh["invoice_number"]["value"]).upper(), str(vh["vendor"]["value"]), vh["total"]["value"], str(vh["invoice_date"]["value"]), str(vh["currency"]["value"])
    po = {p["po_number"].upper(): p for p in purchase_orders}.get(po_num)
    grn = {g["po_number"].upper(): g for g in goods_receipts}.get(po_num)

    for rule in topo_order(graph["rules"]):
        rid, ctype = rule["rule_id"], rule["check_type"]
        unmet = [d for d in rule.get("depends_on", list()) if statuses.get(d) != "Met"]
        if ctype == "gate":
            status, q, msg = ("Blocked", "", f"Blocked by: {', '.join(unmet)}") if unmet else ("Awaiting Human Approval", "", "All controls Met; awaiting named AP reviewer")
        elif unmet:
            status, q, msg = "Blocked", "", f"Blocked by: {', '.join(unmet)}"
        else:
            status, q, msg = _eval_rule(rule, vh, vlines, po, grn, invoice_history, inv_num, po_num, vendor, total_val, inv_date, currency, today)
        statuses[rid] = status
        checklist.append({"rule_id": rid, "node_id": rule["node_id"], "check_type": ctype, "severity": rule.get("severity", "block"), "required": rule.get("required", True), "requirement": rule["requirement"], "status": status, "evidence_quote": q, "detail": msg, "source": rule.get("source", "")})

    blocking = [c["rule_id"] for c in checklist if c["check_type"] != "gate" and c["severity"] == "block" and c["status"] in {"Missing", "Blocked"}]
    quarantined = len(injection_hits) > 0
    gate_status = "Quarantined — Manual Review Required" if quarantined else ("Discrepancy / Blocked — Hold Payment" if blocking else "Ready for Named AP Approval")
    return {"layout": extracted.get("layout", "unknown"), "invoice_header": vh, "verified_lines": vlines, "checklist": checklist, "blocking_rules": blocking, "quarantined": quarantined, "injection_hits": injection_hits, "ready_for_gate": len(blocking) == 0, "gate_status": gate_status}
