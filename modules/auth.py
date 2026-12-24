"""Pure-stdlib authentication, session cookies, and OPDS/API token helpers."""

import base64
import hashlib
import hmac
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


@dataclass(frozen=True)
class AuthUser:
    id: int
    username: str
    role: str
    opds_token: str
    is_active: bool


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    dk_b64 = base64.b64encode(dk).decode("ascii")
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt_b64}${dk_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = base64.b64decode(parts[4].encode("ascii"))
        expected = base64.b64decode(parts[5].encode("ascii"))
    except (ValueError, TypeError):
        return False

    if n <= 0 or r <= 0 or p <= 0 or not expected:
        return False

    try:
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
    except (ValueError, MemoryError):
        return False
    return hmac.compare_digest(actual, expected)


def generate_token(nbytes: int = 24) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _row_to_user(row: tuple[Any, ...] | None) -> AuthUser | None:
    if not row:
        return None
    return AuthUser(
        id=int(row[0]),
        username=str(row[1]),
        role=str(row[2]),
        opds_token=str(row[3]),
        is_active=bool(row[4]),
    )


def count_users(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM users;").fetchone()
    return int(row[0]) if row else 0


def list_users(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, username, role, opds_token, is_active, created_at
        FROM users
        ORDER BY id;
        """
    ).fetchall()
    return [
        {
            "id": int(r[0]),
            "username": str(r[1]),
            "role": str(r[2]),
            "opds_token": str(r[3]),
            "is_active": bool(r[4]),
            "created_at": int(r[5]),
        }
        for r in rows
    ]


def get_user_by_username(conn: sqlite3.Connection, username: str) -> AuthUser | None:
    row = conn.execute(
        """
        SELECT id, username, role, opds_token, is_active
        FROM users
        WHERE lower(username) = lower(?);
        """,
        (username.strip(),),
    ).fetchone()
    return _row_to_user(row)


def get_default_user(conn: sqlite3.Connection) -> AuthUser:
    """Returns the first active admin (or active user), falling back to a virtual guest user."""
    row = conn.execute(
        """
        SELECT id, username, role, opds_token, is_active
        FROM users
        WHERE is_active = 1
        ORDER BY CASE WHEN role = 'admin' THEN 0 ELSE 1 END, id ASC
        LIMIT 1;
        """
    ).fetchone()
    user = _row_to_user(row)
    if user is not None:
        return user
    return AuthUser(id=1, username="local", role="admin", opds_token="", is_active=True)


def create_user(
    conn: sqlite3.Connection,
    username: str,
    password: str,
    *,
    role: str = "admin",
) -> AuthUser:
    clean_name = username.strip()
    if not clean_name:
        raise ValueError("Username cannot be empty.")
    if len(password) < 6:
        raise ValueError("Password must be at least 6 characters.")
    if role not in ("admin", "user"):
        raise ValueError("Role must be 'admin' or 'user'.")
    if get_user_by_username(conn, clean_name) is not None:
        raise ValueError(f"User '{clean_name}' already exists.")

    pw_hash = hash_password(password)
    opds_token = generate_token(24)
    now = int(time.time())
    cur = conn.execute(
        """
        INSERT INTO users (username, password_hash, role, opds_token, is_active, created_at)
        VALUES (?, ?, ?, ?, 1, ?);
        """,
        (clean_name, pw_hash, role, opds_token, now),
    )
    conn.commit()
    return AuthUser(
        id=int(cur.lastrowid or 0),
        username=clean_name,
        role=role,
        opds_token=opds_token,
        is_active=True,
    )


def set_user_password(conn: sqlite3.Connection, username: str, new_password: str) -> bool:
    if len(new_password) < 6:
        raise ValueError("Password must be at least 6 characters.")
    user = get_user_by_username(conn, username)
    if user is None:
        return False
    conn.execute(
        "UPDATE users SET password_hash = ? WHERE id = ?;",
        (hash_password(new_password), user.id),
    )
    conn.execute("DELETE FROM sessions WHERE user_id = ?;", (user.id,))
    conn.commit()
    return True


def rotate_opds_token(conn: sqlite3.Connection, username: str) -> str | None:
    user = get_user_by_username(conn, username)
    if user is None:
        return None
    new_tok = generate_token(24)
    conn.execute("UPDATE users SET opds_token = ? WHERE id = ?;", (new_tok, user.id))
    conn.commit()
    return new_tok


def set_user_active(conn: sqlite3.Connection, username: str, *, active: bool) -> bool:
    user = get_user_by_username(conn, username)
    if user is None:
        return False
    conn.execute("UPDATE users SET is_active = ? WHERE id = ?;", (1 if active else 0, user.id))
    if not active:
        conn.execute("DELETE FROM sessions WHERE user_id = ?;", (user.id,))
    conn.commit()
    return True


def authenticate_credentials(
    conn: sqlite3.Connection,
    username: str,
    secret: str,
    *,
    allow_opds_token: bool = False,
) -> AuthUser | None:
    row = conn.execute(
        """
        SELECT id, username, role, opds_token, is_active, password_hash
        FROM users
        WHERE lower(username) = lower(?);
        """,
        (username.strip(),),
    ).fetchone()
    if not row or not row[4]:
        return None
    if allow_opds_token and row[3] and hmac.compare_digest(secret, str(row[3])):
        return _row_to_user(row[:5])
    if not verify_password(secret, str(row[5])):
        return None
    return _row_to_user(row[:5])


def authenticate_api_token(conn: sqlite3.Connection, token: str) -> AuthUser | None:
    clean = token.strip()
    if not clean:
        return None
    row = conn.execute(
        """
        SELECT id, username, role, opds_token, is_active
        FROM users
        WHERE opds_token = ? AND is_active = 1;
        """,
        (clean,),
    ).fetchone()
    user = _row_to_user(row)
    if user is None or not hmac.compare_digest(clean, user.opds_token):
        return None
    return user


def create_session(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    ttl_days: int = 30,
    user_agent: str = "",
) -> tuple[str, int]:
    now = int(time.time())
    expires_at = now + max(1, ttl_days) * 86400
    raw_token = generate_token(32)
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?;", (now,))
    conn.execute(
        """
        INSERT INTO sessions (token_hash, user_id, created_at, expires_at, user_agent)
        VALUES (?, ?, ?, ?, ?);
        """,
        (hash_session_token(raw_token), user_id, now, expires_at, user_agent[:256]),
    )
    conn.commit()
    return raw_token, expires_at


def verify_session(conn: sqlite3.Connection, raw_token: str) -> AuthUser | None:
    if not raw_token:
        return None
    now = int(time.time())
    row = conn.execute(
        """
        SELECT u.id, u.username, u.role, u.opds_token, u.is_active
        FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = ? AND s.expires_at > ? AND u.is_active = 1;
        """,
        (hash_session_token(raw_token), now),
    ).fetchone()
    return _row_to_user(row)


def revoke_session(conn: sqlite3.Connection, raw_token: str) -> None:
    if not raw_token:
        return
    conn.execute("DELETE FROM sessions WHERE token_hash = ?;", (hash_session_token(raw_token),))
    conn.commit()
