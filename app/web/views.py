"""View-models for the pages: what the job and client templates need beyond the raw stored records (upload checklists, Xero connection state)."""
from datetime import date

from app import storage
from app.ingest import vat_periods
from app.integrations.xero import api as xero_api


def vat_period_coverage(job: dict) -> dict | None:
    """For a job that's opted into a VAT scheme (see the vat-setup route
    below), works out which of the expected quarterly/monthly filing
    periods are covered by an already-uploaded, confirmed VAT Return and
    which are still missing - so a preparer knows exactly what to chase
    before trusting the combined annual total load_canonical_data builds
    (see DATA_KEY handling in pipeline/canonical_data.py of report_type "vat_return"). Returns
    None if the job hasn't set a VAT period type at all."""
    vat_period_type = job.get("vat_period_type")
    if not vat_period_type:
        return None

    def _detected_ends(period: str) -> list[date | None]:
        return [
            date.fromisoformat(u["detected_period_end"]) if u.get("detected_period_end") else None
            for u in job["uploads"].values()
            if u["report_type"] == "vat_return" and u["period"] == period and u["confirmed"]
        ]

    current_expected = vat_periods.expected_period_ends(
        job["current_period_start"], job["current_period_end"], vat_period_type,
    )
    result = {
        "vat_period_type": vat_period_type,
        "current": vat_periods.period_coverage(current_expected, _detected_ends("current")),
        "comparative": None,
    }
    if job.get("comparative_period_start") and job.get("comparative_period_end"):
        comparative_expected = vat_periods.expected_period_ends(
            job["comparative_period_start"], job["comparative_period_end"], vat_period_type,
        )
        result["comparative"] = vat_periods.period_coverage(comparative_expected, _detected_ends("comparative"))
    return result


# report types that give a preparer a simple current/comparative "is it
# here yet" checklist (see simple_period_coverage) - unlike VAT's
# multi-file-per-year quarterly/monthly wizard above, these are always
# exactly one file per period, so there's no scheme to choose and nothing
# to auto-generate; comparative is only ever meaningful for the ones
# DATA_KEY actually feeds a comparative-year figure from (trial_balance -
# used by the TB self-balance check and variance analysis both years;
# aged_debtors/aged_creditors have no comparative-year DATA_KEY entry at
# all, since the debtors/creditors control recon only ever needs the
# current listing against the current TB).
SIMPLE_CHECKLIST_TYPES = {
    "trial_balance": True,
    "aged_debtors": False,
    "aged_creditors": False,
}


def simple_period_coverage(job: dict, report_type: str, supports_comparative: bool) -> dict:
    def _has_confirmed(period: str) -> bool:
        return any(
            u["report_type"] == report_type and u["period"] == period and u["confirmed"]
            for u in job["uploads"].values()
        )

    has_comparative_period = bool(job.get("comparative_period_start") and job.get("comparative_period_end"))
    return {
        "current": _has_confirmed("current"),
        "comparative": _has_confirmed("comparative") if supports_comparative and has_comparative_period else None,
    }


# ---------- Xero connection + pull ----------

_XERO_MESSAGES = {
    "connected": ("ok", "Xero connected."),
    "choose": ("ok", "Xero connected - choose which organisation belongs to this client."),
    "not_configured": ("error", "Xero isn't set up on this server yet (XERO_CLIENT_ID / XERO_CLIENT_SECRET)."),
    "denied": ("error", "Xero access wasn't granted, so nothing was connected."),
    "failed": ("error", "Connecting to Xero failed - try again."),
    "disconnected": ("ok", "Xero disconnected for this client."),
    "tenant_set": ("ok", "Organisation linked."),
}


def xero_view(client_id: str, message_code: str | None) -> dict:
    conn = storage.get_xero_connection(client_id)
    level, text = _XERO_MESSAGES.get(message_code or "", (None, None))
    return {
        "configured": xero_api.configured(), "connection": conn, "message_level": level, "message": text,
        "journals_granted": bool(conn) and xero_api.JOURNALS_SCOPE in (conn.get("scopes") or "").split(),
    }


def xero_job_view(client_id: str, job: dict) -> dict:
    conn = storage.get_xero_connection(client_id)
    return {
        "configured": xero_api.configured(), "connection": conn,
        "ready": bool(conn and conn.get("tenant_id")), "pull": job.get("xero_pull"), "message": job.get("xero_message"),
    }
