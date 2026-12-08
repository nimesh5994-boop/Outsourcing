"""Helpers shared by the web tests: signing a practice up, activating a user and building small sample files."""
import io

from fastapi.testclient import TestClient


def signup(c: TestClient, practice_name="Acme & Co", admin_name="Alex Partner",
            admin_email="alex@acme.test", admin_password="hunter2hunter") -> str:
    """Creates a practice + its first (partner) user and logs the client in
    via the session cookie, exactly as a real signup would. Signup is
    invite-only, so this issues its own invite directly through storage
    rather than through the admin-only HTTP route - equivalent to an admin
    having already emailed one out. Returns the new practice_id."""
    from app import storage
    invite = storage.create_invite(admin_email)
    resp = c.post(
        "/practices",
        data={
            "invite_token": invite["id"],
            "practice_name": practice_name, "admin_name": admin_name,
            "admin_email": admin_email, "admin_password": admin_password,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    return resp.headers["location"].rsplit("/", 1)[-1]


def make_template_bytes() -> bytes:
    import io

    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Cover Page"
    ws["A1"] = "FIRM TEMPLATE COVER"
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def confirm_all_pending_uploads(c: TestClient, job_id: str) -> None:
    """Walks every unconfirmed upload's mapping-confirm page and resubmits
    its auto-suggested mapping (real column headers here match the alias
    dictionaries, so nothing needs a manual override) - same pattern as
    the other tests that need a confirmed upload before generating."""
    from app import storage as storage_module

    while True:
        job = storage_module.get_job(job_id)
        pending = next((u for u in job["uploads"].values() if not u["confirmed"]), None)
        if not pending:
            return
        confirm_data = {"action": "confirm"}
        confirm_data.update({f"col__{col}": field for col, field in (pending["mapping"] or {}).items() if field})
        resp = c.post(f"/jobs/{job_id}/uploads/{pending['id']}/mapping", data=confirm_data, follow_redirects=False)
        assert resp.status_code == 303


def control_accounts_tb_workbook() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Account Code", "Account Name", "Account Type", "Debit", "Credit"])
    ws.append(["1100", "DEBTORS CONTROL", "Current Asset", 5000, 0])
    ws.append(["2100", "CREDITORS CONTROL", "Current Liability", 0, 3000])
    ws.append(["1200", "BANK", "Bank", 0, 2000])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def aged_debtors_workbook() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Customer", "Current", "1-30 days", "31-60 days", "61-90 days", "90 days plus", "Total"])
    ws.append(["Acme Ltd", 5000, 0, 0, 0, 0, 5000])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
