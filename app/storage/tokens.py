"""Single-use tokens: practice invites, password resets and first-time account setup links."""
import secrets
from datetime import datetime

from app.storage.db import get_conn, get_entity, list_entities, put_entity, with_reconnect

# ---------- invites (a practice can only be created against one of these) ----------

def create_invite(email: str) -> dict:
    """The invite's own id IS the token (a URL-safe random string, not the
    usual new_id prefix+uuid shape) - so looking one up from a link is
    just get_invite(token), the same get_entity("invite", ...) lookup
    every other entity kind already uses, with no separate lookup table."""
    token = secrets.token_urlsafe(24)
    invite = {
        "id": token,
        "email": email.strip().lower(),
        "created_at": datetime.utcnow().isoformat(),
        "used": False,
        "used_at": None,
        "used_by_practice_id": None,
    }
    put_entity("invite", token, None, invite)
    return invite


def get_invite(token: str) -> dict | None:
    return get_entity("invite", token)


def list_invites() -> list[dict]:
    return list_entities("invite")


def mark_invite_used(token: str, practice_id: str) -> None:
    invite = get_invite(token)
    if not invite:
        return
    invite["used"] = True
    invite["used_at"] = datetime.utcnow().isoformat()
    invite["used_by_practice_id"] = practice_id
    put_entity("invite", token, None, invite)


@with_reconnect
def revoke_invite(token: str) -> None:
    with get_conn().cursor() as cur:
        cur.execute("DELETE FROM entities WHERE kind = %s AND id = %s", ("invite", token))


# ---------- password resets / new-user account setup ----------
# Both are single-use, user-scoped tokens with the same shape (id-is-the-
# token, same as invites - see create_invite) and differ only in how the
# caller treats them: a password reset is a short-lived security recovery
# link, while a user-setup token is the longer-lived "click here to
# activate your account" link a partner's invite emails to a brand-new
# user created with no password of their own (see create_user in web/routers/users.py).

def _create_user_token(kind: str, user_id: str) -> dict:
    token = secrets.token_urlsafe(24)
    entity = {
        "id": token, "user_id": user_id,
        "created_at": datetime.utcnow().isoformat(),
        "used": False, "used_at": None,
    }
    put_entity(kind, token, user_id, entity)
    return entity


def _mark_user_token_used(kind: str, token: str) -> None:
    entity = get_entity(kind, token)
    if not entity:
        return
    entity["used"] = True
    entity["used_at"] = datetime.utcnow().isoformat()
    put_entity(kind, token, entity["user_id"], entity)


def create_password_reset(user_id: str) -> dict:
    return _create_user_token("password_reset", user_id)


def get_password_reset(token: str) -> dict | None:
    return get_entity("password_reset", token)


def mark_password_reset_used(token: str) -> None:
    _mark_user_token_used("password_reset", token)


def create_user_setup(user_id: str) -> dict:
    return _create_user_token("user_setup", user_id)


def get_user_setup(token: str) -> dict | None:
    return get_entity("user_setup", token)


def mark_user_setup_used(token: str) -> None:
    _mark_user_token_used("user_setup", token)


def user_setup_pending(user_id: str) -> bool:
    """True if this user was created via the invite flow and hasn't yet
    clicked their setup link to choose a password. Used to show a
    "pending" badge in the users list (see list_users in web/routers/users.py)."""
    return any(not setup["used"] for setup in list_entities("user_setup", parent_id=user_id))
