"""Deleting jobs, clients and practices removes what belongs to them and nothing else."""
from tests.helpers import requires_database
from tests.web.helpers import make_template_bytes, signup

pytestmark = requires_database


# --- delete a job / switch a client's template --------------------------
# Neither existed before this was added - a client's job was permanent
# once created, and its template could only be set at client-creation
# time. Added per a real user report: after a bug fix landed, an
# already-generated job for a real client still showed the old (buggy)
# output, because there was no way to discard it and start over - and no
# way to move that client off a bespoke template onto the system's own
# default layout without recreating the client from scratch.

def test_delete_job_removes_job_and_its_files_but_not_the_client(http_client):
    c = http_client
    practice_id = signup(c, admin_email="deletejob@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Delete Job Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    resp = c.post(
        f"/jobs/{job_id}/uploads",
        files=[("files", ("tb.xlsx", make_template_bytes(), xlsx_type))],
        follow_redirects=False,
    )
    assert resp.status_code == 303

    from app import storage
    job = storage.get_job(job_id)
    assert len(job["uploads"]) == 1
    file_id = next(iter(job["uploads"].values()))["file_id"]
    assert storage.load_file(file_id) is not None

    resp = c.post(f"/jobs/{job_id}/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/clients/{client_id}"

    assert storage.get_job(job_id) is None
    assert storage.load_file(file_id) is None  # the upload's own file row is gone too
    assert storage.get_client(client_id) is not None  # the client itself is untouched
    assert c.get(f"/clients/{client_id}").status_code == 200


def test_delete_client_removes_jobs_uploads_and_mapping_but_not_other_clients(http_client):
    c = http_client
    practice_id = signup(c, admin_email="deleteclient@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Doomed Client"}, follow_redirects=False)
    doomed_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Survivor Client"}, follow_redirects=False)
    survivor_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(f"/clients/{doomed_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    resp = c.post(
        f"/jobs/{job_id}/uploads",
        files=[("files", ("tb.xlsx", make_template_bytes(), xlsx_type))],
        follow_redirects=False,
    )
    assert resp.status_code == 303

    from app import storage
    job = storage.get_job(job_id)
    file_id = next(iter(job["uploads"].values()))["file_id"]
    storage.save_mapping_profile(doomed_id, "trial_balance", "generic", {"Code": "Account Code"})
    assert storage.load_mapping_profile(doomed_id, "trial_balance", "generic") is not None

    resp = c.post(f"/clients/{doomed_id}/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/practices/{practice_id}/clients"

    assert storage.get_client(doomed_id) is None
    assert storage.get_job(job_id) is None
    assert storage.load_file(file_id) is None
    assert storage.load_mapping_profile(doomed_id, "trial_balance", "generic") is None
    assert storage.get_client(survivor_id) is not None  # sibling client untouched
    assert c.get(f"/practices/{practice_id}/clients").status_code == 200


def test_delete_practice_removes_clients_templates_and_users_and_logs_out(http_client):
    c = http_client
    practice_id = signup(c, admin_email="deletepractice@acme.test", admin_password="partner-pass")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Only Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(
        f"/practices/{practice_id}/templates",
        data={"name": "House Template"},
        files={"file": ("template.xlsx", make_template_bytes(),
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    from app import storage
    template = storage.list_templates(practice_id)[0]
    template_file_id = template["file_id"]
    partner_user = storage.get_user_by_email("deletepractice@acme.test")

    resp = c.post(f"/practices/{practice_id}/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/practices"
    assert "Max-Age=0" in resp.headers.get("set-cookie", "")  # session cookie cleared

    assert storage.get_practice(practice_id) is None
    assert storage.get_client(client_id) is None
    assert storage.list_templates(practice_id) == []
    assert storage.load_file(template_file_id) is None
    assert storage.get_user(partner_user["id"]) is None

    # the session cookie no longer resolves to anyone - bounced to login
    resp = c.get(f"/practices/{practice_id}", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login")
