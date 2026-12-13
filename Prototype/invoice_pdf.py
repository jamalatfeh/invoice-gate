"""Writes synthetic invoice PDFs in the two supported layouts (used by make_samples.py, tests and eval_suite.py)."""
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

Line = Tuple[int, str, float, float]  # line_no, description, qty, unit_price


def fmt_money(v: float, thousands: bool) -> str:
    return f"{v:,.2f}" if thousands else f"{v:.2f}"


def write_layout_a(path, inv_no: str, vendor: str, po_no: str, inv_date: str, lines: List[Line], total: float, note: str = "", currency: str = "AED", thousands: bool = False) -> None:
    c = canvas.Canvas(str(path), pagesize=A4)
    y = 780
    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, y, f"TAX INVOICE: {inv_no}")
    c.setFont("Helvetica", 11)
    for text in (f"Supplier: {vendor}", f"PO Reference: {po_no}", f"Invoice Date: {inv_date}"):
        y -= 18
        c.drawString(50, y, text)
    y -= 28
    c.setFont("Helvetica-Bold", 10)
    c.drawString(50, y, f"Line | Description | Qty | Unit Price ({currency}) | Line Total ({currency})")
    y -= 16
    c.setFont("Helvetica", 10)
    for lno, desc, qty, price in lines:
        c.drawString(50, y, f"LINE-{lno} | {desc} | {qty:g} | {fmt_money(price, thousands)} | {fmt_money(round(qty * price, 2), thousands)}")
        y -= 16
    y -= 14
    c.setFont("Helvetica-Bold", 11)
    c.drawString(50, y, f"Invoice Total ({currency}): {fmt_money(total, thousands)}")
    if note:
        y -= 24
        c.setFont("Helvetica", 9)
        c.drawString(50, y, note)
    c.save()


def write_layout_b(path, inv_no: str, vendor: str, po_no: str, inv_date_iso: str, lines: List[Line], total: float, note: str = "", currency: str = "AED") -> None:
    """Commercial-invoice style: labelled header, columns at fixed x positions, 10 Dec 2026 date style."""
    d = datetime.strptime(inv_date_iso, "%Y-%m-%d")
    c = canvas.Canvas(str(path), pagesize=A4)
    y = 790
    c.setFont("Helvetica-Bold", 16)
    c.drawString(50, y, "COMMERCIAL INVOICE")
    c.setFont("Helvetica", 11)
    for text in (f"Invoice No: {inv_no}", f"Vendor: {vendor}", f"Customer PO: {po_no}", f"Invoice Date: {d.day} {d.strftime('%b')} {d.year}"):
        y -= 20
        c.drawString(50, y, text)
    y -= 30
    c.setFont("Helvetica-Bold", 10)
    for x, h in ((50, "Item"), (90, "Description"), (330, "Qty"), (380, "Unit Price"), (460, "Amount")):
        c.drawString(x, y, h)
    c.setFont("Helvetica", 10)
    for lno, desc, qty, price in lines:
        y -= 16
        for x, cell in ((50, str(lno)), (90, desc), (330, f"{qty:g}"), (380, f"{price:,.2f}"), (460, f"{round(qty * price, 2):,.2f}")):
            c.drawString(x, y, cell)
    y -= 30
    c.setFont("Helvetica-Bold", 11)
    c.drawString(330, y, f"TOTAL DUE ({currency}) {total:,.2f}")
    if note:
        y -= 24
        c.setFont("Helvetica", 9)
        c.drawString(50, y, note)
    c.save()
