"""The checks that run on their own from the job page, through HTTP."""
import io

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from tests.helpers import requires_database
from tests.web.helpers import aged_debtors_workbook, confirm_all_pending_uploads, control_accounts_tb_workbook, signup

pytestmark = requires_database


def _pl_variance_workbook(rows: list[list]) -> bytes:
    """A generic-mapped Profit & Loss export - real header names matching
    the alias dictionaries, so the auto-suggested mapping already needs
    no manual override."""
    wb = Workbook()
    ws = wb.active
    ws.append(["Account Code", "Account Name", "P&L Category", "Amount"])
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_pl_variance_review_end_to_end_with_client_history(http_client):
    """Full P&L Variance Review flow across two jobs for the same client:
    year 1 has nothing worth flagging and seeds the client's year-on-year
    history (client["pl_history"] - see app/pl_variance.py); year 2's
    Marketing account spikes well beyond materiality, driven by one
    contact who also posts to a different code (the "posted to multiple
    codes" misallocation-candidate check), and gets annotated as "New
    this year" against a client with exactly one prior (unflagged) year
    on record. Also checks the client-facing report downloads and that
    the standalone review folds into the full Generate pipeline."""
    from app import storage
    c = http_client

    practice_id = signup(c, admin_email="plvariance@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Acme Trading Ltd"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]

    # --- Job 1: year ended 2024-12-31 - quiet year, seeds history ---
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2024-01-01", "current_period_end": "2024-12-31",
        "comparative_period_start": "2023-01-01", "comparative_period_end": "2023-12-31",
    }, follow_redirects=False)
    job1_id = resp.headers["location"].rsplit("/", 1)[-1]

    _upload_and_confirm_with_period(
        c, job1_id, "profit_and_loss", "pl_current_1.xlsx",
        _pl_variance_workbook([["4000", "Sales", "Turnover", -100000], ["6000", "Marketing", "Overheads", 8000]]),
        "current",
    )
    _upload_and_confirm_with_period(
        c, job1_id, "profit_and_loss", "pl_comp_1.xlsx",
        _pl_variance_workbook([["4000", "Sales", "Turnover", -95000], ["6000", "Marketing", "Overheads", 7500]]),
        "comparative",
    )

    resp = c.post(f"/jobs/{job1_id}/pl-variance/run", follow_redirects=False)
    assert resp.status_code == 303
    job1 = storage.get_job(job1_id)
    assert job1["pl_variance_results"][0]["status"] == "ok"

    client = storage.get_client(client_id)
    assert "2024-12-31" in client["pl_history"]
    assert client["pl_history"]["2024-12-31"]["6000|Marketing"]["flagged"] is False

    # --- Job 2: year ended 2025-12-31 - Marketing spikes ---
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
        "comparative_period_start": "2024-01-01", "comparative_period_end": "2024-12-31",
    }, follow_redirects=False)
    job2_id = resp.headers["location"].rsplit("/", 1)[-1]

    _upload_and_confirm_with_period(
        c, job2_id, "profit_and_loss", "pl_current_2.xlsx",
        _pl_variance_workbook([["4000", "Sales", "Turnover", -120000], ["6000", "Marketing", "Overheads", 25000]]),
        "current",
    )
    _upload_and_confirm_with_period(
        c, job2_id, "profit_and_loss", "pl_comp_2.xlsx",
        _pl_variance_workbook([["4000", "Sales", "Turnover", -100000], ["6000", "Marketing", "Overheads", 8000]]),
        "comparative",
    )
    _upload_and_confirm_with_period(
        c, job2_id, "nominal_activity", "gl_2.xlsx",
        _control_accounts_nominal_workbook_variant([
            ["2025-03-01", "6000", "Marketing", "INV1", "ads", "Acme Agency", 15000, 0],
            ["2025-04-01", "6200", "Travel", "INV2", "travel", "Acme Agency", 4000, 0],
            ["2025-05-01", "6000", "Marketing", "INV3", "campaign", "Acme Agency", 10000, 0],
        ]),
        "current",
    )

    resp = c.post(f"/jobs/{job2_id}/pl-variance/run", follow_redirects=False)
    assert resp.status_code == 303
    job2 = storage.get_job(job2_id)
    result = job2["pl_variance_results"][0]
    assert result["status"] == "review"

    marketing = next(r for r in result["detail"] if r["account_name"] == "Marketing")
    assert marketing["flag"] is True
    assert marketing["current_year"] == pytest.approx(25000.0)
    assert marketing["comparative_year"] == pytest.approx(8000.0)
    assert "New this year" in marketing["historical_pattern"]

    extra_contacts = {row["Contact"] for row in result["extra_detail"]}
    assert extra_contacts == {"Acme Agency"}
    extra_accounts = {row["Account"] for row in result["extra_detail"]}
    assert "6200 - Travel" in extra_accounts

    # Client-facing report downloads and is a real xlsx
    resp = c.get(f"/jobs/{job2_id}/pl-variance/client-report")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert resp.content[:2] == b"PK"  # zip signature - a real xlsx

    # Folds into the full Generate pipeline too
    resp = c.post(f"/jobs/{job2_id}/generate", follow_redirects=False)
    assert resp.status_code == 303
    job2 = storage.get_job(job2_id)
    assert job2["status"] == "generated"
    summary_names = {s["name"] for s in job2["summary"]}
    assert "P&L variance review (current vs comparative)" in summary_names


def _control_accounts_nominal_workbook_variant(rows: list[list]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(["Date", "Account Code", "Account Name", "Reference", "Description", "Contact", "Debit", "Credit"])
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_nominal_matrix_gl_workbook() -> bytes:
    """A Xero-native 'Account Transactions' export with two sections:
    'Repairs and Maintenance' (the nominal matrix's subject, 14 rows
    exercising the OTHER-bucket top-10 cap, a multi-code-split 'and N
    more' related-account entry, an unallocated entry, and a contact with
    a dominant allocation history for the suggestion engine) and 'Motor
    Expenses' (one clean row, a contrast that should come back "ok")."""
    from datetime import datetime as _dt

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Account Transactions"
    ws.append(["Account Transactions"])
    ws.append(["Matrix Test Co"])
    ws.append(["For the period 1 January 2025 to 31 December 2025"])
    ws.append(["Date", "Source", "Contact", "Contact Group", "Description", "Invoice Number", "Reference",
                "Debit", "Credit", "Running Balance", "Gross", "Net", "VAT", "VAT Rate", "VAT Rate Name",
                "Account Code", "Account Type", "Related account"])

    def row(date, contact, ref, debit, code, related):
        ws.append([date, "Spend Money", contact, None, contact, None, ref, debit, 0, None, None, None, None,
                    None, "No VAT", code, "Overhead", related])

    ws.append(["Repairs and Maintenance"])
    row(_dt(2025, 2, 1), "Fix It Ltd", "R-1", 600, "6200", "1200 - Bank Current Account")
    row(_dt(2025, 3, 1), "Fix It Ltd", "R-2", 620, "6200", "1200 - Bank Current Account")
    row(_dt(2025, 4, 1), "Fix It Ltd", "R-3", 550, "6200", "")  # unallocated
    row(_dt(2025, 4, 15), "Mixed Vendor", "R-4", 700, "6200",
        "1200 - Bank Current Account, 1250 - Petty Cash and 2 more")  # multi-code split
    suppliers = [
        ("Alpha Supplies", 5000), ("Bravo Supplies", 4500), ("Charlie Supplies", 4000), ("Delta Supplies", 3500),
        ("Echo Supplies", 3000), ("Foxtrot Supplies", 2500), ("Golf Supplies", 2000), ("Hotel Supplies", 1500),
        ("India Supplies", 1000),
    ]
    for i, (name, amount) in enumerate(suppliers):
        row(_dt(2025, 5, 1 + i), name, f"S-{i}", amount, "6200", f"30{i:02d} - {name} Contra")
    row(_dt(2025, 6, 1), "Juliet Supplies", "S-J", 800, "6200", "3010 - Juliet Supplies Contra")
    ws.append(["Total Repairs and Maintenance", None, None, None, None, None, None, 0, 0, 0, 0, 0, 0, None, None, None, None, None])

    ws.append(["Motor Expenses"])
    row(_dt(2025, 3, 10), "Motor Supplies Ltd", "M-1", 300, "6300", "1200 - Bank Current Account")
    ws.append(["Total Motor Expenses", None, None, None, None, None, None, 0, 0, 0, 0, 0, 0, None, None, None, None, None])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_nominal_matrix_and_accruals_prepayments_through_full_generate(http_client):
    """Neither Nominal Analysis Matrix nor Accruals & Prepayments has a
    standalone run-on-its-own section (unlike VAT/PAYE/Control Accounts/
    Debtors & Creditors/FAR/Bank) - both only run inside the full Generate
    pipeline, so this drives that pipeline end to end rather than a
    dedicated "Run" route. Nominal Matrix needs Xero-native nominal
    activity specifically (contra_code/contra_name/contra_needs_review -
    see app/nominal_matrix.py's own docstring on why generic-mapped
    uploads can't produce this schedule); Accruals & Prepayments works
    off ordinary generic-mapped TB/nominal activity."""
    c = http_client
    practice_id = signup(c, admin_email="matrix-accruals@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Matrix Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
        "comparative_period_start": "2024-01-01", "comparative_period_end": "2024-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "nominal_activity"},
        files={"files": ("gl.xlsx", _make_nominal_matrix_gl_workbook(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    from openpyxl import Workbook

    def _make_tb(rows):
        wb = Workbook()
        ws = wb.active
        ws.append(["Account Code", "Account Name", "Account Type", "Debit", "Credit"])
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    tb_current = _make_tb([
        ["6200", "Repairs and Maintenance", "Overhead", 30270, 0],
        ["6300", "Motor Expenses", "Overhead", 300, 0],
        ["1400", "Prepaid Insurance", "Prepayment", 2000, 0],
        ["1410", "Prepaid Rent", "Prepayment", 1200, 0],
        ["2400", "Accrued Expenses", "Current Liability", 0, 800],
        ["2410", "Accruals - Other", "Current Liability", 0, 1200],
        ["2420", "Accrued Expenses - VAT", "Current Liability", 0, 300],
    ])
    tb_comparative = _make_tb([
        ["1400", "Prepaid Insurance", "Prepayment", 1500, 0],
        ["1410", "Prepaid Rent", "Prepayment", 2000, 0],
        ["2400", "Accrued Expenses", "Current Liability", 0, 600],
        ["2410", "Accruals - Other", "Current Liability", 0, 1000],
    ])
    # Explicit period on confirm - a bare TB has no date column for
    # guess_period to key off, and its "second upload of this type is
    # probably comparative" fallback only kicks in once the FIRST is
    # already confirmed, which it isn't yet when both are uploaded
    # back to back before either is confirmed.
    _upload_and_confirm_with_period(c, job_id, "trial_balance", "tb.xlsx", tb_current, "current")
    _upload_and_confirm_with_period(c, job_id, "trial_balance", "tb_comparative.xlsx", tb_comparative, "comparative")
    confirm_all_pending_uploads(c, job_id)

    resp = c.post(f"/jobs/{job_id}/generate", follow_redirects=False)
    assert resp.status_code == 303

    from app import storage
    job = storage.get_job(job_id)
    summary_by_name = {row["name"]: row for row in job["summary"]}

    ap = summary_by_name["Accruals & Prepayments schedule"]
    assert ap["status"] == "review"
    assert "Accrued Expenses - VAT" not in ap["message"]  # excluded (accrued expenses that's actually a VAT account)

    sugg = summary_by_name["Nominal activity - suggested allocations for unallocated transactions"]
    assert sugg["status"] == "review"

    resp = c.get(f"/jobs/{job_id}/download")
    assert resp.status_code == 200
    import openpyxl as _openpyxl
    wb_out = _openpyxl.load_workbook(io.BytesIO(resp.content))
    matrix_sheet_name = next(n for n in wb_out.sheetnames if "Repairs and Maintenance" in n)
    ws_matrix = wb_out[matrix_sheet_name]
    rows_out = list(ws_matrix.iter_rows(values_only=True))

    status_row_text = rows_out[4][0]
    assert "REVIEW" in status_row_text
    assert "multi-code split" in status_row_text
    assert "550" in status_row_text
    assert "folded into" in status_row_text

    header_row = next(r for r in rows_out if r and "TOTAL" in [str(c) for c in r])
    headers = [str(c) for c in header_row if c is not None]
    assert "1200 - Bank Current Account" in headers, "Bank Current Account should survive as its own top-10 column"
    assert "OTHER (see nominal activity detail)" in headers, "expected an OTHER column given >10 distinct contra labels"

    motor_sheet_name = next(n for n in wb_out.sheetnames if "Motor Expenses" in n)
    motor_rows = list(wb_out[motor_sheet_name].iter_rows(values_only=True))
    assert "OK" in motor_rows[4][0]


def test_nominal_matrix_and_accruals_prepayments_standalone_run_through_http(http_client):
    """Nominal Analysis Matrix and Accruals & Prepayments as their own
    standalone sections, same treatment as Control Accounts/Debtors &
    Creditors/Fixed Asset Register/Bank Reconciliation above - each with
    its own independent "Run" button, reusing the job's existing Trial
    Balance/Nominal Activity uploads. MatrixResult (nominal_matrix.
    build_all_matrices) has no `name` field, unlike ReconResult, so
    _matrix_result_to_dict synthesises one from account_code/account_name
    - same shape decision as _control_account_result_to_dict."""
    c = http_client
    practice_id = signup(c, admin_email="matrix-standalone@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Matrix Standalone Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
        "comparative_period_start": "2024-01-01", "comparative_period_end": "2024-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "nominal_activity"},
        files={"files": ("gl.xlsx", _make_nominal_matrix_gl_workbook(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    from openpyxl import Workbook

    def _make_tb(rows):
        wb = Workbook()
        ws = wb.active
        ws.append(["Account Code", "Account Name", "Account Type", "Debit", "Credit"])
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    tb_current = _make_tb([
        ["6200", "Repairs and Maintenance", "Overhead", 30270, 0],
        ["6300", "Motor Expenses", "Overhead", 300, 0],
        ["1400", "Prepaid Insurance", "Prepayment", 2000, 0],
        ["1410", "Prepaid Rent", "Prepayment", 1200, 0],
        ["2400", "Accrued Expenses", "Current Liability", 0, 800],
        ["2410", "Accruals - Other", "Current Liability", 0, 1200],
        ["2420", "Accrued Expenses - VAT", "Current Liability", 0, 300],
    ])
    tb_comparative = _make_tb([
        ["1400", "Prepaid Insurance", "Prepayment", 1500, 0],
        ["1410", "Prepaid Rent", "Prepayment", 2000, 0],
        ["2400", "Accrued Expenses", "Current Liability", 0, 600],
        ["2410", "Accruals - Other", "Current Liability", 0, 1000],
    ])
    _upload_and_confirm_with_period(c, job_id, "trial_balance", "tb.xlsx", tb_current, "current")
    _upload_and_confirm_with_period(c, job_id, "trial_balance", "tb_comparative.xlsx", tb_comparative, "comparative")
    confirm_all_pending_uploads(c, job_id)

    resp = c.post(f"/jobs/{job_id}/nominal-matrix/run", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/jobs/{job_id}#nominal-matrix"

    resp = c.post(f"/jobs/{job_id}/accruals-prepayments/run", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/jobs/{job_id}#accruals-prepayments"

    from app import storage
    job = storage.get_job(job_id)

    mx_results = {r["name"]: r for r in job["nominal_matrix_results"]}
    repairs_name = next(n for n in mx_results if "Repairs and Maintenance" in n)
    repairs = mx_results[repairs_name]
    assert repairs["status"] == "review"
    assert "multi-code split" in repairs["message"]
    assert repairs["extra_detail"], "expected the OTHER-bucket breakdown"
    # Regression check for a real bug found via this exact standalone
    # section (screenshot of the rendered table): Postgres jsonb does NOT
    # preserve object key order on a save/reload round trip - it
    # re-orders keys by length, then lexicographically - so several
    # similar-length contra-account column names ("3000 - Alpha Supplies
    # Contra", "3004 - Echo Supplies Contra", ...) came back visibly
    # scrambled unless detail_columns is stored and used explicitly. This
    # asserts the real Postgres-stored order, not just an in-memory dict.
    assert repairs["detail_columns"][:4] == ["date", "reference", "description", "contact"]
    assert repairs["detail_columns"][-2:] == ["TOTAL", "DIFF"]
    assert repairs["detail_columns"].index("1200 - Bank Current Account") < repairs["detail_columns"].index("3000 - Alpha Supplies Contra")
    motor_name = next(n for n in mx_results if "Motor Expenses" in n)
    assert mx_results[motor_name]["status"] == "ok"
    suggestion_name = next(n for n in mx_results if "suggested allocations" in n.lower())
    assert mx_results[suggestion_name]["status"] == "review"
    assert mx_results[suggestion_name]["detail"][0]["Contact"] == "Fix It Ltd"

    ap_results = job["accruals_prepayments_results"]
    assert len(ap_results) == 1
    ap = ap_results[0]
    assert ap["status"] == "review"
    assert "Accrued Expenses - VAT" not in ap["message"]
    codes = {row["Nominal code"] for row in ap["detail"]}
    assert codes == {"1400", "1410", "2400", "2410"}, "the VAT-related accrual account should never appear"

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert "Nominal Analysis Matrix" in resp.text
    assert "Accruals &amp; Prepayments" in resp.text or "Accruals & Prepayments" in resp.text
    assert "Repairs and Maintenance" in resp.text


def _make_payroll_gl_workbook() -> bytes:
    """A minimal but genuinely Xero-native 'Account Transactions' export
    (title rows + one section per account + a Total row per section,
    exactly the shape app.xero_reports.parse_account_transactions
    expects) - one real wages payment, one HMRC payment, one pension
    payment, posted the way a real client export this feature was
    designed against actually does it: net-pay-only postings coded
    straight against a running account, contact carrying the payee
    name, no reference numbers."""
    from datetime import datetime as _dt

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Account Transactions"
    ws.append(["Account Transactions"])
    ws.append(["Test Co Ltd"])
    ws.append(["For the period 1 April 2025 to 31 March 2026"])
    ws.append(["Date", "Source", "Contact", "Contact Group", "Description", "Invoice Number", "Reference",
                "Debit", "Credit", "Running Balance", "Gross", "Net", "VAT", "VAT Rate", "VAT Rate Name",
                "Account Code", "Account Type", "Related account"])
    ws.append(["Wages Payable - Payroll"])
    ws.append([_dt(2025, 5, 2), "Spend Money", "Jamie Doe", None, "Jamie Doe", None, None,
                1084.84, 0, None, None, None, None, None, "No VAT", "814", "Liability", "BANK"])
    ws.append(["Total Wages Payable - Payroll", None, None, None, None, None, None, 0, 0, 0, 0, 0, 0, None, None, None, None, None])
    ws.append(["PAYE Payable"])
    ws.append([_dt(2025, 5, 20), "Spend Money", "HMRC", None, "HMRC", None, None,
                449.52, 0, None, None, None, None, None, "No VAT", "825", "Liability", "BANK"])
    ws.append(["Total PAYE Payable", None, None, None, None, None, None, 0, 0, 0, 0, 0, 0, None, None, None, None, None])
    ws.append(["Pensions Costs"])
    ws.append([_dt(2025, 5, 21), "Spend Money", "Nest", None, "Nest", None, None,
                145.60, 0, None, None, None, None, None, "No VAT", "482", "Expense", "BANK"])
    ws.append(["Total Pensions Costs", None, None, None, None, None, None, 0, 0, 0, 0, 0, 0, None, None, None, None, None])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_brightpay_csv(kind: str) -> bytes:
    if kind == "payroll_summary":
        text = (
            "Name,Surname,Gross pay,Taxable gross,Tax,NIC-able gross,Employee NICs,"
            "Student + Postgrad Loan deduction,Net pay,Take-home pay,Employer NICs,Employer pension,Cost to employer\n"
            "Month 1 (Ending 30 April 2025)\n"
            "Jamie,Doe,1200.00,1200.00,50.00,1200.00,25.00,0.00,1084.84,1084.84,40.16,0.00,1240.16\n"
            "TOTAL,,1200.00,1200.00,50.00,1200.00,25.00,0.00,1084.84,1084.84,40.16,0.00,1240.16\n"
        )
    elif kind == "p32":
        text = (
            "Tax period ending,Gross tax,Tax refund received,CIS deductions suffered,Student loan,Postgraduate loan,"
            "Net tax,Gross NICs,SMP recovered,NIC compensation on SMP,SPP recovered,NIC compensation on SPP,"
            "ShPP recovered,NIC compensation on ShPP,SAP recovered,NIC compensation on SAP,SPBP recovered,"
            "NIC compensation on SPBP,SNCP recovered,NIC compensation on SNCP,Employment allowance claim,"
            "Apprenticeship Levy,Total deductions from NICs,Net NICs,Amount due\n"
            "Tax Months 1 to 1 (Summary)\n"
            "05/05/2025,50.00,0.00,0.00,0.00,0.00,50.00,75.00,0.00,0.00,0.00,0.00,0.00,0.00,0.00,0.00,0.00,0.00,0.00,0.00,25.00,0.00,25.00,50.00,449.52\n"
        )
    else:
        text = (
            "Name,Surname,Employee pensionable gross,Employee pension,Employee AVCs,Employer pensionable gross,"
            "Employer pension,Employer AVCs,Employee + employer pension\n"
            "Month 1 (Ending 30 April 2025)\n"
            "Jamie,Doe,1200.00,105.60,0.00,1200.00,40.00,0.00,145.60\n"
            "TOTAL,,1200.00,105.60,0.00,1200.00,40.00,0.00,145.60\n"
        )
    return text.encode()


def test_paye_reconciliation_end_to_end_through_http_and_into_the_workbook(http_client):
    """Full PAYE Reconciliation workspace flow over real HTTP requests: a
    Xero-native General Ledger upload (the job's regular Nominal Activity
    section - no separate GL upload for this workspace), three BrightPay
    uploads (auto-detected from their own column layout, no mapping
    step), settings, the standalone Run button, and finally that the
    same three results land in the generated workbook's own tabs."""
    c = http_client
    practice_id = signup(c, admin_email="paye-recon@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "PAYE Recon Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-04-01", "current_period_end": "2026-03-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    gl_bytes = _make_payroll_gl_workbook()
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "nominal_activity"},
        files={"files": ("gl.xlsx", gl_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303  # Xero-native Account Transactions auto-confirms straight through

    for kind, filename in [("payroll_summary", "payroll.csv"), ("p32", "p32.csv"), ("pensions", "pensions.csv")]:
        resp = c.post(
            f"/jobs/{job_id}/uploads",
            files={"files": (filename, _make_brightpay_csv(kind), "text/csv")},
            follow_redirects=False,
        )
        assert resp.status_code == 303  # BrightPay native detection auto-confirms too, no type_hint needed

    from app import storage
    job = storage.get_job(job_id)
    assert len(job["uploads"]) == 4
    by_type = {}
    for u in job["uploads"].values():
        by_type.setdefault(u["report_type"], []).append(u)
    assert len(by_type["nominal_activity"]) == 1
    assert len(by_type["paye_summary"]) == 1
    assert len(by_type["paye_p32"]) == 1
    assert len(by_type["paye_pensions"]) == 1
    assert all(u["confirmed"] for u in job["uploads"].values())

    resp = c.post(f"/jobs/{job_id}/paye-recon-settings", data={"paye_recon_tolerance": "0.0", "paye_recon_date_window_days": "60"}, follow_redirects=False)
    assert resp.status_code == 303

    resp = c.post(f"/jobs/{job_id}/paye-recon/run", follow_redirects=False)
    assert resp.status_code == 303

    job = storage.get_job(job_id)
    results = {r["name"]: r for r in job["paye_recon_results"]}
    assert set(results) == {"PAYE Recon - Net Pay by Employee", "PAYE Recon - HMRC PAYE & NI", "PAYE Recon - Pension Contributions"}
    assert results["PAYE Recon - Net Pay by Employee"]["status"] == "ok"
    assert results["PAYE Recon - HMRC PAYE & NI"]["status"] == "ok"
    assert results["PAYE Recon - Pension Contributions"]["status"] == "ok"

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert "PAYE Reconciliation" in resp.text

    resp = c.post(f"/jobs/{job_id}/generate", follow_redirects=False)
    assert resp.status_code == 303

    job = storage.get_job(job_id)
    summary_by_name = {s["name"]: s for s in job["summary"]}
    assert summary_by_name["PAYE Recon - Net Pay by Employee"]["status"] == "ok"
    assert summary_by_name["PAYE Recon - HMRC PAYE & NI"]["status"] == "ok"
    assert summary_by_name["PAYE Recon - Pension Contributions"]["status"] == "ok"

    import openpyxl as _openpyxl
    resp = c.get(f"/jobs/{job_id}/download")
    assert resp.status_code == 200
    wb = _openpyxl.load_workbook(io.BytesIO(resp.content))
    assert any("PAYE Recon - Net Pay" in name for name in wb.sheetnames)
    assert any("PAYE Recon - HMRC" in name for name in wb.sheetnames)
    assert any("PAYE Recon - Pension" in name for name in wb.sheetnames)


def _control_accounts_nominal_workbook() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Date", "Account Code", "Account Name", "Reference", "Description", "Contact", "Source Type", "Debit", "Credit"])
    ws.append(["2025-06-01", "1100", "DEBTORS CONTROL", "INV-1", "Sale", "Acme Ltd", "Invoice", 5000, 0])
    ws.append(["2025-06-15", "2100", "CREDITORS CONTROL", "BILL-1", "Purchase", "Gamma Supplies", "Bill", 0, 3000])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _aged_creditors_workbook() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Supplier", "Current", "1-30 days", "31-60 days", "61-90 days", "90 days plus", "Total"])
    ws.append(["Gamma Supplies", 3000, 0, 0, 0, 0, 3000])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _upload_control_accounts_fixture(c: TestClient, job_id: str) -> None:
    for section_report_type, filename, content in [
        ("trial_balance", "tb.xlsx", control_accounts_tb_workbook()),
        ("nominal_activity", "gl.xlsx", _control_accounts_nominal_workbook()),
        ("aged_debtors", "aged_debtors.xlsx", aged_debtors_workbook()),
        ("aged_creditors", "aged_creditors.xlsx", _aged_creditors_workbook()),
    ]:
        resp = c.post(
            f"/jobs/{job_id}/uploads", data={"section_report_type": section_report_type},
            files={"files": (filename, content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            follow_redirects=False,
        )
        assert resp.status_code == 303
    confirm_all_pending_uploads(c, job_id)


def test_control_accounts_standalone_run_through_http(http_client):
    """Control Accounts as its own standalone, run-on-its-own section
    (same "test one section before the full pipeline" treatment as VAT/
    PAYE Reconciliation) - reuses the job's existing Trial Balance/
    Nominal Activity/Aged Debtors/Aged Creditors uploads rather than
    needing any of its own, runs independently via its own button, and
    the results land under job["control_accounts_results"] in the same
    generic {name/status/message/detail/extra_detail/matched_detail}
    shape every other standalone section uses."""
    c = http_client
    practice_id = signup(c, admin_email="control-accounts@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Control Accounts Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    _upload_control_accounts_fixture(c, job_id)

    resp = c.post(f"/jobs/{job_id}/control-accounts/run", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/jobs/{job_id}#control-accounts"

    from app import storage
    job = storage.get_job(job_id)
    results = job["control_accounts_results"]
    assert results, "expected at least one control account result"
    names = {r["name"] for r in results}
    assert any("DEBTORS CONTROL" in n for n in names)
    assert any("CREDITORS CONTROL" in n for n in names)
    assert any("wrong control account" in n.lower() for n in names)  # suggest_control_account_miscoding's check
    debtors_result = next(r for r in results if "DEBTORS CONTROL" in r["name"])
    assert debtors_result["status"] in ("ok", "review")
    assert debtors_result["detail"]  # the b/fwd + movement + c/fwd schedule

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert "Control Accounts" in resp.text
    assert "DEBTORS CONTROL" in resp.text


def _far_tb_workbook() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Account Code", "Account Name", "Account Type", "Debit", "Credit"])
    ws.append(["3000", "Motor Vehicles Cost", "Fixed Asset", 18000, 0])
    ws.append(["3050", "Motor Vehicles Depreciation", "Fixed Asset", 0, 10195.31])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _far_tb_comparative_workbook() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Account Code", "Account Name", "Account Type", "Debit", "Credit"])
    ws.append(["3000", "Motor Vehicles Cost", "Fixed Asset", 12000, 0])
    ws.append(["3050", "Motor Vehicles Depreciation", "Fixed Asset", 0, 7000])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _far_nominal_workbook() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Date", "Account Code", "Account Name", "Reference", "Description", "Contact", "Source Type", "Debit", "Credit"])
    ws.append(["2025-06-01", "3000", "Motor Vehicles Cost", "INV-9", "New van purchase", "Van Dealer Ltd", "Bill", 6000, 0])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _far_register_workbook() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Asset ID", "Description", "Category", "Date Acquired", "Cost", "Depreciation Method", "Depreciation Rate", "Accumulated Depreciation Brought Forward", "Disposed?"])
    ws.append(["FA-001", "Ford Transit van", "Motor Vehicles", "15/03/2022", 12000, "Reducing Balance", 25, 7000, "No"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _upload_and_confirm_with_period(c: TestClient, job_id: str, section_report_type: str, filename: str, content: bytes, period: str) -> None:
    """Same upload + mapping-confirm flow as confirm_all_pending_uploads,
    but forces `period` explicitly rather than trusting the auto-detect
    guess - needed here because guess_period's "closest period end wins"
    date heuristic (see document_detection.guess_period) can pick the
    wrong side for a fixture with only one or two GL rows nowhere near
    either period end; a real full-year GL export doesn't have this
    problem, but a minimal test fixture does."""
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": section_report_type},
        files={"files": (filename, content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    from app import storage
    job = storage.get_job(job_id)
    upload = next(u for u in job["uploads"].values() if not u["confirmed"])
    confirm_data = {"action": "confirm", "period": period}
    confirm_data.update({f"col__{col}": field for col, field in (upload["mapping"] or {}).items() if field})
    resp = c.post(f"/jobs/{job_id}/uploads/{upload['id']}/mapping", data=confirm_data, follow_redirects=False)
    assert resp.status_code == 303


def _upload_far_fixture(c: TestClient, job_id: str) -> None:
    _upload_and_confirm_with_period(c, job_id, "trial_balance", "tb.xlsx", _far_tb_workbook(), "current")
    _upload_and_confirm_with_period(c, job_id, "trial_balance", "tb_comparative.xlsx", _far_tb_comparative_workbook(), "comparative")
    _upload_and_confirm_with_period(c, job_id, "nominal_activity", "gl.xlsx", _far_nominal_workbook(), "current")
    _upload_and_confirm_with_period(c, job_id, "fixed_asset_register", "far.xlsx", _far_register_workbook(), "comparative")


def test_fixed_asset_register_standalone_run_through_http(http_client):
    """Fixed Asset Register as its own standalone section, same treatment
    as Control Accounts/Debtors & Creditors above: the category-level
    rollforward and capex-miscoding scan need only Trial Balance/Nominal
    Activity; the asset-level detail additionally uses a prior-year Fixed
    Asset Register upload and comes back as an AssetRegisterResult, which
    has no `name` of its own and four data tables rather than the generic
    three - see _asset_register_result_to_dict for how that's mapped onto
    the shared results shape."""
    c = http_client
    practice_id = signup(c, admin_email="fixed-asset-register@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "FAR Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
        "comparative_period_start": "2024-01-01", "comparative_period_end": "2024-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    _upload_far_fixture(c, job_id)

    resp = c.post(f"/jobs/{job_id}/fixed-asset-register/run", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/jobs/{job_id}#fixed-asset-register"

    from app import storage
    job = storage.get_job(job_id)
    results = {r["name"]: r for r in job["fixed_asset_register_results"]}
    assert "Fixed asset register (category summary)" in results
    assert "Fixed asset register (asset detail)" in results
    assert any("capital expenditure" in n.lower() for n in results)

    category_result = results["Fixed asset register (category summary)"]
    assert category_result["status"] in ("ok", "review")
    assert category_result["detail"]  # per-category cost/depreciation/NBV rollforward
    assert category_result["extra_detail"]  # additions posted during the year

    register_result = results["Fixed asset register (asset detail)"]
    assert register_result["status"] in ("ok", "review")
    assert register_result["detail"]  # the rolled-forward per-asset schedule
    assert register_result["extra_detail"]  # new additions found in nominal activity, not yet in the register
    assert register_result["extra_detail"][0]["Account"] == "Motor Vehicles Cost"

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert "Fixed Asset Register" in resp.text
    assert "Ford Transit van" in resp.text


def _bank_statement_workbook() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Account", "Statement Date", "Closing Balance"])
    ws.append(["BANK CURRENT ACCOUNT", "2025-12-31", 5000])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _bank_recon_tb_workbook() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Account Code", "Account Name", "Account Type", "Debit", "Credit"])
    ws.append(["1200", "BANK CURRENT ACCOUNT", "Bank", 5000, 0])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_bank_reconciliation_standalone_run_through_http(http_client):
    """Bank Reconciliation as its own standalone section, same treatment
    as Control Accounts/Debtors & Creditors/Fixed Asset Register above -
    the simplest of the four (a single ReconResult, no separate upload of
    its own beyond the Bank Closing Statement and Trial Balance already
    used elsewhere), the last section built for this "every check open
    and testable on its own" phase (see recon.bank_reconciliation)."""
    c = http_client
    practice_id = signup(c, admin_email="bank-recon@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Bank Recon Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    for section_report_type, filename, content in [
        ("bank_statement", "bank.xlsx", _bank_statement_workbook()),
        ("trial_balance", "tb.xlsx", _bank_recon_tb_workbook()),
    ]:
        resp = c.post(
            f"/jobs/{job_id}/uploads", data={"section_report_type": section_report_type},
            files={"files": (filename, content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            follow_redirects=False,
        )
        assert resp.status_code == 303
    confirm_all_pending_uploads(c, job_id)

    resp = c.post(f"/jobs/{job_id}/bank-recon/run", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/jobs/{job_id}#bank-recon"

    from app import storage
    job = storage.get_job(job_id)
    results = job["bank_recon_results"]
    assert len(results) == 1
    result = results[0]
    assert result["name"] == "Bank reconciliation"
    assert result["status"] == "ok"  # statement (5000) ties exactly to the TB bank balance (5000)
    assert result["detail"][0]["Bank account"] == "BANK CURRENT ACCOUNT"

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert "Bank Reconciliation" in resp.text
    assert "BANK CURRENT ACCOUNT" in resp.text


def test_debtors_creditors_standalone_run_through_http(http_client):
    """Debtors & Creditors as its own standalone section, same treatment
    as Control Accounts above - the aged listing vs Trial Balance control
    account check, with the full customer/supplier-wise listing attached
    (see recon.debtors_creditors_control_recon), independent of Control
    Accounts, VAT/PAYE Reconciliation, and the full Generate pipeline."""
    c = http_client
    practice_id = signup(c, admin_email="debtors-creditors@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Debtors Creditors Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    _upload_control_accounts_fixture(c, job_id)

    resp = c.post(f"/jobs/{job_id}/debtors-creditors/run", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/jobs/{job_id}#debtors-creditors"

    from app import storage
    job = storage.get_job(job_id)
    results = {r["name"]: r for r in job["debtors_creditors_results"]}
    assert set(results) == {"Debtors control account reconciliation", "Creditors control account reconciliation"}
    # aged debtors total (5000) ties exactly to the TB Debtors Control debit balance (5000)
    assert results["Debtors control account reconciliation"]["status"] == "ok"
    assert results["Creditors control account reconciliation"]["status"] == "ok"
    debtors_listing = results["Debtors control account reconciliation"]["extra_detail"]
    assert debtors_listing and debtors_listing[0]["Customer"] == "Acme Ltd"

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert "Debtors &amp; Creditors" in resp.text or "Debtors & Creditors" in resp.text
    assert "Acme Ltd" in resp.text
