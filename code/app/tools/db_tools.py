"""Read-only SQLite tools against DATA_DIR/data/ap.sqlite."""
from __future__ import annotations

import re
import sqlite3
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..config import DUPLICATE_DATE_WINDOW_DAYS


def _connect_readonly(data_dir: Path) -> sqlite3.Connection:
    db_path = data_dir / "data" / "ap.sqlite"
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database not found at {db_path}")
    uri = f"file:{db_path.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def normalize_invoice_number(value: str | None) -> str:
    """AP-POL §4.1: ignore spaces, dashes, slashes and case."""
    return re.sub(r"[\s\-/]", "", value or "").upper()


def get_invoice_header(data_dir: Path, invoice_id: str) -> dict[str, Any]:
    with _connect_readonly(data_dir) as con:
        row = con.execute(
            "SELECT * FROM invoices WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()
    if row is None:
        return {"found": False, "invoice_id": invoice_id}
    return {"found": True, "invoice": dict(row)}


def get_invoice_lines(data_dir: Path, invoice_id: str) -> dict[str, Any]:
    with _connect_readonly(data_dir) as con:
        rows = con.execute(
            "SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY line_no ASC",
            (invoice_id,),
        ).fetchall()
    return {"found": len(rows) > 0, "lines": [dict(r) for r in rows]}


def get_vendor(data_dir: Path, vendor_id: str) -> dict[str, Any]:
    with _connect_readonly(data_dir) as con:
        row = con.execute(
            "SELECT * FROM vendors WHERE vendor_id = ?",
            (vendor_id,),
        ).fetchone()
    if row is None:
        return {"found": False, "vendor_id": vendor_id}
    return {"found": True, "vendor": dict(row)}


def get_purchase_order(data_dir: Path, po_id: str) -> dict[str, Any]:
    if not po_id:
        return {"found": False, "po_id": po_id, "po": None, "lines": []}
    with _connect_readonly(data_dir) as con:
        po_row = con.execute(
            "SELECT * FROM purchase_orders WHERE po_id = ?",
            (po_id,),
        ).fetchone()
        if po_row is None:
            return {"found": False, "po_id": po_id, "po": None, "lines": []}
        line_rows = con.execute(
            "SELECT * FROM po_lines WHERE po_id = ? ORDER BY line_no ASC",
            (po_id,),
        ).fetchall()
    return {
        "found": True,
        "po_id": po_id,
        "po": dict(po_row),
        "lines": [dict(r) for r in line_rows],
    }


def get_goods_receipts(data_dir: Path, po_id: str) -> dict[str, Any]:
    if not po_id:
        return {"found": False, "po_id": po_id, "grns": [], "lines_by_po_line": {}}
    with _connect_readonly(data_dir) as con:
        grn_rows = con.execute(
            "SELECT * FROM goods_receipts WHERE po_id = ? ORDER BY received_date ASC, grn_id ASC",
            (po_id,),
        ).fetchall()
        grns = [dict(r) for r in grn_rows]
        if not grns:
            return {"found": False, "po_id": po_id, "grns": [], "lines_by_po_line": {}}
        placeholders = ",".join("?" for _ in grns)
        grn_ids = [g["grn_id"] for g in grns]
        line_rows = con.execute(
            f"SELECT * FROM grn_lines WHERE grn_id IN ({placeholders}) ORDER BY grn_id, po_line_no",
            grn_ids,
        ).fetchall()
    # Aggregate received qty across multiple GRNs for the same PO line (defensive against partial shipments)
    agg: dict[str, dict[str, Any]] = {}
    for row in line_rows:
        r = dict(row)
        key = str(r["po_line_no"])
        if key not in agg:
            agg[key] = {
                "po_line_no": r["po_line_no"],
                "item_code": r["item_code"],
                "qty_received": int(r["qty_received"]),
                "grn_ids": [r["grn_id"]],
            }
        else:
            agg[key]["qty_received"] += int(r["qty_received"])
            if r["grn_id"] not in agg[key]["grn_ids"]:
                agg[key]["grn_ids"].append(r["grn_id"])
    return {
        "found": True,
        "po_id": po_id,
        "grns": grns,
        "lines_by_po_line": agg,
    }


def get_items(data_dir: Path, item_codes: list[str]) -> dict[str, Any]:
    codes = sorted({c for c in item_codes if c})
    if not codes:
        return {"found": False, "items": {}}
    placeholders = ",".join("?" for _ in codes)
    with _connect_readonly(data_dir) as con:
        rows = con.execute(
            f"SELECT * FROM items WHERE item_code IN ({placeholders})",
            codes,
        ).fetchall()
    items = {r["item_code"]: dict(r) for r in rows}
    return {"found": len(items) > 0, "items": items}


def find_potential_duplicates(
    data_dir: Path,
    invoice_id: str,
    vendor_id: str,
    vendor_invoice_no: str,
    invoice_date: str,
    total: float,
) -> dict[str, Any]:
    """AP-POL §4.1 duplicate check: same vendor + same total + (normalized number OR date <= 7 days)."""
    norm_no = normalize_invoice_number(vendor_invoice_no)
    target_total = Decimal(str(total))
    target_dt = date.fromisoformat(invoice_date)

    with _connect_readonly(data_dir) as con:
        candidates = con.execute(
            """
            SELECT i.*, p.payment_id, p.paid_on, p.status AS payment_status
            FROM invoices i
            LEFT JOIN payments p ON p.invoice_id = i.invoice_id
            WHERE i.vendor_id = ? AND i.invoice_id != ?
            """,
            (vendor_id, invoice_id),
        ).fetchall()

    matches: list[dict[str, Any]] = []
    for row in candidates:
        other = dict(row)
        other_total = Decimal(str(other["total"]))
        if abs(other_total - target_total) > Decimal("0.01"):
            continue
        other_norm = normalize_invoice_number(other["vendor_invoice_no"])
        other_dt = date.fromisoformat(other["invoice_date"])
        days_apart = abs((target_dt - other_dt).days)
        same_number = bool(norm_no) and other_norm == norm_no
        within_window = days_apart <= DUPLICATE_DATE_WINDOW_DAYS
        if same_number or within_window:
            match_reasons = []
            if same_number:
                match_reasons.append(f"normalized_invoice_no={norm_no}")
            if within_window:
                match_reasons.append(f"days_apart={days_apart}")
            matches.append(
                {
                    "invoice_id": other["invoice_id"],
                    "vendor_invoice_no": other["vendor_invoice_no"],
                    "invoice_date": other["invoice_date"],
                    "total": other["total"],
                    "payment_id": other["payment_id"],
                    "paid_on": other["paid_on"],
                    "payment_status": other["payment_status"],
                    "days_apart": days_apart,
                    "match_reasons": match_reasons,
                }
            )
    return {
        "found": len(matches) > 0,
        "matches": matches,
        "normalized_invoice_no": norm_no,
    }


def get_payments_for_invoice(data_dir: Path, invoice_id: str) -> dict[str, Any]:
    with _connect_readonly(data_dir) as con:
        rows = con.execute(
            "SELECT * FROM payments WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchall()
    return {"found": len(rows) > 0, "payments": [dict(r) for r in rows]}
