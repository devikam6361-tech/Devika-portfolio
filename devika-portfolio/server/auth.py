"""Hardened auth using Argon2id, hashed sessions, shared rate limits, and lockout.

* Passwords: Argon2id via ``argon2-cffi`` (OWASP Password Storage Cheat Sheet).
  Legacy scrypt hashes in existing rows are verified and transparently migrated
  to Argon2id on first successful login or password change.
* Sessions: 256-bit random token returned to the client (HttpOnly cookie and
  Bearer token); only its SHA-256 digest is persisted in the ``sessions`` table.
* Rate limiting: shared SQLite-backed sliding-window limits enforced per IP
  address and per account across all auth endpoints.
* Account lockout: persistent per-account failure tracking in ``auth_lockouts``;
  5 failed attempts within 15 minutes temporarily locks the account for 15
  minutes (progressive backoff up to 24 hours on repeated lockouts).
* Generic login responses: invalid email, wrong password, and locked accounts
  all return HTTP 401 with ``"Incorrect email or password."`` and run constant-time
  Argon2id verification to prevent account enumeration.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid

from argon2 import PasswordHasher, Type as Argon2Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from db import db, now
from security import (
    enforce_rate_limit,
    rate_limit,
    validate_email,
    validate_password,
)

router = APIRouter(prefix="/api/auth")

COOKIE = "sid"
SESSION_TTL_S = 30 * 24 * 3600

# OWASP Argon2id parameters (64 MiB memory, 3 iterations, 4 lanes).
_ARGON2 = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Argon2Type.ID,
)
_LEGACY_SCRYPT = dict(n=2**14, r=8, p=1, dklen=32)
_DUMMY_ARGON2_HASH = _ARGON2.hash("constant-time-dummy-password")
_GENERIC_LOGIN_ERROR = "Incorrect email or password."

# Persistent per-account lockout settings.
LOCKOUT_MAX_FAILURES = 5
LOCKOUT_WINDOW_S = 15 * 60
LOCKOUT_BASE_S = 15 * 60
LOCKOUT_MAX_S = 24 * 3600


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(..., min_length=1, max_length=254)
    password: str = Field(..., min_length=1, max_length=128)


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current: str = Field(..., min_length=1, max_length=128)
    new: str = Field(..., min_length=1, max_length=128)


def _hash_password(password: str) -> bytes:
    return _ARGON2.hash(password).encode("utf-8")


def _scrypt_hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, **_LEGACY_SCRYPT)


def _verify_and_upgrade(conn, user_id: str, password: str, stored_hash: bytes, stored_salt: bytes) -> bool:
    """Verify Argon2id or legacy scrypt hash; migrate legacy/outdated hashes in place."""
    if isinstance(stored_hash, memoryview):
        stored_hash = bytes(stored_hash)
    if isinstance(stored_salt, memoryview):
        stored_salt = bytes(stored_salt)

    if stored_hash.startswith(b"$argon2"):
        encoded = stored_hash.decode("utf-8", errors="ignore")
        try:
            _ARGON2.verify(encoded, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False
        if _ARGON2.check_needs_rehash(encoded):
            conn.execute(
                "UPDATE users SET pw_hash = ?, salt = ? WHERE id = ?",
                (_hash_password(password), b"", user_id),
            )
        return True

    if not stored_salt:
        return False
    ok = hmac.compare_digest(_scrypt_hash(password, stored_salt), stored_hash)
    if ok:
        # Transparent migration from legacy scrypt to Argon2id.
        conn.execute(
            "UPDATE users SET pw_hash = ?, salt = ? WHERE id = ?",
            (_hash_password(password), b"", user_id),
        )
    return ok


def _dummy_verify(password: str) -> None:
    try:
        _ARGON2.verify(_DUMMY_ARGON2_HASH, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        pass


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _norm_email(raw: str) -> str:
    return validate_email(raw)


def _check_password(pw: str) -> None:
    validate_password(pw)


def create_user(conn, email: str, password: str) -> str:
    """Insert a user with an Argon2id password digest; returns user id."""
    uid = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO users (id, email, pw_hash, salt, created) VALUES (?,?,?,?,?)",
        (uid, email, _hash_password(password), b"", now()),
    )
    return uid


def _new_session(conn, user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    t = now()
    conn.execute("DELETE FROM sessions WHERE expires < ?", (t,))
    conn.execute(
        "INSERT INTO sessions (token, user_id, created, expires) VALUES (?,?,?,?)",
        (_hash_token(token), user_id, t, t + SESSION_TTL_S),
    )
    return token


def _set_cookie(response: Response, request: Request, token: str) -> None:
    https = request.headers.get("x-forwarded-proto", "").lower() == "https" or request.url.scheme == "https"
    response.set_cookie(
        COOKIE, token, httponly=True, samesite="none" if https else "lax", secure=https,
        max_age=SESSION_TTL_S, path="/",
    )


def login_external(conn, email: str, name: str, provider: str, picture: str = "") -> str:
    """Find-or-create the local user for an identity verified by Orvis (Google login)."""
    email = _norm_email(email)
    row = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
    if row is not None:
        conn.execute(
            "UPDATE users SET name = COALESCE(NULLIF(?, ''), name), picture = COALESCE(NULLIF(?, ''), picture) WHERE id = ?",
            (name or "", picture or "", row["id"]),
        )
        return row["id"]
    uid = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO users (id, email, pw_hash, salt, created, name, provider, picture) VALUES (?,?,?,?,?,?,?,?)",
        (uid, email, _hash_password(secrets.token_urlsafe(32)), b"", now(), name or "", provider, picture or ""),
    )
    return uid


def start_session(conn, response: Response, request: Request, user_id: str) -> str:
    """Issue the session cookie for `user_id` (used after an external login)."""
    token = _new_session(conn, user_id)
    _set_cookie(response, request, token)
    return token


def _is_locked(conn, key: str, t: float) -> bool:
    row = conn.execute(
        "SELECT locked_until FROM auth_lockouts WHERE key = ?",
        (key,),
    ).fetchone()
    return row is not None and float(row["locked_until"]) > t


def _record_failed_attempt(conn, key: str, t: float) -> int:
    """Record a failed attempt in SQLite; returns lockout seconds if newly locked, else 0."""
    row = conn.execute(
        "SELECT failures, first_failed, last_failed, locked_until, lockout_count "
        "FROM auth_lockouts WHERE key = ?",
        (key,),
    ).fetchone()

    if row is None:
        failures = 1
        first_failed = t
        lockout_count = 0
    else:
        prev_lock_expired = float(row["locked_until"]) > 0 and float(row["locked_until"]) <= t
        window_expired = (t - float(row["last_failed"])) > LOCKOUT_WINDOW_S
        if prev_lock_expired or window_expired:
            failures = 1
            first_failed = t
            lockout_count = 0 if (t - float(row["last_failed"])) > LOCKOUT_MAX_S else int(row["lockout_count"])
        else:
            failures = int(row["failures"]) + 1
            first_failed = float(row["first_failed"])
            lockout_count = int(row["lockout_count"])

    locked_until = 0.0
    lock_duration = 0
    if failures >= LOCKOUT_MAX_FAILURES:
        lockout_count += 1
        lock_duration = min(LOCKOUT_MAX_S, LOCKOUT_BASE_S * (2 ** (lockout_count - 1)))
        locked_until = t + lock_duration

    conn.execute(
        """
        INSERT INTO auth_lockouts (key, failures, first_failed, last_failed, locked_until, lockout_count)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            failures = excluded.failures,
            first_failed = excluded.first_failed,
            last_failed = excluded.last_failed,
            locked_until = excluded.locked_until,
            lockout_count = excluded.lockout_count
        """,
        (key, failures, first_failed, t, locked_until, lockout_count),
    )
    return lock_duration


def _clear_lockout(conn, key: str) -> None:
    conn.execute("DELETE FROM auth_lockouts WHERE key = ?", (key,))


def session_token(request: Request) -> str:
    """The caller's session token: `Authorization: Bearer …` when sent, else cookie."""
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer " and auth[7:].strip():
        return auth[7:].strip()
    return request.cookies.get(COOKIE, "")


def current_user(request: Request) -> dict:
    """FastAPI dependency: the signed-in user or 401."""
    token = session_token(request)
    if not token:
        raise HTTPException(401, "not signed in")
    digest = _hash_token(token)
    expired = False
    with db() as conn:
        row = conn.execute(
            "SELECT u.id, u.email, u.name, u.provider, u.picture, s.expires FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token = ?",
            (digest,),
        ).fetchone()
        if row is not None and row["expires"] < now():
            conn.execute("DELETE FROM sessions WHERE token = ?", (digest,))
            expired = True
    if row is None:
        raise HTTPException(401, "not signed in")
    if expired:
        raise HTTPException(401, "session expired")
    request.state.user_id = row["id"]
    return {
        "id": row["id"], "email": row["email"], "name": row["name"] or "",
        "provider": row["provider"] or "password", "picture": row["picture"] or "",
    }


def rate_limit_user(bucket: str, limit: int, window_s: int):
    """Per-authenticated-user rate limit dependency (runs after `current_user`)."""
    dep = rate_limit(bucket, limit, window_s, key_by="user")

    def _dep(request: Request, _user: dict = Depends(current_user)) -> None:
        dep(request)

    return _dep


@router.post("/signup", status_code=201, dependencies=[Depends(rate_limit("auth_signup_ip", 5, 60))])
def signup(body: Credentials, request: Request, response: Response) -> dict:
    email = _norm_email(body.email)
    enforce_rate_limit(request, "auth_signup_acct", 3, 60, ident=email)
    _check_password(body.password)
    conflict = False
    with db() as conn:
        if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            conflict = True
        else:
            uid = create_user(conn, email, body.password)
            token = _new_session(conn, uid)
    if conflict:
        raise HTTPException(409, "email already registered")
    _set_cookie(response, request, token)
    return {"id": uid, "email": email, "token": token}


@router.post("/login", dependencies=[Depends(rate_limit("auth_login_ip", 10, 60))])
def login(body: Credentials, request: Request, response: Response) -> dict:
    email = _norm_email(body.email)
    enforce_rate_limit(request, "auth_login_acct", 10, 60, ident=email)
    t = now()
    ok = False
    uid = ""
    token = ""

    with db() as conn:
        if _is_locked(conn, email, t):
            # Constant-time work and identical generic error even while locked.
            _dummy_verify(body.password)
            ok = False
        else:
            row = conn.execute("SELECT id, pw_hash, salt FROM users WHERE email = ?", (email,)).fetchone()
            if row is None:
                _dummy_verify(body.password)
                ok = False
            else:
                ok = _verify_and_upgrade(conn, row["id"], body.password, row["pw_hash"], row["salt"])
            if not ok:
                _record_failed_attempt(conn, email, t)
            else:
                uid = row["id"]
                _clear_lockout(conn, email)
                token = _new_session(conn, uid)

    if not ok:
        raise HTTPException(401, _GENERIC_LOGIN_ERROR)

    _set_cookie(response, request, token)
    return {"id": uid, "email": email, "token": token}


@router.post("/guest", status_code=201, dependencies=[Depends(rate_limit("auth_guest_ip", 10, 60))])
def guest(request: Request, response: Response) -> dict:
    """Anonymous account for apps that run without a sign-in screen."""
    with db() as conn:
        for _ in range(5):
            email = f"guest-{secrets.token_hex(6)}@guest.local"
            if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone() is None:
                break
        uid = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO users (id, email, pw_hash, salt, created, name, provider) VALUES (?,?,?,?,?,?,?)",
            (uid, email, _hash_password(secrets.token_urlsafe(32)), b"", now(), "", "guest"),
        )
        token = _new_session(conn, uid)
    _set_cookie(response, request, token)
    return {"id": uid, "email": email, "name": "", "provider": "guest", "picture": "", "token": token}


@router.post(
    "/upgrade",
    dependencies=[
        Depends(rate_limit("auth_upgrade_ip", 5, 60)),
        Depends(rate_limit_user("auth_upgrade_user", 5, 60)),
    ],
)
def upgrade(body: Credentials, request: Request, user: dict = Depends(current_user)) -> dict:
    """Turn the signed-in GUEST into a real email/password account."""
    if user.get("provider") != "guest":
        raise HTTPException(400, "this account already has a login")
    email = _norm_email(body.email)
    _check_password(body.password)
    conflict = False
    with db() as conn:
        if conn.execute("SELECT 1 FROM users WHERE email = ? AND id <> ?", (email, user["id"])).fetchone():
            conflict = True
        else:
            conn.execute(
                "UPDATE users SET email = ?, pw_hash = ?, salt = ?, provider = 'password' WHERE id = ?",
                (email, _hash_password(body.password), b"", user["id"]),
            )
    if conflict:
        raise HTTPException(409, "email already registered")
    return {**user, "email": email, "provider": "password"}


@router.post("/logout", dependencies=[Depends(rate_limit("auth_logout", 30, 60))])
def logout(request: Request, response: Response) -> dict:
    token = session_token(request)
    if token:
        with db() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (_hash_token(token),))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me", dependencies=[Depends(rate_limit("auth_me", 60, 60))])
def me(user: dict = Depends(current_user)) -> dict:
    return user


@router.post(
    "/password",
    dependencies=[
        Depends(rate_limit("auth_password_ip", 5, 60)),
        Depends(rate_limit_user("auth_password_user", 5, 60)),
    ],
)
def change_password(
    body: PasswordChange,
    request: Request,
    response: Response,
    user: dict = Depends(current_user),
) -> dict:
    _check_password(body.new)
    if body.new == body.current:
        raise HTTPException(400, "new password must be different from current password")

    lock_key = f"pw:{user['id']}"
    t = now()
    ok = False
    new_token = ""

    with db() as conn:
        if _is_locked(conn, lock_key, t):
            _dummy_verify(body.current)
            ok = False
        else:
            row = conn.execute("SELECT pw_hash, salt FROM users WHERE id = ?", (user["id"],)).fetchone()
            if row is None:
                _dummy_verify(body.current)
                ok = False
            else:
                ok = _verify_and_upgrade(conn, user["id"], body.current, row["pw_hash"], row["salt"])
            if not ok:
                _record_failed_attempt(conn, lock_key, t)
            else:
                _clear_lockout(conn, lock_key)
                conn.execute(
                    "UPDATE users SET pw_hash = ?, salt = ? WHERE id = ?",
                    (_hash_password(body.new), b"", user["id"]),
                )
                # Revoke all previous sessions and rotate to a fresh session token.
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
                new_token = _new_session(conn, user["id"])

    if not ok:
        raise HTTPException(401, "current password verification failed")

    _set_cookie(response, request, new_token)
    return {"ok": True, "token": new_token}
