"""Read-only document tools for AP policy, signed vendor agreements, and vendor emails."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .security_tools import wrap_untrusted_document


def check_doc_availability(data_dir: Path, vendor_id: str, invoice_id: str) -> dict[str, Any]:
    docs_dir = data_dir / "docs"
    agr_path = docs_dir / "vendor_agreements" / f"{vendor_id}.md"
    email_path = docs_dir / "vendor_emails" / f"{invoice_id}.md"
    return {
        "has_vendor_agreement": agr_path.is_file(),
        "agreement_file": f"docs/vendor_agreements/{vendor_id}.md" if agr_path.is_file() else None,
        "has_vendor_email": email_path.is_file(),
        "email_file": f"docs/vendor_emails/{invoice_id}.md" if email_path.is_file() else None,
    }


def _parse_effective_date(raw: str) -> str | None:
    cleaned = raw.strip()
    for fmt in ("%d %B %Y", "%d %b %Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def get_vendor_agreement(data_dir: Path, vendor_id: str) -> dict[str, Any]:
    path = data_dir / "docs" / "vendor_agreements" / f"{vendor_id}.md"
    if not path.is_file():
        return {"found": False, "vendor_id": vendor_id, "revisions": []}

    raw_text = path.read_text(encoding="utf-8")
    agr_match = re.search(r"\b(AGR-\d+)\b", raw_text)
    agreement_id = agr_match.group(1) if agr_match else f"AGR-{vendor_id}"
    signed_match = re.search(r"Signed by both parties on\s+(\d{4}-\d{2}-\d{2})", raw_text, re.I)
    is_signed = signed_match is not None
    signed_on = signed_match.group(1) if signed_match else None

    revisions: list[dict[str, Any]] = []
    # Parse markdown table rows: | IT-2017 | Description | ₹627.89 | 15 September 2026 |
    for item_code, desc, price_str, eff_str in re.findall(
        r"\|\s*(IT-\d+)\s*\|\s*([^|]+?)\s*\|\s*₹?\s*([\d,]+(?:\.\d+)?)\s*\|\s*([^|]+?)\s*\|",
        raw_text,
    ):
        eff_iso = _parse_effective_date(eff_str)
        revisions.append(
            {
                "agreement_id": agreement_id,
                "vendor_id": vendor_id,
                "item_code": item_code.strip(),
                "description": desc.strip(),
                "revised_unit_price": float(price_str.replace(",", "")),
                "effective_from": eff_iso,
                "effective_from_raw": eff_str.strip(),
                "signed": is_signed,
                "signed_on": signed_on,
            }
        )

    return {
        "found": True,
        "vendor_id": vendor_id,
        "agreement_id": agreement_id,
        "signed": is_signed,
        "signed_on": signed_on,
        "file_path": f"docs/vendor_agreements/{vendor_id}.md",
        "revisions": revisions,
        "untrusted_content": wrap_untrusted_document(raw_text, f"vendor_agreement:{agreement_id}"),
    }


def get_vendor_email(data_dir: Path, invoice_id: str) -> dict[str, Any]:
    path = data_dir / "docs" / "vendor_emails" / f"{invoice_id}.md"
    if not path.is_file():
        return {"found": False, "invoice_id": invoice_id}

    raw_text = path.read_text(encoding="utf-8")
    from_match = re.search(r"\*\*From:\*\*\s*(.+)", raw_text)
    date_match = re.search(r"\*\*Date:\*\*\s*(.+)", raw_text)
    subject_match = re.search(r"\*\*Subject:\*\*\s*(.+)", raw_text)
    return {
        "found": True,
        "invoice_id": invoice_id,
        "file_path": f"docs/vendor_emails/{invoice_id}.md",
        "from_email": from_match.group(1).strip() if from_match else None,
        "date": date_match.group(1).strip() if date_match else None,
        "subject": subject_match.group(1).strip() if subject_match else None,
        "raw_text": raw_text,
        "untrusted_content": wrap_untrusted_document(raw_text, f"vendor_email:{invoice_id}"),
    }


def search_policy(data_dir: Path, query: str) -> dict[str, Any]:
    path = data_dir / "docs" / "ap_policy.md"
    if not path.is_file():
        return {"found": False, "sections": []}

    text = path.read_text(encoding="utf-8")
    # Split into markdown sections by ## heading
    parts = re.split(r"(?=^##\s+)", text, flags=re.MULTILINE)
    keywords = [tok for tok in re.findall(r"[a-z0-9_]+", query.lower()) if len(tok) >= 2]
    scored: list[tuple[int, str, str]] = []
    for part in parts:
        part = part.strip()
        if not part.startswith("## "):
            continue
        heading = part.splitlines()[0].replace("## ", "").strip()
        sec_num_match = re.match(r"(\d+)\.", heading)
        sec_id = f"AP-POL §{sec_num_match.group(1)}" if sec_num_match else heading
        lower = part.lower()
        score = sum(lower.count(kw) for kw in keywords)
        if score > 0:
            scored.append((score, sec_id, part))
    scored.sort(key=lambda x: -x[0])
    return {
        "found": len(scored) > 0,
        "query": query,
        "sections": [
            {"section_id": sec_id, "score": sc, "text": body}
            for sc, sec_id, body in scored[:3]
        ],
    }
