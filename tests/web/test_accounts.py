"""Signing in, signing up with an invite, and the password reset and set-password flows."""
from fastapi.testclient import TestClient

from tests.helpers import requires_database
from tests.web.helpers import signup

pytestmark = requires_database


def test_unauthenticated_request_redirects_to_login(http_client):
    c = http_client
    resp = c.get("/practices/practice_doesnotmatter", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login")


def test_wrong_password_rejected(http_client):
    c = http_client
    signup(c, admin_email="owner@acme.test", admin_password="correct-horse-battery")
    resp = c.post("/login", data={"email": "owner@acme.test", "password": "wrong"}, follow_redirects=False)
    assert resp.status_code == 400
    assert "Invalid email or password" in resp.text


# ---------- invite-only signup ----------

def test_signup_rejected_without_an_invite_token(http_client):
    c = http_client
    resp = c.post("/practices", data={
        "invite_token": "not-a-real-token",
        "practice_name": "No Invite Ltd", "admin_name": "Nobody",
        "admin_email": "noinvite@acme.test", "admin_password": "hunter2hunter",
    }, follow_redirects=False)
    assert resp.status_code == 400
    from app import storage
    assert storage.get_user_by_email("noinvite@acme.test") is None


def test_signup_rejected_when_email_does_not_match_the_invite(http_client):
    c = http_client
    from app import storage
    invite = storage.create_invite("invited@acme.test")
    resp = c.post("/practices", data={
        "invite_token": invite["id"],
        "practice_name": "Wrong Email Ltd", "admin_name": "Someone Else",
        "admin_email": "someone-else@acme.test", "admin_password": "hunter2hunter",
    }, follow_redirects=False)
    assert resp.status_code == 400
    assert storage.get_user_by_email("someone-else@acme.test") is None
    assert storage.get_invite(invite["id"])["used"] is False


def test_signup_invite_is_single_use(http_client):
    c = http_client
    from app import storage
    invite = storage.create_invite("reused@acme.test")
    resp = c.post("/practices", data={
        "invite_token": invite["id"],
        "practice_name": "First Use Ltd", "admin_name": "First User",
        "admin_email": "reused@acme.test", "admin_password": "hunter2hunter",
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert storage.get_invite(invite["id"])["used"] is True

    c.post("/logout")
    resp = c.post("/practices", data={
        "invite_token": invite["id"],
        "practice_name": "Second Use Ltd", "admin_name": "Second User",
        "admin_email": "reused2@acme.test", "admin_password": "hunter2hunter",
    }, follow_redirects=False)
    assert resp.status_code == 400
    assert storage.get_user_by_email("reused2@acme.test") is None


def test_signup_succeeds_with_a_valid_matching_invite(http_client):
    """Full happy path, independent of the signup test helper (which
    exercises the same code but is trusted plumbing for every other test
    in this file) - confirms /practices actually renders the create-
    practice form when a valid invite is in the URL, and that submitting
    it logs the new partner straight in."""
    c = http_client
    from app import storage
    invite = storage.create_invite("realpath@acme.test")

    resp = c.get(f"/practices?invite={invite['id']}")
    assert resp.status_code == 200
    assert "Create practice" in resp.text

    resp = c.post("/practices", data={
        "invite_token": invite["id"],
        "practice_name": "Real Path Ltd", "admin_name": "Real User",
        "admin_email": "realpath@acme.test", "admin_password": "hunter2hunter",
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert "session" in resp.cookies


def test_practices_page_hides_signup_form_without_a_valid_invite(http_client):
    c = http_client
    resp = c.get("/practices")
    assert resp.status_code == 200
    assert "Create practice" not in resp.text
    assert "invite-only" in resp.text.lower()


def test_forgot_password_emails_a_reset_link_for_a_known_account(http_client, monkeypatch):
    signup(http_client, admin_email="reset-me@acme.test", admin_password="original-pw")

    sent = {}

    def _fake_send(to_email, reset_link):
        sent["to_email"] = to_email
        sent["reset_link"] = reset_link
        return True

    from app.integrations import mailer
    monkeypatch.setattr(mailer, "send_password_reset_email", _fake_send)

    resp = http_client.post("/forgot-password", data={"email": "Reset-Me@acme.test"}, follow_redirects=False)
    assert resp.status_code == 303
    assert "sent=1" in resp.headers["location"]

    assert sent["to_email"] == "reset-me@acme.test"
    assert "/reset-password?token=" in sent["reset_link"]


def test_forgot_password_gives_the_same_response_for_an_unknown_email(http_client, monkeypatch):
    """No enumeration signal: an email that isn't registered gets the exact
    same redirect as one that is, and nothing gets sent."""
    from app.integrations import mailer
    calls = []
    monkeypatch.setattr(mailer, "send_password_reset_email", lambda *a: calls.append(a) or True)

    resp = http_client.post("/forgot-password", data={"email": "nobody@nowhere.test"}, follow_redirects=False)
    assert resp.status_code == 303
    assert "sent=1" in resp.headers["location"]
    assert calls == []


def test_reset_password_token_lets_the_user_log_in_with_the_new_password(http_client):
    from app import storage
    signup(http_client, admin_email="changer@acme.test", admin_password="original-pw")
    user = storage.get_user_by_email("changer@acme.test")
    reset = storage.create_password_reset(user["id"])

    form_page = http_client.get(f"/reset-password?token={reset['id']}")
    assert form_page.status_code == 200
    assert "New password" in form_page.text

    resp = http_client.post(
        "/reset-password", data={"token": reset["id"], "password": "brand-new-pw"}, follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?reset=1"

    fresh_client = TestClient(http_client.app)
    login = fresh_client.post(
        "/login", data={"email": "changer@acme.test", "password": "brand-new-pw", "next": "/practices"},
        follow_redirects=False,
    )
    assert login.status_code == 303
    old_login = fresh_client.post(
        "/login", data={"email": "changer@acme.test", "password": "original-pw", "next": "/practices"},
        follow_redirects=False,
    )
    assert old_login.status_code == 400


def test_reset_password_token_is_single_use(http_client):
    from app import storage
    signup(http_client, admin_email="onceonly@acme.test", admin_password="original-pw")
    user = storage.get_user_by_email("onceonly@acme.test")
    reset = storage.create_password_reset(user["id"])

    first = http_client.post(
        "/reset-password", data={"token": reset["id"], "password": "first-new-pw"}, follow_redirects=False,
    )
    assert first.status_code == 303

    second = http_client.post(
        "/reset-password", data={"token": reset["id"], "password": "second-new-pw"}, follow_redirects=False,
    )
    assert second.status_code == 400
    assert "invalid or has expired" in second.text


def test_reset_password_rejects_an_expired_token(http_client):
    from app import storage
    signup(http_client, admin_email="expired@acme.test", admin_password="original-pw")
    user = storage.get_user_by_email("expired@acme.test")
    reset = storage.create_password_reset(user["id"])
    reset["created_at"] = "2000-01-01T00:00:00"
    storage.db.put_entity("password_reset", reset["id"], user["id"], reset)

    resp = http_client.post(
        "/reset-password", data={"token": reset["id"], "password": "irrelevant-pw"}, follow_redirects=False,
    )
    assert resp.status_code == 400
    assert "invalid or has expired" in resp.text


def test_reset_password_rejects_an_unknown_token(http_client):
    resp = http_client.get("/reset-password?token=not-a-real-token")
    assert "invalid or has expired" in resp.text

    resp = http_client.post(
        "/reset-password", data={"token": "not-a-real-token", "password": "irrelevant-pw"}, follow_redirects=False,
    )
    assert resp.status_code == 400


def test_adding_a_user_emails_a_setup_link_instead_of_taking_a_password(http_client, monkeypatch):
    from app import storage
    practice_id = signup(http_client, admin_email="inviter@acme.test")

    sent = {}

    def _fake_send(to_email, practice_name, role, setup_link):
        sent["to_email"] = to_email
        sent["practice_name"] = practice_name
        sent["role"] = role
        sent["setup_link"] = setup_link
        return True

    from app.integrations import mailer
    monkeypatch.setattr(mailer, "send_new_user_email", _fake_send)

    resp = http_client.post(f"/practices/{practice_id}/users", data={
        "name": "New Hire", "email": "new.hire@acme.test", "role": "manager",
    }, follow_redirects=False)
    assert resp.status_code == 303

    assert sent["to_email"] == "new.hire@acme.test"
    assert sent["practice_name"] == "Acme & Co"
    assert sent["role"] == "manager"
    assert "/set-password?token=" in sent["setup_link"]

    new_user = storage.get_user_by_email("new.hire@acme.test")
    assert storage.user_setup_pending(new_user["id"]) is True

    # nobody, including the partner who created the account, ever knows the
    # random placeholder password - logging in with the account's own name
    # or email as a "guessed" password must fail
    assert http_client.post(
        "/login", data={"email": "new.hire@acme.test", "password": "New Hire"}, follow_redirects=False,
    ).status_code == 400

    listing = http_client.get(f"/practices/{practice_id}/users")
    assert "invited" in listing.text


def test_set_password_activates_the_account_and_clears_the_pending_badge(http_client):
    from app import storage
    practice_id = signup(http_client, admin_email="inviter2@acme.test")
    http_client.post(f"/practices/{practice_id}/users", data={
        "name": "Activate Me", "email": "activate.me@acme.test", "role": "preparer",
    }, follow_redirects=False)
    new_user = storage.get_user_by_email("activate.me@acme.test")
    setup = storage.db.list_entities("user_setup", parent_id=new_user["id"])[0]

    form_page = http_client.get(f"/set-password?token={setup['id']}")
    assert form_page.status_code == 200
    assert "Set up your password" in form_page.text

    resp = http_client.post(
        "/set-password", data={"token": setup["id"], "password": "chosen-by-them"}, follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?activated=1"

    assert storage.user_setup_pending(new_user["id"]) is False

    fresh_client = TestClient(http_client.app)
    login = fresh_client.post(
        "/login", data={"email": "activate.me@acme.test", "password": "chosen-by-them"}, follow_redirects=False,
    )
    assert login.status_code == 303


def test_set_password_token_is_single_use(http_client):
    from app import storage
    practice_id = signup(http_client, admin_email="inviter3@acme.test")
    http_client.post(f"/practices/{practice_id}/users", data={
        "name": "Once Only", "email": "once.only@acme.test", "role": "preparer",
    }, follow_redirects=False)
    new_user = storage.get_user_by_email("once.only@acme.test")
    setup = storage.db.list_entities("user_setup", parent_id=new_user["id"])[0]

    first = http_client.post(
        "/set-password", data={"token": setup["id"], "password": "first-pw"}, follow_redirects=False,
    )
    assert first.status_code == 303

    second = http_client.post(
        "/set-password", data={"token": setup["id"], "password": "second-pw"}, follow_redirects=False,
    )
    assert second.status_code == 400
    assert "invalid or has expired" in second.text


def test_set_password_rejects_an_unknown_token(http_client):
    resp = http_client.get("/set-password?token=not-a-real-token")
    assert "invalid or has expired" in resp.text

    resp = http_client.post(
        "/set-password", data={"token": "not-a-real-token", "password": "irrelevant-pw"}, follow_redirects=False,
    )
    assert resp.status_code == 400
