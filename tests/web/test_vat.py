"""VAT: filing-period checklists, summing quarterly returns, and the VAT reconciliation through HTTP."""
import io

import pytest
from openpyxl import Workbook

from tests.helpers import requires_database
from tests.web.helpers import aged_debtors_workbook, confirm_all_pending_uploads, control_accounts_tb_workbook, signup

pytestmark = requires_database


@pytest.mark.parametrize("box_summary_first", [True, False])
def _vat_return_box_summary_workbook(period_text: str, box1: float, box4: float, box5: float) -> bytes:
    """A single-sheet Xero VAT Return box summary - see
    xero_reports.parse_vat_return_box_summary. period_text goes straight
    into the title row exactly as Xero writes it, e.g. 'For the period 01
    Mar 2025 - 31 May 2025' (a dash, not 'to')."""
    wb = Workbook()
    ws = wb.active
    ws.title = "VAT Return"
    ws.append(("Regression Test Client",))
    ws.append((period_text,))
    ws.append(("VAT Calculations",))
    ws.append(("VAT due in the period on sales and other outputs", "1", box1))
    ws.append(("Total VAT due (the sum of boxes 1 and 2)", "3", box1))
    ws.append(("VAT reclaimed in the period on purchases", "4", box4))
    ws.append(("VAT to pay HMRC", "5", box5))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_quarterly_vat_returns_are_summed_into_one_annual_total_per_year(http_client):
    """A client who files quarterly needs several VAT Return uploads
    combined into one annual figure per year before the VAT cross-check
    against the TB means anything - see pipeline/canonical_data.py's load_canonical_data
    handling of report_type "vat_return"/"vat_return_comparative". Three
    quarters land in the job's current year, one lands in the comparative
    year (by the quarter's own title-row dates, not upload order), and
    the combined current-year total should be the sum of its three
    quarters' box1/box4/box5 figures."""
    c = http_client
    practice_id = signup(c, admin_email="vatquarters@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Quarterly VAT Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-03-01", "current_period_end": "2026-02-28",
        "comparative_period_start": "2024-03-01", "comparative_period_end": "2025-02-28",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    quarters = [
        ("For the period 01 Mar 2025 - 31 May 2025", 1000.0, 400.0, 600.0),  # current Q1
        ("For the period 01 Jun 2025 - 31 Aug 2025", 1100.0, 450.0, 650.0),  # current Q2
        ("For the period 01 Sep 2025 - 30 Nov 2025", 1200.0, 500.0, 700.0),  # current Q3
        ("For the period 01 Dec 2024 - 28 Feb 2025", 900.0, 350.0, 550.0),   # comparative Q4
    ]
    for period_text, box1, box4, box5 in quarters:
        content = _vat_return_box_summary_workbook(period_text, box1, box4, box5)
        resp = c.post(
            f"/jobs/{job_id}/uploads",
            files=[("files", (f"vat_return_{box1}.xlsx", content, xlsx_type))],
            data={"section_report_type": "vat_return"},
            follow_redirects=False,
        )
        assert resp.status_code == 303

    from app import storage
    from app.pipeline.canonical_data import load_canonical_data
    job = storage.get_job(job_id)

    vat_uploads = [u for u in job["uploads"].values() if u["report_type"] == "vat_return"]
    assert len(vat_uploads) == 4
    by_period = {"current": 0, "comparative": 0}
    for u in vat_uploads:
        by_period[u["period"]] += 1
    assert by_period == {"current": 3, "comparative": 1}, (
        f"expected 3 quarters bucketed current and 1 comparative by their own title-row dates, got {vat_uploads}"
    )

    data = load_canonical_data(job)
    current = data["vat_return"].iloc[0]
    assert current["box1"] == pytest.approx(1000.0 + 1100.0 + 1200.0)
    assert current["box4"] == pytest.approx(400.0 + 450.0 + 500.0)
    assert current["box5"] == pytest.approx(600.0 + 650.0 + 700.0)

    comparative = data["vat_return_comparative"].iloc[0]
    assert comparative["box1"] == pytest.approx(900.0)
    assert comparative["box4"] == pytest.approx(350.0)
    assert comparative["box5"] == pytest.approx(550.0)


def test_vat_setup_wizard_flags_missing_filing_periods(http_client):
    """The VAT period wizard (the /jobs/{id}/vat-setup route in web/routers/jobs.py and
    vat_period_coverage) lets a preparer pick a VAT scheme once and see
    exactly which quarters are still outstanding, matched against each
    upload's own detected period-end date (see the
    "detected_period_end" field set in _ingest_one_upload's Xero-native
    branch) rather than upload order or count."""
    from app import storage
    from app.web.views import vat_period_coverage
    c = http_client

    practice_id = signup(c, admin_email="vatwizard@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "VAT Wizard Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    # No VAT scheme chosen yet - no coverage checklist at all.
    job = storage.get_job(job_id)
    assert vat_period_coverage(job) is None

    resp = c.post(f"/jobs/{job_id}/vat-setup", data={"vat_period_type": "quarterly"}, follow_redirects=False)
    assert resp.status_code == 303
    job = storage.get_job(job_id)
    assert job["vat_period_type"] == "quarterly"
    coverage = vat_period_coverage(job)
    assert [p["covered"] for p in coverage["current"]] == [False, False, False, False]
    assert coverage["comparative"] is None  # job has no comparative period set up

    xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    content = _vat_return_box_summary_workbook("For the period 01 Apr 2025 - 30 Jun 2025", 500.0, 200.0, 300.0)
    resp = c.post(
        f"/jobs/{job_id}/uploads",
        files=[("files", ("q2.xlsx", content, xlsx_type))],
        data={"section_report_type": "vat_return"},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    job = storage.get_job(job_id)
    coverage = vat_period_coverage(job)
    from datetime import date
    by_end = {p["expected_end"]: p["covered"] for p in coverage["current"]}
    assert by_end[date(2025, 6, 30)] is True
    assert by_end[date(2025, 3, 31)] is False
    assert by_end[date(2025, 9, 30)] is False
    assert by_end[date(2025, 12, 31)] is False

    resp = c.get(f"/jobs/{job_id}")
    assert "VAT filing periods" in resp.text
    assert "period ending 30 Jun 2025" in resp.text


def test_vat_setup_rejects_invalid_period_type(http_client):
    c = http_client
    practice_id = signup(c, admin_email="vatwizardbad@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Bad Scheme Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/jobs/{job_id}/vat-setup", data={"vat_period_type": "fortnightly"}, follow_redirects=False)
    assert resp.status_code == 400


def test_simple_period_checklist_for_tb_and_aged_listings(http_client):
    """The same "is it here yet" visibility the VAT wizard gives quarterly
    returns, but for the report types that are always exactly one file per
    period so there's no scheme to pick - see web/views.py's
    SIMPLE_CHECKLIST_TYPES/simple_period_coverage. Trial Balance checks
    both current (required) and comparative (optional, only when the job
    has a comparative period); Aged Debtors/Creditors only ever check
    current, since DATA_KEY has no comparative entry for them at all - the
    debtors/creditors control recon only ever needs the current listing
    against the current TB."""
    from app import storage
    from app.web.views import simple_period_coverage
    c = http_client

    practice_id = signup(c, admin_email="simplechecklist@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Simple Checklist Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
        "comparative_period_start": "2024-01-01", "comparative_period_end": "2024-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    # Nothing uploaded yet - everything missing, TB shows a comparative
    # row (job has one), aged listings don't offer one at all.
    job = storage.get_job(job_id)
    tb_cov = simple_period_coverage(job, "trial_balance", True)
    debtors_cov = simple_period_coverage(job, "aged_debtors", False)
    assert tb_cov == {"current": False, "comparative": False}
    assert debtors_cov == {"current": False, "comparative": None}

    resp = c.get(f"/jobs/{job_id}")
    assert "Comparative period" in resp.text  # appears at least once, for TB

    xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    for section_report_type, filename, content in [
        ("trial_balance", "tb.xlsx", control_accounts_tb_workbook()),
        ("aged_debtors", "aged_debtors.xlsx", aged_debtors_workbook()),
    ]:
        resp = c.post(
            f"/jobs/{job_id}/uploads", data={"section_report_type": section_report_type},
            files={"files": (filename, content, xlsx_type)},
            follow_redirects=False,
        )
        assert resp.status_code == 303
    confirm_all_pending_uploads(c, job_id)

    job = storage.get_job(job_id)
    tb_cov = simple_period_coverage(job, "trial_balance", True)
    debtors_cov = simple_period_coverage(job, "aged_debtors", False)
    assert tb_cov == {"current": True, "comparative": False}
    assert debtors_cov == {"current": True, "comparative": None}

    resp = c.get(f"/jobs/{job_id}")
    html = resp.text
    tb_i = html.find("Trial Balance</h2>")
    debtors_i = html.find("Aged Debtors</h2>")
    tb_section = html[tb_i:tb_i + 1500]
    debtors_section = html[debtors_i:debtors_i + 1500]
    assert 'badge ok">uploaded</span>' in tb_section
    assert "Current period" in tb_section
    assert "isn't used by this system's checks" in debtors_section


def _vat_recon_workbook(rows: list[list]) -> bytes:
    """A simple single-sheet Excel file with headers that match the VAT
    reconciliation alias dictionaries (mapping.ALIASES["vat_gl"] etc.)
    closely enough for auto-suggestion to map every column on its own."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(["Date", "Reference", "Contact", "Description", "Net Amount", "VAT Amount"])
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_vat_reconciliation_end_to_end_through_http_and_into_the_workbook(http_client):
    """Full VAT Reconciliation workspace flow over real HTTP requests: a
    General Ledger upload, two Filed VAT Return detail uploads (Box 1 and
    Box 4, each simulating the "combine multiple files" case with two
    files apiece), settings, the standalone Run button, and finally that
    the same results land in the generated workbook (see step 2 of pipeline/generate.py, which folds vat_reconciliation.reconcile() into the main results
    list) - proving this section works both on its own and as part of
    the full pipeline."""
    c = http_client
    practice_id = signup(c, admin_email="vat-recon@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "VAT Recon Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    gl_bytes = _vat_recon_workbook([
        ["2025-01-15", "INV-100", "Acme Ltd", "Sale", 1000, 200],   # matches Box 1 filed item exactly
        ["2025-01-20", "INV-101", "Beta Ltd", "Sale", 500, 100],    # matches by reference, VAT amount differs (variance)
        ["2025-02-01", "BILL-200", "Gamma Supplies", "Purchase", 800, 160],  # matches Box 4 filed item exactly
        ["2025-03-01", "MYSTERY-1", "Nobody Ltd", "Unexplained", 50, 10],    # neither box's filed return mentions this
    ])
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "vat_gl"},
        files={"files": ("gl.xlsx", gl_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    filed_sales_q1 = _vat_recon_workbook([["2025-01-15", "INV-100", "Acme Ltd", "", 1000, 200]])
    filed_sales_q2 = _vat_recon_workbook([["2025-01-20", "INV-101", "Beta Ltd", "", 500, 105]])  # £5 variance vs GL
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "vat_filed_sales"},
        files=[
            ("files", ("filed_sales_q1.xlsx", filed_sales_q1, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
            ("files", ("filed_sales_q2.xlsx", filed_sales_q2, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
        ],
        follow_redirects=False,
    )
    assert resp.status_code == 303

    filed_purchases = _vat_recon_workbook([["2025-02-01", "BILL-200", "Gamma Supplies", "", 800, 160]])
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "vat_filed_purchases"},
        files={"files": ("filed_purchases.xlsx", filed_purchases, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    from app import storage
    job = storage.get_job(job_id)
    assert len(job["uploads"]) == 4  # 1 GL + 2 filed sales files + 1 filed purchases file
    by_type = {}
    for u in job["uploads"].values():
        by_type.setdefault(u["report_type"], []).append(u)
    assert len(by_type["vat_gl"]) == 1
    assert len(by_type["vat_filed_sales"]) == 2
    assert len(by_type["vat_filed_purchases"]) == 1

    confirm_all_pending_uploads(c, job_id)
    job = storage.get_job(job_id)
    assert all(u["confirmed"] for u in job["uploads"].values())

    resp = c.post(f"/jobs/{job_id}/vat-recon-settings", data={"vat_recon_basis": "accrual", "vat_recon_tolerance": "0.0"}, follow_redirects=False)
    assert resp.status_code == 303

    resp = c.post(f"/jobs/{job_id}/vat-recon/run", follow_redirects=False)
    assert resp.status_code == 303

    job = storage.get_job(job_id)
    results = {r["name"]: r for r in job["vat_recon_results"]}
    assert set(results) == {
        "VAT Recon - Box 1 (Sales)", "VAT Recon - Box 4 (Purchases)", "VAT Recon - General Ledger Coverage",
        "VAT Recon - suggested box for unmatched General Ledger items",
    }
    assert results["VAT Recon - Box 1 (Sales)"]["status"] == "review"  # INV-101 variance
    assert results["VAT Recon - Box 4 (Purchases)"]["status"] == "ok"
    assert results["VAT Recon - General Ledger Coverage"]["status"] == "review"  # MYSTERY-1 unaccounted for
    box1_review = results["VAT Recon - Box 1 (Sales)"]["extra_detail"]
    assert any(row["Reference"] == "INV-101" and row["Exception type"] == "Matched but VAT amount differs" for row in box1_review)

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert "VAT Reconciliation" in resp.text
    assert "INV-101" in resp.text

    resp = c.post(f"/jobs/{job_id}/generate", follow_redirects=False)
    assert resp.status_code == 303

    job = storage.get_job(job_id)
    summary_by_name = {s["name"]: s for s in job["summary"]}
    assert summary_by_name["VAT Recon - Box 1 (Sales)"]["status"] == "review"
    assert summary_by_name["VAT Recon - Box 4 (Purchases)"]["status"] == "ok"

    import openpyxl as _openpyxl
    resp = c.get(f"/jobs/{job_id}/download")
    assert resp.status_code == 200
    wb = _openpyxl.load_workbook(io.BytesIO(resp.content))
    assert any("VAT Recon - Box 1" in name for name in wb.sheetnames)
    assert any("VAT Recon - Box 4" in name for name in wb.sheetnames)


def _vat_box_transactions_workbook(box1_rows: list[list], box4_rows: list[list]) -> bytes:
    """A synthetic 'Transactions by VAT Box' export in Xero's real shape -
    see xero_reports.parse_vat_box_transactions. Each row is
    [date, account, reference, details, vat, net]."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    # pandas treats the sheet's first row as the header, discarding its
    # content - a real export always has title/client-name/period rows
    # before the first "Box N" section, so these are needed for the file
    # to parse the same way a real one does (see xero_reports._load_raw).
    ws.append(["Transactions by VAT Box"])
    ws.append(["Test Client Ltd"])
    ws.append(["For the period 01 Jan 2025 - 31 Dec 2025"])
    ws.append([])
    ws.append(["Box 1", "VAT due in the period on sales and other outputs", "", "", sum(r[4] for r in box1_rows), ""])
    ws.append(["20% (VAT on Income)"])
    ws.append(["Date", "Account", "Reference", "Details", "VAT", "Net"])
    for row in box1_rows:
        ws.append(row)
    ws.append([])
    ws.append(["Box 4", "VAT reclaimed in the period on purchases and other inputs", "", "", sum(r[4] for r in box4_rows), ""])
    ws.append(["20% (VAT on Expenses)"])
    ws.append(["Date", "Account", "Reference", "Details", "VAT", "Net"])
    for row in box4_rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_vat_box_transactions_upload_feeds_both_box1_and_box4_through_http(http_client):
    """A single 'Transactions by VAT Box' upload (Xero's real VAT Return
    export shape) should auto-confirm without any mapping step and feed
    BOTH the Box 1 (Sales) and Box 4 (Purchases) sides of the VAT
    Reconciliation workspace on its own - see the handling of
    report_type "vat_box_transactions" in pipeline/canonical_data.py and xero_reports.
    parse_vat_box_transactions. Previously the workspace could only be
    fed by two separately-sourced filed-return detail files; this is one
    upload doing the job of both, straight from the client's own VAT
    Return export."""
    from app import storage
    c = http_client

    practice_id = signup(c, admin_email="vatbox@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "VAT Box Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    gl_bytes = _vat_recon_workbook([
        ["2025-01-15", "INV-100", "Acme Ltd", "Sale", 1000, 200],
        ["2025-02-01", "BILL-200", "Gamma Supplies", "Purchase", 800, 160],
    ])
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "vat_gl"},
        files={"files": ("gl.xlsx", gl_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    vat_box_bytes = _vat_box_transactions_workbook(
        box1_rows=[["15/01/2025", "Sales(200)", "INV-100", "Acme Ltd", 200, 1000]],
        box4_rows=[["01/02/2025", "Purchases(300)", "BILL-200", "Gamma Supplies", 160, 800]],
    )
    resp = c.post(
        f"/jobs/{job_id}/uploads",
        files={"files": ("vat_return_box_transactions.xlsx", vat_box_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    job = storage.get_job(job_id)
    vat_box_uploads = [u for u in job["uploads"].values() if u["report_type"] == "vat_box_transactions"]
    assert len(vat_box_uploads) == 1
    assert vat_box_uploads[0]["confirmed"] is True  # auto-confirmed, no manual mapping needed
    assert vat_box_uploads[0]["xero_native"] is True

    confirm_all_pending_uploads(c, job_id)  # just the GL upload - vat_box_transactions is already confirmed
    job = storage.get_job(job_id)
    assert all(u["confirmed"] for u in job["uploads"].values())

    resp = c.post(f"/jobs/{job_id}/vat-recon/run", follow_redirects=False)
    assert resp.status_code == 303

    job = storage.get_job(job_id)
    results = {r["name"]: r for r in job["vat_recon_results"]}
    assert results["VAT Recon - Box 1 (Sales)"]["status"] == "ok"
    assert results["VAT Recon - Box 4 (Purchases)"]["status"] == "ok"


def test_vat_reconciliation_cash_basis_combination_matching_through_http(http_client):
    """Cash-basis combination matching (vat_reconciliation.match_box
    passes 4 and 5 - several GL legs summing to one filed row, and the
    mirror case, several filed rows summing to one GL row) had only ever
    been exercised directly against hand-built DataFrames before, never
    through the real upload -> mapping-confirm -> run HTTP path. Also
    covers a real bug found the same way: a filed return row with no date
    column at all (this test's third invoice) leaves `date` as `pd.NaT`
    after apply_mapping - a perfectly ordinary real-world event (not
    every export tracks an invoice date the same way) - and the
    jsonable helper in pipeline/serialization.py checked `isinstance(value, pd.Timestamp)` to convert
    dates for JSONB storage, but pd.NaT is its own singleton type, never
    a Timestamp subclass, so that bare NaT reached json.dumps() and
    crashed the whole save with an unhandled 500 instead of completing
    the run. See test_jsonable.py for the fix's direct unit tests; this
    test locks in the fix at the HTTP layer, where it actually surfaced,
    alongside confirming both combination directions work."""
    c = http_client
    practice_id = signup(c, admin_email="vat-combo@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "VAT Combo Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    # Acme Ltd: 3 partial GL receipts (400+350+250=1000) that only tie out
    # combined -> Pass 4 (several GL legs -> one filed Box 1 row).
    # Beta Supplies: one combined GL payment (600) that is the sum of two
    # separate filed Box 4 invoices (250+350) -> Pass 5 (one GL row ->
    # several filed rows). Echo Ltd: a plain reference match (no
    # combination involved) whose filed invoice has no date at all.
    gl_bytes = _vat_recon_workbook([
        ["2025-06-05", "RCPT-A1", "Acme Ltd", "Part payment 1", 2000, 400],
        ["2025-06-12", "RCPT-A2", "Acme Ltd", "Part payment 2", 1750, 350],
        ["2025-06-19", "RCPT-A3", "Acme Ltd", "Part payment 3", 1250, 250],
        ["2025-06-22", "PAY-BETA-1", "Beta Supplies", "Combined supplier payment", 3000, 600],
        ["2025-06-25", "INV-E700", "Echo Ltd", "Sale", 300, 60],
    ])
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "vat_gl"},
        files={"files": ("gl.xlsx", gl_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    filed_sales = _vat_recon_workbook([["2025-06-01", "INV-A500", "Acme Ltd", "", 5000, 1000]])
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "vat_filed_sales"},
        files={"files": ("filed_sales.xlsx", filed_sales, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    # No Date column at all - some filed-return exports genuinely don't
    # carry one at invoice-line grain - so `date` comes back as pd.NaT
    # for this row once apply_mapping defaults and parses it.
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Reference", "Customer", "Description", "Net Amount", "VAT Amount"])
    ws.append(["INV-E700", "Echo Ltd", "", 300, 60])
    buf = io.BytesIO()
    wb.save(buf)
    filed_sales_no_date = buf.getvalue()
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "vat_filed_sales"},
        files={"files": ("filed_sales_no_date.xlsx", filed_sales_no_date, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    filed_purchases = _vat_recon_workbook([
        ["2025-06-15", "PINV-1", "Beta Supplies", "", 1250, 250],
        ["2025-06-18", "PINV-2", "Beta Supplies", "", 1750, 350],
    ])
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "vat_filed_purchases"},
        files={"files": ("filed_purchases.xlsx", filed_purchases, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    confirm_all_pending_uploads(c, job_id)

    resp = c.post(f"/jobs/{job_id}/vat-recon-settings", data={"vat_recon_basis": "cash", "vat_recon_tolerance": "0.0"}, follow_redirects=False)
    assert resp.status_code == 303

    resp = c.post(f"/jobs/{job_id}/vat-recon/run", follow_redirects=False)
    assert resp.status_code == 303, "this used to 500 - a blank/NaT filed-invoice date crashed save_job()"

    from app import storage
    job = storage.get_job(job_id)
    results = {r["name"]: r for r in job["vat_recon_results"]}

    box1 = results["VAT Recon - Box 1 (Sales)"]
    assert box1["status"] == "ok"
    assert len(box1["matched_detail"]) == 2
    by_ref = {r["Filed reference"]: r for r in box1["matched_detail"]}
    assert "combined GL postings" in by_ref["INV-A500"]["Match basis"]
    assert by_ref["INV-A500"]["GL VAT"] == 1000.0
    assert by_ref["INV-E700"]["Match basis"] == "reference"
    assert by_ref["INV-E700"]["Filed date"] is None, "the missing date should serialize as None, not crash"

    box4 = results["VAT Recon - Box 4 (Purchases)"]
    assert box4["status"] == "ok"
    assert len(box4["matched_detail"]) == 1
    assert "combined filed items" in box4["matched_detail"][0]["Match basis"]
    assert box4["matched_detail"][0]["Filed reference"] == "PINV-1; PINV-2"
