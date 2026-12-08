"""Uploading source files to a job, recognising them, and confirming how their columns map."""
from pathlib import Path
from fastapi import Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from app.web import auth
from app.ingest import brightpay_reports, document_detection, mapping, parsers, pdf_extraction, xero_reports
from app import storage
from app.core.schemas import (
    PERIODS,
    PLATFORMS,
    REPORT_LABELS,
    REPORT_SCHEMAS,
    REPORT_TYPES,
    REQUIRED_FIELDS,
    VAT_RECON_TYPES,
)
from fastapi import APIRouter
from app.web.templating import templates

from app.web.access import authorize_job

router = APIRouter()


# section_report_type type_hints accepted on /jobs/{id}/uploads - the
# generic per-report-type sections (REPORT_TYPES) plus the VAT
# Reconciliation workspace's three dedicated upload zones. Kept as a
# separate list rather than folding VAT_RECON_TYPES into REPORT_TYPES so
# the general auto-detect classifier (document_detection.classify_report_type,
# only reached when no type_hint is given) never scores an unclassified
# bulk upload against these VAT-specific schemas.
UPLOADABLE_TYPES = REPORT_TYPES + VAT_RECON_TYPES


def _first_unconfirmed_upload(job: dict) -> str | None:
    for upload_id, upload in job["uploads"].items():
        if not upload["confirmed"] and not upload.get("parse_error"):
            return upload_id
    return None


async def _ingest_one_upload(job_id: str, job: dict, filename: str, content: bytes,
                              sheet_name: str | None = None, display_name: str | None = None,
                              type_hint: str | None = None) -> None:
    """Classifies and stores a single uploaded file (or, for a multi-sheet
    workbook, a single sheet of it - see upload_files() below, which is
    what passes sheet_name/display_name). A genuine Xero-native match (the
    file's actual layout parses cleanly, not just similar-looking column
    names) auto-confirms immediately, same as before this feature existed
    - that's a structural validation, not a guess, so it wins even over a
    type_hint (uploading into the wrong section shouldn't force a
    misdetection). Anything else (including PDFs, which flow through the
    same DataSource - see parsers.py) gets queued for a quick human confirm
    rather than trusted blind: report type comes from type_hint when the
    file was dropped into a specific document-type section (see
    job_detail.html) rather than guessed, but platform/period are always
    guessed since the section doesn't tell us those."""
    source = parsers.FileDataSource(content, filename=filename, sheet_name=sheet_name)
    display_name = display_name or filename

    xero_report_type = document_detection.try_xero_native(source)
    if xero_report_type:
        period = document_detection.guess_period(source, xero_report_type, job, xero_report_type)
        expected_end = _expected_period_end(job, period)
        period_info = xero_reports.extract_period_info(source)
        period_check = xero_reports.check_period(period_info, expected_end)
        columns = source.raw_columns()
        upload_id = storage.add_upload(job, xero_report_type, period, "xero", filename, content, columns)
        job["uploads"][upload_id]["mapping"] = {}
        job["uploads"][upload_id]["confirmed"] = True
        job["uploads"][upload_id]["xero_native"] = True
        job["uploads"][upload_id]["period_check"] = period_check
        job["uploads"][upload_id]["sheet_name"] = sheet_name
        job["uploads"][upload_id]["display_name"] = display_name
        # The VAT filing-period checklist (see vat_periods.py and the VAT
        # Return section of job_detail.html) needs each upload's own
        # detected period-end date to work out which expected quarter/
        # month it covers - stored as an ISO string since job/upload dicts
        # are serialised straight to JSONB (see storage._put_entity).
        detected_end = period_info.get("end")
        job["uploads"][upload_id]["detected_period_end"] = detected_end.isoformat() if detected_end else None
        storage.save_job(job)
        return

    try:
        xero_reports.parse_vat_box_transactions(source)
    except Exception:
        pass
    else:
        # Xero's "Transactions by VAT Box" export - the box 1/box 4
        # transaction-level detail behind the VAT Return, which is exactly
        # the vat_filed_sales/vat_filed_purchases data the VAT
        # Reconciliation workspace needs. A structural match here is as
        # certain as any other Xero-native report, so it auto-confirms the
        # same way - see xero_reports.parse_vat_box_transactions and
        # load_canonical_data's own handling of "vat_box_transactions"
        # for how one upload ends up feeding BOTH filed-sales and
        # filed-purchases pools at once.
        columns = source.raw_columns()
        upload_id = storage.add_upload(job, "vat_box_transactions", "current", "xero", filename, content, columns)
        job["uploads"][upload_id]["mapping"] = {}
        job["uploads"][upload_id]["confirmed"] = True
        job["uploads"][upload_id]["xero_native"] = True
        job["uploads"][upload_id]["sheet_name"] = sheet_name
        job["uploads"][upload_id]["display_name"] = display_name
        storage.save_job(job)
        return

    brightpay_report_type = brightpay_reports.try_brightpay_native(source)
    if brightpay_report_type:
        # Same reasoning as the Xero-native branch above: a genuine
        # structural match on BrightPay's fixed export shape is certain
        # enough to skip the confirm-mapping step entirely. BrightPay
        # reports don't have a single current/comparative period the way
        # a Xero TB does (one file spans many tax months), so "period" is
        # just a placeholder here - load_canonical_data concatenates
        # every confirmed upload of these types together regardless of it.
        columns = source.raw_columns()
        upload_id = storage.add_upload(job, brightpay_report_type, "current", "brightpay", filename, content, columns)
        job["uploads"][upload_id]["mapping"] = {}
        job["uploads"][upload_id]["confirmed"] = True
        job["uploads"][upload_id]["sheet_name"] = sheet_name
        job["uploads"][upload_id]["display_name"] = display_name
        storage.save_job(job)
        return

    try:
        columns = source.raw_columns()
    except ValueError as exc:
        # A PDF that genuinely has no extractable table (a scanned image,
        # or a layout pdf_extraction's strategies both fail on) used to
        # propagate straight out of this route as an unhandled 500,
        # killing the *entire* batch upload - including any other files
        # in the same drop that parsed just fine. Recorded as its own
        # upload instead, clearly marked as failed, so one bad file in a
        # batch doesn't take the rest down with it.
        upload_id = storage.add_upload(job, "", "current", "other", filename, content, [])
        job["uploads"][upload_id]["confirmed"] = False
        job["uploads"][upload_id]["parse_error"] = str(exc)
        job["uploads"][upload_id]["sheet_name"] = sheet_name
        job["uploads"][upload_id]["display_name"] = display_name
        storage.save_job(job)
        return

    if type_hint:
        report_type, confidence = type_hint, 1.0
    else:
        report_type, confidence = document_detection.classify_report_type(columns)
        if report_type in ("profit_and_loss", "balance_sheet"):
            profile_probe = mapping.suggest_mapping(report_type, columns)
            category_col = next((c for c, f in profile_probe.items() if f == "category"), None)
            report_type = document_detection.disambiguate_pl_vs_bs(source.raw_dataframe(), category_col)
        elif report_type in ("aged_debtors", "aged_creditors") and Path(filename).suffix.lower() == ".pdf":
            # An Aged Payables Detail export and an Aged Receivables Detail
            # export are structurally identical once table-extracted (same
            # grouped-by-contact shape, same Current/1 Month/.../Total
            # bucket columns, no "payable"/"receivable" wording anywhere in
            # the columns themselves) - classify_report_type's alias
            # scoring has nothing to prefer one over the other with and can
            # pick the wrong one. The file's own title line (dropped from
            # the extracted table as pre-header noise - see
            # pdf_extraction._pick_header_row) is the one signal that
            # actually distinguishes them, so it's sniffed independently
            # here and overrides the guess when it clearly says otherwise.
            # Same override this codebase already applies for a genuine
            # Xero-native aged report - see xero_reports.parse_aged_report -
            # just reached through the generic (non-Xero-native, e.g. PDF)
            # upload path instead, which has no title-check of its own.
            title_text = pdf_extraction.extract_leading_text(content)
            detected_party = xero_reports.classify_aged_report_party(title_text)
            if detected_party == "customer":
                report_type = "aged_debtors"
            elif detected_party == "supplier":
                report_type = "aged_creditors"
    platform = document_detection.classify_platform(columns, is_xero_native=False)
    period = document_detection.guess_period(source, report_type or "trial_balance", job, None)

    upload_id = storage.add_upload(job, report_type or "", period, platform, filename, content, columns)

    suggestion = {}
    validation_note = ""
    if report_type:
        profile = mapping.load_profile(job["client_id"], report_type, platform)
        suggestion = {col: profile.get(col) for col in columns} if profile else mapping.suggest_mapping(report_type, columns)
        required = REQUIRED_FIELDS.get(report_type, [])
        matched_required = {v for v in suggestion.values() if v} & set(required)
        if required and not matched_required:
            validation_note = (
                f"None of this file's columns look like a {REPORT_LABELS[report_type]} - "
                f"double check the report type below before mapping columns."
            )
    else:
        validation_note = (
            "Couldn't confidently guess what kind of report this is - pick the report type below, "
            "then map its columns."
        )

    job["uploads"][upload_id]["mapping"] = suggestion
    job["uploads"][upload_id]["validation_note"] = validation_note
    job["uploads"][upload_id]["detection_confidence"] = confidence
    job["uploads"][upload_id]["sheet_name"] = sheet_name
    job["uploads"][upload_id]["display_name"] = display_name
    storage.save_job(job)


@router.post("/jobs/{job_id}/uploads")
async def upload_files(job_id: str, files: list[UploadFile] = File(...),
                        section_report_type: str = Form(""),
                        user: dict = Depends(auth.current_user_dep)):
    job, _client = authorize_job(user, job_id)
    type_hint = section_report_type if section_report_type in UPLOADABLE_TYPES else None

    for file in files:
        content = await file.read()
        if not content:
            continue

        sheet_names = [None]
        if Path(file.filename).suffix.lower() in (".xlsx", ".xls"):
            try:
                found = parsers.excel_sheet_names(content)
            except Exception:
                found = []
            if len(found) > 1:
                # a workbook with several tabs (e.g. a VAT return export
                # with separate Summary and Detail sheets) would otherwise
                # be silently reduced to whichever sheet pandas reads by
                # default - every sheet becomes its own classified
                # sub-upload instead, through the exact same path as any
                # other file in this batch.
                sheet_names = found

        for sheet in sheet_names:
            job = storage.get_job(job_id)  # re-fetch: each ingest may have just saved the job
            display_name = f"{file.filename} ({sheet})" if sheet else file.filename
            await _ingest_one_upload(job_id, job, file.filename, content, sheet_name=sheet,
                                      display_name=display_name, type_hint=type_hint)

    job = storage.get_job(job_id)
    next_upload_id = _first_unconfirmed_upload(job)
    if next_upload_id:
        return RedirectResponse(f"/jobs/{job_id}/uploads/{next_upload_id}/mapping", status_code=303)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


def _expected_period_end(job: dict, period: str):
    from datetime import date
    key = "current_period_end" if period == "current" else "comparative_period_end"
    value = job.get(key)
    return date.fromisoformat(value) if value else None


@router.get("/jobs/{job_id}/uploads/{upload_id}/mapping")
def mapping_form(request: Request, job_id: str, upload_id: str, user: dict = Depends(auth.current_user_dep)):
    job, _client = authorize_job(user, job_id)
    upload = job["uploads"][upload_id]
    canonical_fields = REPORT_SCHEMAS.get(upload["report_type"], {})
    return templates.TemplateResponse("mapping.html", {
        "request": request, "current_user": user, "job": job, "upload": upload,
        "canonical_fields": canonical_fields,
        "report_label": REPORT_LABELS.get(upload["report_type"], "(report type not yet set)"),
        "report_types": REPORT_TYPES, "report_labels": REPORT_LABELS, "platforms": PLATFORMS, "periods": PERIODS,
    })


@router.post("/jobs/{job_id}/uploads/{upload_id}/mapping")
async def save_mapping(request: Request, job_id: str, upload_id: str, user: dict = Depends(auth.current_user_dep)):
    job, _client = authorize_job(user, job_id)
    form = await request.form()
    upload = job["uploads"][upload_id]

    upload["report_type"] = form.get("report_type") or upload["report_type"]
    upload["platform"] = form.get("platform") or upload["platform"]
    upload["period"] = form.get("period") or upload["period"]

    if form.get("action") == "retype":
        # the report type (or platform) changed - re-suggest the column
        # mapping against the new schema rather than confirming stale
        # selections that were guessed for a different report type.
        profile = mapping.load_profile(job["client_id"], upload["report_type"], upload["platform"])
        upload["mapping"] = (
            {col: profile.get(col) for col in upload["columns"]} if profile
            else mapping.suggest_mapping(upload["report_type"], upload["columns"])
        )
        upload["validation_note"] = ""
        storage.save_job(job)
        return RedirectResponse(f"/jobs/{job_id}/uploads/{upload_id}/mapping", status_code=303)

    if not upload["report_type"]:
        upload["validation_note"] = "Pick a report type before confirming - without one, this file's data can't be mapped to anything."
        storage.save_job(job)
        return RedirectResponse(f"/jobs/{job_id}/uploads/{upload_id}/mapping", status_code=303)

    new_mapping = {}
    for col in upload["columns"]:
        key = f"col__{col}"
        val = form.get(key)
        new_mapping[col] = val if val else None

    upload["mapping"] = new_mapping
    upload["confirmed"] = True
    storage.save_job(job)

    if form.get("save_profile"):
        mapping.save_profile(job["client_id"], upload["report_type"], upload["platform"], new_mapping)

    next_upload_id = _first_unconfirmed_upload(job)
    if next_upload_id and next_upload_id != upload_id:
        return RedirectResponse(f"/jobs/{job_id}/uploads/{next_upload_id}/mapping", status_code=303)

    return RedirectResponse(f"/jobs/{job_id}", status_code=303)
