"""User accounts, and which clients a preparer has been granted access to."""
from app.storage.db import get_conn, new_id, with_reconnect

# ---------- users (each belongs to exactly one practice) + client access ----------
# Roles: partner (full access within the practice, incl. managing users and
# templates), manager (everything except managing users), preparer (only the
# clients explicitly granted below). A real table rather than the generic
# entities blob, since email needs a case-insensitive unique index and
# password_hash should never round-trip through a generic JSONB dict by
# accident.

def _user_row_to_dict(row) -> dict:
    return {
        "id": row[0], "practice_id": row[1], "email": row[2], "password_hash": row[3],
        "name": row[4], "role": row[5],
        "created_at": row[6].isoformat() if hasattr(row[6], "isoformat") else row[6],
    }


_USER_COLUMNS = "id, practice_id, email, password_hash, name, role, created_at"


@with_reconnect
def create_user(practice_id: str, email: str, password_hash: str, name: str, role: str) -> dict:
    user_id = new_id("user")
    email = email.strip().lower()
    with get_conn().cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, practice_id, email, password_hash, name, role) VALUES (%s, %s, %s, %s, %s, %s)",
            (user_id, practice_id, email, password_hash, name, role),
        )
    return get_user(user_id)


@with_reconnect
def get_user(user_id: str) -> dict | None:
    with get_conn().cursor() as cur:
        cur.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        return _user_row_to_dict(row) if row else None


@with_reconnect
def get_user_by_email(email: str) -> dict | None:
    with get_conn().cursor() as cur:
        cur.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE lower(email) = lower(%s)", (email.strip(),))
        row = cur.fetchone()
        return _user_row_to_dict(row) if row else None


@with_reconnect
def set_user_password(user_id: str, password_hash: str) -> None:
    with get_conn().cursor() as cur:
        cur.execute("UPDATE users SET password_hash = %s WHERE id = %s", (password_hash, user_id))


@with_reconnect
def list_users(practice_id: str) -> list[dict]:
    with get_conn().cursor() as cur:
        cur.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE practice_id = %s ORDER BY created_at ASC", (practice_id,))
        return [_user_row_to_dict(row) for row in cur.fetchall()]


@with_reconnect
def count_users() -> int:
    with get_conn().cursor() as cur:
        cur.execute("SELECT count(*) FROM users")
        return cur.fetchone()[0]


@with_reconnect
def delete_user(user_id: str) -> None:
    with get_conn().cursor() as cur:
        cur.execute("DELETE FROM client_access WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM users WHERE id = %s", (user_id,))


@with_reconnect
def set_client_access(user_id: str, client_ids: list[str]) -> None:
    """Replaces the full set of clients a preparer can see - simplest correct
    model for a checkbox-list UI (submit the whole selection, not deltas)."""
    with get_conn().cursor() as cur:
        cur.execute("DELETE FROM client_access WHERE user_id = %s", (user_id,))
        for client_id in client_ids:
            cur.execute(
                "INSERT INTO client_access (user_id, client_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (user_id, client_id),
            )


@with_reconnect
def has_client_access(user_id: str, client_id: str) -> bool:
    with get_conn().cursor() as cur:
        cur.execute("SELECT 1 FROM client_access WHERE user_id = %s AND client_id = %s", (user_id, client_id))
        return cur.fetchone() is not None


@with_reconnect
def list_client_access(user_id: str) -> list[str]:
    with get_conn().cursor() as cur:
        cur.execute("SELECT client_id FROM client_access WHERE user_id = %s", (user_id,))
        return [row[0] for row in cur.fetchall()]
