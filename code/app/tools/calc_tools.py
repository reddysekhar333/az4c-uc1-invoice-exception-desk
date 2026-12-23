"""Exact Decimal calculators for AP-POL v4.2 price, GST, and bank-change checks."""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ..config import (
    BANK_CHANGE_WINDOW_DAYS,
    GST_TOTAL_TOLERANCE,
    HIGH_VALUE_THRESHOLD,
    PRICE_TOLERANCE_PCT,
)


def _d(val: Any) -> Decimal:
    return Decimal(str(val))


def compare_price_with_tolerance(invoiced_price: float, expected_price: float) -> dict[str, Any]:
    """AP-POL §3.3: +/- 2% tolerance on unit price using exact Decimal math."""
    inv_p = _d(invoiced_price)
    exp_p = _d(expected_price)
    if exp_p <= 0:
        return {
            "within_tolerance": False,
            "invoiced_price": float(inv_p),
            "expected_price": float(exp_p),
            "variance_amount": float(inv_p - exp_p),
            "variance_pct": None,
        }
    diff = inv_p - exp_p
    ratio = abs(diff) / exp_p
    within = ratio <= PRICE_TOLERANCE_PCT
    pct = (diff / exp_p * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {
        "within_tolerance": within,
        "invoiced_price": float(inv_p),
        "expected_price": float(exp_p),
        "variance_amount": float(diff.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "variance_pct": float(pct),
        "tolerance_pct": 2.0,
    }


def verify_gst_integrity(
    lines: list[dict[str, Any]],
    item_map: dict[str, dict[str, Any]],
    header_gst_amount: float,
) -> dict[str, Any]:
    """AP-POL §3.5: line GST rate must match item master; header GST total must equal sum of lines +/- INR 1."""
    issues: list[dict[str, Any]] = []
    line_gst_sum = Decimal("0.00")

    for line in lines:
        line_id = line["line_id"]
        item_code = line["item_code"]
        inv_rate = int(line["gst_rate"])
        line_gst = _d(line["gst_amount"])
        line_amt = _d(line["line_amount"])
        line_gst_sum += line_gst

        master = item_map.get(item_code)
        if master is None:
            issues.append(
                {
                    "type": "UNKNOWN_ITEM",
                    "line_id": line_id,
                    "item_code": item_code,
                    "expected": "item_in_master",
                    "actual": None,
                    "summary": f"{line_id}: item {item_code} not found in item master.",
                }
            )
            continue

        master_rate = int(master["gst_rate"])
        if inv_rate != master_rate:
            issues.append(
                {
                    "type": "GST_RATE_MISMATCH",
                    "line_id": line_id,
                    "item_code": item_code,
                    "expected": master_rate,
                    "actual": inv_rate,
                    "summary": f"{line_id}: GST rate {inv_rate}% does not match item master rate {master_rate}% for {item_code}.",
                }
            )

        # Cross-check line GST arithmetic (tolerance INR 1 for rounding)
        expected_line_gst = (line_amt * Decimal(inv_rate) / Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if abs(line_gst - expected_line_gst) > GST_TOTAL_TOLERANCE:
            issues.append(
                {
                    "type": "LINE_GST_ARITHMETIC",
                    "line_id": line_id,
                    "item_code": item_code,
                    "expected": float(expected_line_gst),
                    "actual": float(line_gst),
                    "summary": f"{line_id}: line GST ₹{line_gst:.2f} differs from {inv_rate}% of ₹{line_amt:.2f} (₹{expected_line_gst:.2f}).",
                }
            )

    header_gst = _d(header_gst_amount)
    total_diff = header_gst - line_gst_sum
    header_ok = abs(total_diff) <= GST_TOTAL_TOLERANCE
    if not header_ok:
        issues.append(
            {
                "type": "HEADER_GST_TOTAL_MISMATCH",
                "line_id": None,
                "item_code": None,
                "expected": float(line_gst_sum.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                "actual": float(header_gst.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                "summary": f"Header GST ₹{header_gst:.2f} differs from sum of line GST ₹{line_gst_sum:.2f} by ₹{abs(total_diff):.2f} (> ₹1 tolerance).",
            }
        )

    return {
        "valid": len(issues) == 0,
        "header_gst": float(header_gst.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "sum_line_gst": float(line_gst_sum.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "difference": float(total_diff.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "issues": issues,
    }


def check_bank_change_window(
    bank_changed_on: str | None,
    invoice_date: str,
    total: float,
) -> dict[str, Any]:
    """AP-POL §5.1: bank changed within 30 days before invoice date AND total > INR 5,00,000."""
    inv_total = _d(total)
    above_threshold = inv_total > HIGH_VALUE_THRESHOLD
    if not bank_changed_on:
        return {
            "at_risk": False,
            "days_since_change": None,
            "within_30_days": False,
            "above_5l_threshold": above_threshold,
            "bank_changed_on": None,
        }
    chg_dt = date.fromisoformat(bank_changed_on)
    inv_dt = date.fromisoformat(invoice_date)
    days_since = (inv_dt - chg_dt).days
    within_30 = 0 <= days_since <= BANK_CHANGE_WINDOW_DAYS
    return {
        "at_risk": within_30 and above_threshold,
        "days_since_change": days_since,
        "within_30_days": within_30,
        "above_5l_threshold": above_threshold,
        "bank_changed_on": bank_changed_on,
        "invoice_date": invoice_date,
        "total": float(inv_total),
        "threshold": float(HIGH_VALUE_THRESHOLD),
    }
