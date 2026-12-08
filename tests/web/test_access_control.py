"""Who may see and do what: roles, client grants, cross-practice isolation and permission-denied cases."""
from fastapi.testclient import TestClient

from tests.helpers import requires_database
from tests.web.helpers import signup

pytestmark = requires_database


def _activate_user(c: TestClient, email: str, password: str) -> None:
    """Completes the invite-based user setup a partner's "Add a user" kicks
    off (see create_user in web/routers/users.py): looks up the pending setup token
    directly through storage - equivalent to the new user clicking the
    emailed link - and submits the password they're choosing."""
    from app import storage
    new_user = storage.get_user_by_email(email)
    setups = storage.db.list_entities("user_setup", parent_id=new_user["id"])
    resp = c.post("/set-password", data={"token": setups[0]["id"], "password": password}, follow_redirects=False)
    assert resp.status_code == 303


def test_preparer_scoped_to_granted_clients_only(http_client):
    """The core RBAC guarantee: a preparer can see/act on a client they've
    been granted access to, and gets a 403 - not the client's data - for
    one they haven't, even though both clients are in the same practice."""
    c = http_client
    practice_id = signup(c, admin_email="partner@acme.test")

    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Client A"}, follow_redirects=False)
    client_a_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Client B"}, follow_redirects=False)
    client_b_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(f"/practices/{practice_id}/users", data={
        "name": "Prep One", "email": "prep@acme.test", "role": "preparer",
    }, follow_redirects=False)
    assert resp.status_code == 303
    _activate_user(c, "prep@acme.test", "prepper-pass")

    from app import storage
    prep_user = storage.get_user_by_email("prep@acme.test")
    resp = c.post(
        f"/practices/{practice_id}/users/{prep_user['id']}/client-access",
        data={"client_ids": [client_a_id]}, follow_redirects=False,
    )
    assert resp.status_code == 303

    # log out the partner, log in as the preparer
    c.post("/logout")
    resp = c.post("/login", data={"email": "prep@acme.test", "password": "prepper-pass"}, follow_redirects=False)
    assert resp.status_code == 303

    assert c.get(f"/clients/{client_a_id}").status_code == 200
    resp = c.get(f"/clients/{client_b_id}", follow_redirects=False)
    assert resp.status_code == 403

    # preparer's client list only shows the granted client
    resp = c.get(f"/practices/{practice_id}/clients")
    assert "Client A" in resp.text
    assert "Client B" not in resp.text

    # preparer role restrictions: no creating clients, no managing users/templates
    assert c.post(f"/practices/{practice_id}/clients", data={"name": "Client C"}, follow_redirects=False).status_code == 403
    assert c.get(f"/practices/{practice_id}/users", follow_redirects=False).status_code == 403
    assert c.post(f"/practices/{practice_id}/templates", data={"name": "X"}, follow_redirects=False).status_code == 403


def test_manager_sees_all_clients_but_cannot_manage_users(http_client):
    c = http_client
    practice_id = signup(c, admin_email="partner2@acme.test")
    c.post(f"/practices/{practice_id}/clients", data={"name": "Only Client"}, follow_redirects=False)

    c.post(f"/practices/{practice_id}/users", data={
        "name": "Mgr One", "email": "mgr@acme.test", "role": "manager",
    }, follow_redirects=False)
    _activate_user(c, "mgr@acme.test", "manager-pass")

    c.post("/logout")
    c.post("/login", data={"email": "mgr@acme.test", "password": "manager-pass"}, follow_redirects=False)

    resp = c.get(f"/practices/{practice_id}/clients")
    assert "Only Client" in resp.text  # managers see every client, no grant needed

    assert c.get(f"/practices/{practice_id}/users", follow_redirects=False).status_code == 403


def test_cross_practice_access_denied(http_client):
    """A user from one practice can't reach another practice's pages, even
    though both exist in the same database."""
    c = http_client
    practice_a_id = signup(c, admin_email="a@firm-a.test")

    from app import storage
    from app.main import app as fastapi_app
    other = TestClient(fastapi_app)
    invite_b = storage.create_invite("b@firm-b.test")
    resp = other.post("/practices", data={
        "invite_token": invite_b["id"],
        "practice_name": "Firm B", "admin_name": "B Partner",
        "admin_email": "b@firm-b.test", "admin_password": "firm-b-password",
    }, follow_redirects=False)
    assert resp.status_code == 303

    resp = other.get(f"/practices/{practice_a_id}", follow_redirects=False)
    assert resp.status_code == 404


def test_delete_job_denied_for_preparer(http_client):
    c = http_client
    practice_id = signup(c, admin_email="deletejob-rbac@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "RBAC Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(f"/practices/{practice_id}/users", data={
        "name": "Prep Two", "email": "prep2@acme.test", "role": "preparer",
    }, follow_redirects=False)
    assert resp.status_code == 303
    _activate_user(c, "prep2@acme.test", "prepper-pass")
    from app import storage
    prep_user = storage.get_user_by_email("prep2@acme.test")
    c.post(f"/practices/{practice_id}/users/{prep_user['id']}/client-access", data={"client_ids": [client_id]}, follow_redirects=False)

    c.post("/logout")
    c.post("/login", data={"email": "prep2@acme.test", "password": "prepper-pass"}, follow_redirects=False)

    assert c.post(f"/jobs/{job_id}/delete", follow_redirects=False).status_code == 403
    assert storage.get_job(job_id) is not None  # nothing was deleted


def test_delete_client_denied_for_preparer(http_client):
    c = http_client
    practice_id = signup(c, admin_email="deleteclient-rbac@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "RBAC Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(f"/practices/{practice_id}/users", data={
        "name": "Prep Three", "email": "prep3@acme.test", "role": "preparer",
    }, follow_redirects=False)
    assert resp.status_code == 303
    _activate_user(c, "prep3@acme.test", "prepper-pass")
    from app import storage
    prep_user = storage.get_user_by_email("prep3@acme.test")
    c.post(f"/practices/{practice_id}/users/{prep_user['id']}/client-access", data={"client_ids": [client_id]}, follow_redirects=False)

    c.post("/logout")
    c.post("/login", data={"email": "prep3@acme.test", "password": "prepper-pass"}, follow_redirects=False)

    assert c.post(f"/clients/{client_id}/delete", follow_redirects=False).status_code == 403
    assert storage.get_client(client_id) is not None  # nothing was deleted


def test_delete_practice_denied_for_manager(http_client):
    c = http_client
    practice_id = signup(c, admin_email="deletepractice-rbac@acme.test")

    resp = c.post(f"/practices/{practice_id}/users", data={
        "name": "Manager One", "email": "manager1@acme.test", "role": "manager",
    }, follow_redirects=False)
    assert resp.status_code == 303
    _activate_user(c, "manager1@acme.test", "manager-pass")

    c.post("/logout")
    c.post("/login", data={"email": "manager1@acme.test", "password": "manager-pass"}, follow_redirects=False)

    assert c.post(f"/practices/{practice_id}/delete", follow_redirects=False).status_code == 403
    from app import storage
    assert storage.get_practice(practice_id) is not None  # nothing was deleted
