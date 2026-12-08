"""Uploading source files: recognition, bulk and PDF uploads, multi-sheet workbooks and confirmation."""
import io

import pytest
from openpyxl import Workbook

from tests import SAMPLE_DIR
from tests.helpers import requires_database
from tests.web.helpers import signup

pytestmark = requires_database


def _make_pdf_trial_balance() -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

    rows = [
        ["Account Code", "Account Name", "Debit", "Credit"],
        ["1000", "Bank Current Account", "12000.00", ""],
        ["4000", "Sales", "", "75000.00"],
    ]
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4)
    table = Table(rows)
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black)]))
    doc.build([table])
    return buf.getvalue()


def _make_pdf_with_no_table() -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4)
    doc.build([Paragraph("Just some text, no table here.", getSampleStyleSheet()["Normal"])])
    return buf.getvalue()


def test_unparseable_pdf_in_a_batch_does_not_take_down_the_other_files(http_client):
    # Regression: a genuinely unparseable PDF (a scanned image, or any
    # layout pdf_extraction's strategies both fail on) used to raise
    # straight out of the upload route as an unhandled 500 - killing the
    # *entire* batch, including a perfectly good file uploaded alongside
    # it in the same drop. The bad file should be recorded as its own
    # failed upload instead, and every other file in the batch should
    # still process normally.
    pytest.importorskip("reportlab", reason="reportlab is a dev-only dependency for building test PDFs")
    c = http_client
    practice_id = signup(c, admin_email="badpdf@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Bad PDF Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
        "comparative_period_start": "2024-01-01", "comparative_period_end": "2024-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    tb_path = SAMPLE_DIR / "trial_balance_current_xero.xlsx"
    files_payload = [
        ("files", (tb_path.name, tb_path.read_bytes(),
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
        ("files", ("scanned_or_unreadable.pdf", _make_pdf_with_no_table(), "application/pdf")),
    ]
    resp = c.post(f"/jobs/{job_id}/uploads", files=files_payload, follow_redirects=False)
    assert resp.status_code == 303, f"batch upload should not 500 just because one file failed to parse: {resp.status_code}"

    from app import storage
    job = storage.get_job(job_id)
    by_filename = {u["filename"]: u for u in job["uploads"].values()}
    assert by_filename[tb_path.name]["confirmed"] is True  # the good file still auto-confirmed
    bad = by_filename["scanned_or_unreadable.pdf"]
    assert bad["confirmed"] is False
    assert bad.get("parse_error"), "the failed file should carry a parse_error message"
    assert "No table could be found" in bad["parse_error"]

    # the failed upload must never be routed into the mapping-confirm chain
    from app.web.routers.uploads import _first_unconfirmed_upload
    assert _first_unconfirmed_upload(job) is None

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert "Failed to parse" in resp.text
    assert "scanned_or_unreadable.pdf" in resp.text


def _make_aged_report_pdf(kind: str) -> bytes:
    """A borderless (no drawn gridlines) PDF mimicking a real Aged Payables/
    Receivables Detail export's shape: title/client/period rows ahead of a
    real header row, with bucket columns (Current/1 Month/.../Total) that
    carry no "payable"/"receivable" wording themselves - only the title
    line does. See test_generic_pdf_aged_report_uses_title_to_tell_
    payables_from_receivables below."""
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Table

    title = "Aged Payables Detail" if kind == "supplier" else "Aged Receivables Detail"
    rows = [
        [title, "", "", "", ""],
        ["Acme Ltd", "", "", "", ""],
        ["As at 31 December 2025", "", "", "", ""],
        ["Invoice Date", "Reference", "Current", "Older", "Total"],
        ["01 Jan 2025", "INV-1", "0", "100.00", "100.00"],
        ["02 Jan 2025", "INV-2", "0", "200.00", "200.00"],
    ]
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4)
    doc.build([Table(rows)])  # no TableStyle/GRID - matches the real export's lack of gridlines
    return buf.getvalue()


def test_generic_pdf_aged_report_uses_title_to_tell_payables_from_receivables(http_client):
    # Regression: an Aged Payables Detail export and an Aged Receivables
    # Detail export are structurally identical once table-extracted (same
    # grouped shape, same Current/1 Month/.../Total bucket columns, no
    # "payable"/"receivable" wording anywhere in the columns themselves),
    # so classify_report_type's alias scoring had nothing to prefer one
    # over the other with. Found live: a real client's Aged Payables
    # Detail PDF got auto-detected as aged_debtors. The upload route now
    # sniffs the file's own title text (independent of table extraction,
    # since the title row itself gets dropped as pre-header noise) and
    # corrects the guess when it clearly says otherwise.
    pytest.importorskip("reportlab", reason="reportlab is a dev-only dependency for building test PDFs")
    c = http_client
    practice_id = signup(c, admin_email="agedpdf@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Aged PDF Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
        "comparative_period_start": "2024-01-01", "comparative_period_end": "2024-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    files_payload = [
        ("files", ("payables.pdf", _make_aged_report_pdf("supplier"), "application/pdf")),
        ("files", ("receivables.pdf", _make_aged_report_pdf("customer"), "application/pdf")),
    ]
    resp = c.post(f"/jobs/{job_id}/uploads", files=files_payload, follow_redirects=False)
    assert resp.status_code == 303

    from app import storage
    job = storage.get_job(job_id)
    by_filename = {u["filename"]: u for u in job["uploads"].values()}
    assert by_filename["payables.pdf"]["report_type"] == "aged_creditors", by_filename["payables.pdf"]
    assert by_filename["receivables.pdf"]["report_type"] == "aged_debtors", by_filename["receivables.pdf"]


def test_bulk_upload_mixed_files_auto_detect_and_confirm_chain(http_client):
    """The real workflow this feature exists for: drop in several files of
    different kinds and formats at once (a genuine Xero export, a generic
    CSV, and a PDF) with no report-type/platform/period picked up front.
    The Xero file should auto-confirm silently (real parser validation, not
    a guess); the other two should get queued for a quick confirm each,
    chained one after another; and the PDF (uploaded alongside a current-
    period TB) should be guessed as the comparative TB via the "second
    upload of this type" heuristic, since it has no period text of its own."""
    pytest.importorskip("reportlab", reason="reportlab is a dev-only dependency for building test PDFs")
    c = http_client
    practice_id = signup(c, admin_email="bulk@acme.test")

    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Bulk Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
        "comparative_period_start": "2024-01-01", "comparative_period_end": "2024-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    tb_path = SAMPLE_DIR / "trial_balance_current_xero.xlsx"
    bank_path = SAMPLE_DIR / "bank_statement_current.csv"
    files_payload = [
        ("files", (tb_path.name, tb_path.read_bytes(),
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
        ("files", (bank_path.name, bank_path.read_bytes(), "text/csv")),
        ("files", ("prior_year_tb.pdf", _make_pdf_trial_balance(), "application/pdf")),
    ]
    resp = c.post(f"/jobs/{job_id}/uploads", files=files_payload, follow_redirects=False)
    assert resp.status_code == 303

    from app import storage
    job = storage.get_job(job_id)
    by_filename = {u["filename"]: u for u in job["uploads"].values()}
    assert by_filename[tb_path.name]["confirmed"] is True  # Xero-native: no confirm step needed
    assert by_filename[tb_path.name]["report_type"] == "trial_balance"
    assert by_filename[bank_path.name]["report_type"] == "bank_statement"
    assert by_filename["prior_year_tb.pdf"]["report_type"] == "trial_balance"

    # walk the confirm chain the redirect points at, for every unconfirmed upload
    location = resp.headers["location"]
    hops = 0
    while location and "/mapping" in location and hops < 5:
        hops += 1
        assert c.get(location).status_code == 200
        resp = c.post(location, data={"action": "confirm"}, follow_redirects=False)
        assert resp.status_code == 303
        location = resp.headers["location"]
    assert hops == 2  # bank statement + PDF both needed a confirm; the Xero file didn't

    job = storage.get_job(job_id)
    assert all(u["confirmed"] for u in job["uploads"].values())
    by_filename = {u["filename"]: u for u in job["uploads"].values()}
    assert by_filename["prior_year_tb.pdf"]["period"] == "comparative"

    resp = c.post(f"/jobs/{job_id}/generate", follow_redirects=False)
    assert resp.status_code == 303
    resp = c.get(f"/jobs/{job_id}/download")
    assert resp.status_code == 200


def _xero_native_tb_bytes(as_at_text: str, receivable_balance: float) -> bytes:
    """A genuinely Xero-native-shaped TB export (title rows + 'As at ...' +
    the real header Xero uses), not a generic-mapped one - real Xero TB
    exports embed the comparative year as their own extra column, so this
    intentionally doesn't set one: the point of the test using this helper
    is two SEPARATE Xero-native TB uploads for the same job (this year's
    export, and last year's kept as its own file), not one file's own
    embedded comparative."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Trial Balance"
    ws.append(("Trial Balance",))
    ws.append(("Regression Test Client",))
    ws.append((as_at_text,))
    ws.append(("Account Code", "Account", "Account Type", "Debit - Year to date", "Credit - Year to date"))
    ws.append(("610A", "ACCOUNTS RECEIVABLE", "Current Asset", receivable_balance, None))
    ws.append(("3000", "RETAINED EARNINGS", "Equity", None, receivable_balance))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.mark.parametrize("upload_order", ["current_first", "comparative_first"])
def test_two_separate_xero_native_tb_uploads_keep_current_and_comparative_straight(http_client, upload_order):
    # Regression: a Xero TB export already embeds both years in one file,
    # but a job can also get TWO separate Xero-native TB uploads - this
    # year's export, plus last year's kept as its own file rather than
    # relying on this year's embedded comparative column. _load_canonical_
    # data used to overwrite data["tb_current"] on every confirmed trial_
    # balance upload regardless of that upload's own period tag, so
    # whichever of the two got processed LAST silently became "current" -
    # found live against a real client whose two years came as genuinely
    # separate exports: the whole workbook computed against last year's
    # figures. Parametrized over both upload orders since the bug was
    # order-dependent (whichever upload landed last in the job's uploads
    # dict won).
    c = http_client
    practice_id = signup(c, admin_email=f"twotb-{upload_order}@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Two TB Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
        "comparative_period_start": "2024-01-01", "comparative_period_end": "2024-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    current_bytes = _xero_native_tb_bytes("As at 31 December 2025", 473823.25)
    comparative_bytes = _xero_native_tb_bytes("As at 31 December 2024", 231721.61)
    xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    if upload_order == "current_first":
        first, second = ("tb_2025.xlsx", current_bytes), ("tb_2024.xlsx", comparative_bytes)
    else:
        first, second = ("tb_2024.xlsx", comparative_bytes), ("tb_2025.xlsx", current_bytes)

    resp = c.post(f"/jobs/{job_id}/uploads", files=[("files", (first[0], first[1], xlsx_type))], follow_redirects=False)
    assert resp.status_code == 303
    resp = c.post(f"/jobs/{job_id}/uploads", files=[("files", (second[0], second[1], xlsx_type))], follow_redirects=False)
    assert resp.status_code == 303

    from app import storage
    job = storage.get_job(job_id)
    by_filename = {u["filename"]: u for u in job["uploads"].values()}
    assert by_filename["tb_2025.xlsx"]["confirmed"] is True
    assert by_filename["tb_2024.xlsx"]["confirmed"] is True
    assert by_filename["tb_2025.xlsx"]["period"] == "current"
    assert by_filename["tb_2024.xlsx"]["period"] == "comparative"

    from app.pipeline.canonical_data import load_canonical_data
    data = load_canonical_data(job)
    tb_current_receivable = data["tb_current"].set_index("account_code").loc["610A", "debit"]
    tb_comparative_receivable = data["tb_comparative"].set_index("account_code").loc["610A", "debit"]
    assert tb_current_receivable == pytest.approx(473823.25), (
        f"tb_current should hold the 2025 (job-current) figure regardless of upload order ({upload_order}), "
        f"got {tb_current_receivable}"
    )
    assert tb_comparative_receivable == pytest.approx(231721.61), (
        f"tb_comparative should hold the 2024 (job-comparative) figure regardless of upload order ({upload_order}), "
        f"got {tb_comparative_receivable}"
    )


def _multi_sheet_vat_return_workbook(box_summary_first: bool) -> bytes:
    """A real client's Xero VAT Return export came as a 3-sheet workbook -
    the genuine box summary plus two structurally unrelated detail sheets
    (an EC adjustments sheet, a transactions-by-tax-rate breakdown). Every
    sheet gets the same report_type forced on it (the upload was dropped
    into the VAT Return section), but only the box summary sheet is a
    genuine Xero-native match - see test below for why sheet order used
    to matter."""
    wb = Workbook()
    box_summary = wb.active
    box_summary.title = "VAT Return"
    box_summary.append(("Regression Test Client",))
    box_summary.append(("For the period 01 Jan 2025 - 31 Mar 2025",))
    box_summary.append(("VAT Calculations",))
    box_summary.append(("VAT due in the period on sales and other outputs", "1", 492.36))
    box_summary.append(("Total VAT due (the sum of boxes 1 and 2)", "3", 492.36))
    box_summary.append(("VAT reclaimed in the period on purchases", "4", 0))
    box_summary.append(("VAT to pay HMRC", "5", 492.36))

    unrelated = wb.create_sheet("Transactions by Tax Rate")
    unrelated.append(("Tax Rate", "Net", "VAT"))
    unrelated.append(("20% (VAT on Income)", "1000.00", "200.00"))

    if not box_summary_first:
        wb.move_sheet("VAT Return", offset=1)  # unrelated sheet now comes first

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.mark.parametrize("box_summary_first", [True, False])
def test_generic_sibling_sheet_does_not_overwrite_the_native_vat_return_match(http_client, box_summary_first):
    # Regression: a real client's VAT Return upload came through as a
    # multi-sheet workbook where a type_hint (the VAT Return upload
    # section) forces every sheet to share report_type="vat_return", but
    # only one sheet is a genuine box-summary match - the other has no
    # box-number column at all and gets an empty/garbage generic mapping.
    # load_canonical_data used to write data["vat_return"] for EVERY
    # confirmed vat_return upload with no regard for which one was the
    # genuine match, so whichever sheet got processed last silently won -
    # usually the junk one. Parametrized over sheet order since the bug
    # was order-dependent, same as the TB regression above.
    c = http_client
    practice_id = signup(c, admin_email=f"vatmulti-{box_summary_first}@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "VAT Multi-Sheet Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
        "comparative_period_start": "2024-01-01", "comparative_period_end": "2024-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    content = _multi_sheet_vat_return_workbook(box_summary_first)
    xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    resp = c.post(
        f"/jobs/{job_id}/uploads",
        files=[("files", ("vat_return.xlsx", content, xlsx_type))],
        data={"section_report_type": "vat_return"},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    from app import storage
    from app.pipeline.canonical_data import load_canonical_data
    job = storage.get_job(job_id)

    vat_uploads = [u for u in job["uploads"].values() if u["report_type"] == "vat_return"]
    assert len(vat_uploads) == 2
    native = [u for u in vat_uploads if u.get("xero_native")]
    assert len(native) == 1, "exactly the genuine box-summary sheet should structurally match"

    # The native box-summary sheet auto-confirms on upload, but the
    # unrelated sheet doesn't - it still needs a human to click through
    # its mapping (same as any non-native upload). Confirming it here
    # mimics a preparer who doesn't notice anything's wrong (the file
    # WAS dropped into the right section, after all) and confirms it
    # with whatever mapping got suggested - exactly what corrupted data
    # on the real client file this is modelled on.
    unrelated = next(u for u in vat_uploads if not u.get("xero_native"))
    resp = c.post(
        f"/jobs/{job_id}/uploads/{unrelated['id']}/mapping",
        data={"action": "confirm", "report_type": "vat_return", "period": unrelated["period"]},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    job = storage.get_job(job_id)
    assert job["uploads"][unrelated["id"]]["confirmed"] is True

    data = load_canonical_data(job)
    assert data["vat_return"].iloc[0]["box1"] == pytest.approx(492.36), (
        f"data['vat_return'] should hold the genuine box-summary sheet's figures regardless of sheet order "
        f"(box_summary_first={box_summary_first}), got {data['vat_return'].to_dict('records')}"
    )


def _make_multisheet_vat_workbook() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    summary = wb.active
    summary.title = "Summary"
    summary.append(["Box 1", "Box 2", "Box 3", "Box 4", "Box 5", "Box 6", "Box 7", "Box 8", "Box 9"])
    summary.append([1000, 0, 1000, 200, 800, 15000, 5000, 0, 0])
    detail = wb.create_sheet("Detail")
    detail.append(["Date", "Account Code", "Description", "Debit", "Credit"])
    detail.append(["01/03/2025", "4000", "Sales invoice 101", "", "1000"])
    detail.append(["05/03/2025", "5000", "Purchase invoice 55", "500", ""])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_multisheet_workbook_expands_into_one_upload_per_sheet(http_client):
    """A VAT return export with separate Summary/Detail tabs used to be
    silently reduced to whichever sheet pandas reads by default - every
    sheet should now become its own classified sub-upload."""
    c = http_client
    practice_id = signup(c, admin_email="multisheet@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Multisheet Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(
        f"/jobs/{job_id}/uploads",
        files={"files": ("vat_return.xlsx", _make_multisheet_vat_workbook(),
                          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    from app import storage
    job = storage.get_job(job_id)
    assert len(job["uploads"]) == 2
    by_sheet = {u["sheet_name"]: u for u in job["uploads"].values()}
    assert by_sheet["Summary"]["report_type"] == "vat_return"
    assert by_sheet["Detail"]["report_type"] == "nominal_activity"
    assert by_sheet["Summary"]["display_name"] == "vat_return.xlsx (Summary)"


def test_report_notes_and_section_scoped_upload(http_client):
    """The job page shows a fixed section per report type, each with an
    editable instruction note (persisted per client, not per job) and its
    own upload form - a file dropped into a section is classified as that
    section's report type directly, no guessing needed for that part."""
    c = http_client
    practice_id = signup(c, admin_email="sections@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Sections Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert "VAT Return" in resp.text
    assert "Add VAT Return file(s)" in resp.text

    resp = c.post(f"/clients/{client_id}/notes/vat_return", data={
        "note": "Detail tab has the transaction-level data.", "next": f"/jobs/{job_id}",
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/jobs/{job_id}"

    from app import storage
    client = storage.get_client(client_id)
    assert client["report_notes"]["vat_return"] == "Detail tab has the transaction-level data."
    assert "Instruction note (set)" in c.get(f"/jobs/{job_id}").text

    bank_path = SAMPLE_DIR / "bank_statement_current.csv"
    resp = c.post(
        f"/jobs/{job_id}/uploads",
        data={"section_report_type": "bank_statement"},
        files={"files": (bank_path.name, bank_path.read_bytes(), "text/csv")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    job = storage.get_job(job_id)
    upload = next(iter(job["uploads"].values()))
    assert upload["report_type"] == "bank_statement"


def test_upload_route_rejects_confirm_with_no_report_type(http_client):
    """Guard against silently confirming an upload the system couldn't
    classify and the user didn't pick a type for either - that would mark
    it 'confirmed' with an empty mapping, contributing nothing to the
    generated workbook with no visible sign anything was wrong."""
    c = http_client
    practice_id = signup(c, admin_email="guard@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Guard Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(
        f"/jobs/{job_id}/uploads",
        files={"files": ("mystery.csv", b"Foo,Bar\n1,2\n", "text/csv")},
        follow_redirects=False,
    )
    location = resp.headers["location"]
    assert "/mapping" in location

    from app import storage
    job = storage.get_job(job_id)
    upload = next(iter(job["uploads"].values()))
    assert upload["report_type"] == ""

    resp = c.post(location, data={"action": "confirm"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == location  # bounced back, not confirmed

    job = storage.get_job(job_id)
    upload = next(iter(job["uploads"].values()))
    assert upload["confirmed"] is False
