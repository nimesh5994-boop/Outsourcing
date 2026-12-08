"""The admin-secret endpoints: invites and manually creating a user."""
from fastapi.testclient import TestClient

from tests.helpers import requires_database
from tests.web.helpers import signup

pytestmark = requires_database


# ---------- admin invite management ----------

def test_admin_invites_404s_without_the_correct_secret(http_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "correct-horse-battery-staple")
    c = http_client
    assert c.get("/admin/invites").status_code == 404
    assert c.get("/admin/invites?secret=wrong").status_code == 404
    assert c.get("/admin/invites?secret=correct-horse-battery-staple").status_code == 200


def test_admin_invites_locked_out_entirely_when_admin_secret_unset(http_client, monkeypatch):
    monkeypatch.delenv("ADMIN_SECRET", raising=False)
    c = http_client
    assert c.get("/admin/invites?secret=anything").status_code == 404


def test_admin_create_user_provisions_a_working_login_with_no_email_involved(http_client, monkeypatch):
    """Covers the ops escape hatch for a person with no real mailbox: the
    account is created active (no pending setup token) and logs in with
    the exact password given, with no email ever sent."""
    from app import storage
    from app.integrations import mailer
    monkeypatch.setenv("ADMIN_SECRET", "s3cret")
    sent = []
    monkeypatch.setattr(mailer, "send_new_user_email", lambda *a: sent.append(a) or True)

    practice_id = signup(http_client, admin_email="backend-ops@acme.test")

    resp = http_client.post("/admin/create-user", data={
        "secret": "s3cret", "practice_id": practice_id,
        "name": "No Mailbox User", "email": "no-mailbox@acme.test",
        "password": "backend-set-pw", "role": "manager",
    })
    assert resp.status_code == 200
    assert sent == []  # no email ever attempted

    new_user = storage.get_user_by_email("no-mailbox@acme.test")
    assert new_user["role"] == "manager"
    assert storage.user_setup_pending(new_user["id"]) is False  # active immediately

    fresh_client = TestClient(http_client.app)
    login = fresh_client.post(
        "/login", data={"email": "no-mailbox@acme.test", "password": "backend-set-pw"}, follow_redirects=False,
    )
    assert login.status_code == 303


def test_admin_create_user_requires_the_correct_secret(http_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "s3cret")
    practice_id = signup(http_client, admin_email="backend-ops2@acme.test")

    resp = http_client.post("/admin/create-user", data={
        "secret": "wrong", "practice_id": practice_id,
        "name": "Nope", "email": "nope@acme.test", "password": "irrelevant-pw", "role": "manager",
    })
    assert resp.status_code == 404

    from app import storage
    assert storage.get_user_by_email("nope@acme.test") is None


def test_admin_create_user_rejects_an_already_registered_email(http_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "s3cret")
    practice_id = signup(http_client, admin_email="dup-target@acme.test")

    resp = http_client.post("/admin/create-user", data={
        "secret": "s3cret", "practice_id": practice_id,
        "name": "Duplicate", "email": "dup-target@acme.test", "password": "irrelevant-pw", "role": "manager",
    })
    assert resp.status_code == 400


def test_admin_create_invite_emails_the_link_and_lists_it(http_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "s3cret")
    sent = {}

    def _fake_send(to_email, invite_link):
        sent["to_email"] = to_email
        sent["invite_link"] = invite_link
        return True

    from app.integrations import mailer
    monkeypatch.setattr(mailer, "send_invite_email", _fake_send)

    c = http_client
    resp = c.post("/admin/invites", data={"secret": "s3cret", "email": "New.Firm@example.com"}, follow_redirects=False)
    assert resp.status_code == 303
    assert "sent=1" in resp.headers["location"]

    assert sent["to_email"] == "new.firm@example.com"  # normalised lowercase, same as create_invite
    assert "/practices?invite=" in sent["invite_link"]

    listing = c.get("/admin/invites?secret=s3cret")
    assert "new.firm@example.com" in listing.text
    assert "pending" in listing.text


def test_admin_create_invite_reports_when_email_delivery_fails(http_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "s3cret")
    from app.integrations import mailer
    monkeypatch.setattr(mailer, "send_invite_email", lambda to_email, invite_link: False)

    c = http_client
    resp = c.post("/admin/invites", data={"secret": "s3cret", "email": "manual@example.com"}, follow_redirects=False)
    assert "sent=0" in resp.headers["location"]

    banner = c.get(resp.headers["location"])
    assert "couldn&#39;t be sent" in banner.text or "couldn't be sent" in banner.text


def test_admin_revoke_invite_prevents_it_being_used(http_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "s3cret")
    c = http_client
    from app import storage
    invite = storage.create_invite("revoked@acme.test")

    resp = c.post(f"/admin/invites/{invite['id']}/revoke", data={"secret": "s3cret"}, follow_redirects=False)
    assert resp.status_code == 303
    assert storage.get_invite(invite["id"]) is None

    resp = c.post("/practices", data={
        "invite_token": invite["id"],
        "practice_name": "Revoked Ltd", "admin_name": "Someone",
        "admin_email": "revoked@acme.test", "admin_password": "hunter2hunter",
    }, follow_redirects=False)
    assert resp.status_code == 400
    assert storage.get_user_by_email("revoked@acme.test") is None


def test_admin_revoke_invite_requires_correct_secret(http_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "s3cret")
    c = http_client
    from app import storage
    invite = storage.create_invite("keepme@acme.test")

    resp = c.post(f"/admin/invites/{invite['id']}/revoke", data={"secret": "wrong"}, follow_redirects=False)
    assert resp.status_code == 404
    assert storage.get_invite(invite["id"]) is not None
