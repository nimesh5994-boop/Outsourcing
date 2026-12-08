"""A practice's working paper templates and their default configuration."""
from datetime import datetime

from app.storage.db import get_entity, list_entities, new_id, put_entity
from app.storage.files import save_file
from app.storage.practices import get_practice, save_practice

# Default customization config for a newly-uploaded template. A practice
# edits this to control which schedules get generated, where each one
# lands in the template, and the thresholds/cell conventions used - so
# adding a second (or fifth) template format later is configuration, not
# new code.
DEFAULT_TEMPLATE_CONFIG = {
    "schedules": {
        "index": {"enabled": True, "insert_after_sheet": None},  # None = ahead of the template's own sheets
        "tb_lead_schedule": {"enabled": True, "insert_after_sheet": None},
        "etb": {"enabled": True, "insert_after_sheet": None},
        "journals": {"enabled": True, "insert_after_sheet": None},
        "tb_balance_check": {"enabled": True, "insert_after_sheet": None},
        "profit_and_loss": {"enabled": True, "insert_after_sheet": None},
        "balance_sheet": {"enabled": True, "insert_after_sheet": None},
        "corporation_tax": {"enabled": True, "insert_after_sheet": None},
        "fixed_asset_category": {"enabled": True, "insert_after_sheet": None},
        "fixed_asset_register": {"enabled": True, "insert_after_sheet": None},
        "control_account_rollforward": {"enabled": True, "insert_after_sheet": None},
        "dla_activity": {"enabled": True, "insert_after_sheet": None},
        "non_current_liabilities": {"enabled": True, "insert_after_sheet": None},
        "stock": {"enabled": True, "insert_after_sheet": None},
        "interco_debtor": {"enabled": True, "insert_after_sheet": None},
        "interco_creditor": {"enabled": True, "insert_after_sheet": None},
        "nominal_matrix": {"enabled": True, "insert_after_sheet": None, "max_accounts": 6},
        "pl_variance_review": {"enabled": True, "insert_after_sheet": None},
        "debtors_recon": {"enabled": True, "insert_after_sheet": None},
        "creditors_recon": {"enabled": True, "insert_after_sheet": None},
        "bank_recon": {"enabled": True, "insert_after_sheet": None},
        "vat_recon": {"enabled": True, "insert_after_sheet": None},
        "nominal_review": {"enabled": True, "insert_after_sheet": None},
        "contact_coding_consistency": {"enabled": True, "insert_after_sheet": None},
        "duplicate_check": {"enabled": True, "insert_after_sheet": None},
        "unusual_posting_dates": {"enabled": True, "insert_after_sheet": None},
        "dla_review": {"enabled": True, "insert_after_sheet": None},
        "dividend_reserves_review": {"enabled": True, "insert_after_sheet": None},
        "petty_cash_review": {"enabled": True, "insert_after_sheet": None},
        "loan_facility_review": {"enabled": True, "insert_after_sheet": None},
        "stock_review": {"enabled": True, "insert_after_sheet": None},
        "compliance_checklist": {"enabled": True, "insert_after_sheet": None},
        "points_forward": {"enabled": True, "insert_after_sheet": None},
    },
    "header_cells": {"client_name_cell": "A1", "period_cell": "A2", "schedule_title_cell": "A3"},
    "materiality": {"default_amount": 500, "variance_pct_threshold": 0.10},
    "numbering": {"style": "sequential", "start_at": 1},
    # Off by default - a practice opts in explicitly. When on, every recon
    # check flagged for review gets a short, clearly-labelled AI-assisted
    # suggestion (via app/reconciliation_agent.py) written alongside the
    # deterministic figures on that check's sheet. Requires the
    # ANTHROPIC_API_KEY environment variable; see README.
    "ai_reconciliation_notes": {"enabled": False},
}


# ---------- templates (scoped to a practice) ----------

def _normalise_template_file(content: bytes) -> tuple[bytes, dict]:
    """One-time cleanup at upload time (not repeated per job): loading and
    re-saving through openpyxl drops calcChain/printer-settings bloat and
    shrinks the file substantially - confirmed on a real 63-sheet template,
    24MB down to 11MB with cell data, formulas, and formatting all intact.
    It also drops embedded images and dropdown data-validation lists, which
    is the deliberate trade-off: doing this once at setup keeps every later
    job generation fast, at the cost of re-adding a logo/validation lists
    once per template rather than never. Falls back to the original bytes
    untouched if the file can't be parsed."""
    import io

    import openpyxl

    original_size = len(content)
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content))
        buf = io.BytesIO()
        wb.save(buf)
        normalised_content = buf.getvalue()
        normalised = True
    except Exception:
        normalised_content = content
        normalised = False
    return normalised_content, {
        "normalised": normalised,
        "original_size_bytes": original_size,
        "stored_size_bytes": len(normalised_content),
    }


def create_template(practice_id: str, name: str, file_bytes: bytes, filename: str) -> dict:
    template_id = new_id("template")
    normalised_content, normalisation = _normalise_template_file(file_bytes)
    file_id = save_file("template", None, filename, normalised_content)

    template = {
        "id": template_id,
        "practice_id": practice_id,
        "name": name,
        "filename": filename,
        "file_id": file_id,
        "created_at": datetime.utcnow().isoformat(),
        "version": 1,
        "config": DEFAULT_TEMPLATE_CONFIG,
        "normalisation": normalisation,
    }
    put_entity("template", template_id, practice_id, template)

    practice = get_practice(practice_id)
    if practice and not practice.get("default_template_id"):
        practice["default_template_id"] = template_id
        save_practice(practice)
    return template


def get_template(practice_id: str, template_id: str) -> dict | None:
    template = get_entity("template", template_id)
    return template if template and template.get("practice_id") == practice_id else None


def save_template(template: dict) -> None:
    template["version"] = template.get("version", 1) + 1
    put_entity("template", template["id"], template["practice_id"], template)


def list_templates(practice_id: str) -> list[dict]:
    return list_entities("template", practice_id)
