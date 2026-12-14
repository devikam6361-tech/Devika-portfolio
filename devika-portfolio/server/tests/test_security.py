"""Security tests: validation, Argon2id hashing, rate limiting, and account lockout."""

from __future__ import annotations

import hashlib
import os
import secrets
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("APP_DB_PATH", str(db_file))
    monkeypatch.delenv("DISABLE_RATE_LIMIT", raising=False)
    monkeypatch.delenv("TRUST_PROXY", raising=False)

    import db as db_mod
    import main as main_mod
    import security as sec_mod

    db_mod.init_db()
    sec_mod.limiter.reset()
    with TestClient(main_mod.app) as c:
        yield c


def _signup(client: TestClient, email: str = "alice@example.com", password: str = "StrongPass1"):
    return client.post("/api/auth/signup", json={"email": email, "password": password})


def test_security_headers_and_auth_cache_control(client: TestClient):
    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["x-frame-options"] == "SAMEORIGIN"
    assert res.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert res.headers["cross-origin-opener-policy"] == "same-origin"
    assert "x-ratelimit-limit" in res.headers

    auth_res = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "Password123"})
    assert auth_res.headers["cache-control"] == "no-store"
    assert auth_res.headers["pragma"] == "no-cache"


def test_server_side_validation_rejects_bad_inputs_with_400(client: TestClient, monkeypatch):
    monkeypatch.setenv("DISABLE_RATE_LIMIT", "1")
    # Invalid emails
    for bad_email in ["not-an-email", "a..b@example.com", "a@b", "user@example.com\r\n", ""]:
        r = _signup(client, email=bad_email)
        assert r.status_code == 400, f"expected 400 for {bad_email!r}, got {r.status_code}"

    # Weak / invalid passwords
    for bad_pw in ["short1", "12345678", "abcdefgh", "        ", "Pass\x00word1", "A1" * 70]:
        r = _signup(client, email="bob@example.com", password=bad_pw)
        assert r.status_code == 400, f"expected 400 for password {bad_pw!r}, got {r.status_code}"

    # Extra unknown field rejected
    r = client.post(
        "/api/auth/signup",
        json={"email": "bob@example.com", "password": "StrongPass1", "role": "admin"},
    )
    assert r.status_code == 400


def test_crud_validation_blocks_injection_traversal_and_oversized_payloads(client: TestClient):
    s = _signup(client, "crud@example.com", "StrongPass1")
    assert s.status_code == 201
    headers = {"Authorization": f"Bearer {s.json()['token']}"}

    # Disallowed collection names
    assert client.post("/api/c/_uploads", json={"x": 1}, headers=headers).status_code == 400
    assert client.get("/api/c/notes?sort=invalid", headers=headers).status_code == 400

    # Bad doc IDs
    for bad_id in ["../secret", "..", ".", "bad/id"]:
        assert client.post("/api/c/notes", json={"id": bad_id, "v": 1}, headers=headers).status_code == 400

    # Prototype pollution key rejected
    assert client.post("/api/c/notes", json={"__proto__": {"admin": True}}, headers=headers).status_code == 400

    # Excessive nesting depth (> 16)
    nested: dict = {"val": 1}
    for _ in range(20):
        nested = {"child": nested}
    assert client.post("/api/c/notes", json=nested, headers=headers).status_code == 400

    # Oversized document body (> 64 KB)
    assert client.post("/api/c/notes", json={"big": "x" * 70_000}, headers=headers).status_code == 413

    # Valid create succeeds
    ok = client.post("/api/c/notes", json={"id": "note-1", "title": "hello"}, headers=headers)
    assert ok.status_code == 201


def test_argon2id_hashing_legacy_migration_and_hashed_sessions(client: TestClient):
    import auth as auth_mod
    import db as db_mod

    r = _signup(client, "hash@example.com", "MySecret99")
    assert r.status_code == 201
    raw_token = r.json()["token"]

    with db_mod.db() as conn:
        user_row = conn.execute(
            "SELECT id, pw_hash, salt FROM users WHERE email = ?", ("hash@example.com",)
        ).fetchone()
        assert bytes(user_row["pw_hash"]).startswith(b"$argon2id$")
        assert b"MySecret99" not in bytes(user_row["pw_hash"])
        assert bytes(user_row["salt"]) == b""

        # Session token stored as SHA-256 digest, not raw token
        raw_match = conn.execute("SELECT 1 FROM sessions WHERE token = ?", (raw_token,)).fetchone()
        assert raw_match is None
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        digest_match = conn.execute("SELECT 1 FROM sessions WHERE token = ?", (digest,)).fetchone()
        assert digest_match is not None

        # Insert legacy scrypt user and verify transparent migration to Argon2id on login
        legacy_salt = secrets.token_bytes(16)
        legacy_hash = auth_mod._scrypt_hash("LegacyPass1", legacy_salt)
        conn.execute(
            "INSERT INTO users (id, email, pw_hash, salt, created) VALUES (?,?,?,?,?)",
            ("legacy-1", "legacy@example.com", legacy_hash, legacy_salt, db_mod.now()),
        )

    login_res = client.post("/api/auth/login", json={"email": "legacy@example.com", "password": "LegacyPass1"})
    assert login_res.status_code == 200
    with db_mod.db() as conn:
        migrated = conn.execute("SELECT pw_hash, salt FROM users WHERE id = 'legacy-1'").fetchone()
        assert bytes(migrated["pw_hash"]).startswith(b"$argon2id$")
        assert bytes(migrated["salt"]) == b""


def test_generic_login_errors_and_account_lockout(client: TestClient, monkeypatch):
    import db as db_mod

    monkeypatch.setenv("DISABLE_RATE_LIMIT", "1")  # Isolate lockout behavior from 10/min rate limit
    assert _signup(client, "victim@example.com", "CorrectPass1").status_code == 201

    # Non-existent email and wrong password return the exact same status and generic detail
    r_missing = client.post("/api/auth/login", json={"email": "missing@example.com", "password": "WrongPass1"})
    r_wrong = client.post("/api/auth/login", json={"email": "victim@example.com", "password": "WrongPass1"})
    assert r_missing.status_code == 401
    assert r_wrong.status_code == 401
    assert r_missing.json() == r_wrong.json() == {"detail": "Incorrect email or password."}

    # 4 more wrong attempts (total 5) trigger the 15-minute lockout
    for _ in range(4):
        r = client.post("/api/auth/login", json={"email": "victim@example.com", "password": "WrongPass1"})
        assert r.status_code == 401
        assert r.json() == {"detail": "Incorrect email or password."}

    # Even with the CORRECT password, login is blocked with the same generic error while locked
    r_locked = client.post("/api/auth/login", json={"email": "victim@example.com", "password": "CorrectPass1"})
    assert r_locked.status_code == 401
    assert r_locked.json() == {"detail": "Incorrect email or password."}

    # Verify DB recorded ~15 minute lockout
    with db_mod.db() as conn:
        row = conn.execute(
            "SELECT failures, locked_until FROM auth_lockouts WHERE key = ?",
            ("victim@example.com",),
        ).fetchone()
        assert row["failures"] == 5
        assert row["locked_until"] > time.time() + 14 * 60
        # Simulate lockout window expiring
        conn.execute(
            "UPDATE auth_lockouts SET locked_until = ? WHERE key = ?",
            (time.time() - 1, "victim@example.com"),
        )

    # After lockout expires, correct password succeeds and clears lockout row
    r_ok = client.post("/api/auth/login", json={"email": "victim@example.com", "password": "CorrectPass1"})
    assert r_ok.status_code == 200
    with db_mod.db() as conn:
        assert conn.execute(
            "SELECT 1 FROM auth_lockouts WHERE key = ?", ("victim@example.com",)
        ).fetchone() is None


def test_rate_limiting_per_ip_and_per_account(client: TestClient, monkeypatch):
    # Per-IP signup limit: 5 per minute
    for i in range(5):
        res = _signup(client, email=f"user{i}@example.com", password="StrongPass1")
        assert res.status_code == 201
    blocked_signup = _signup(client, email="user5@example.com", password="StrongPass1")
    assert blocked_signup.status_code == 429
    assert "retry-after" in blocked_signup.headers

    # Per-account login limit: 10 per minute even across rotating client IPs
    monkeypatch.setenv("TRUST_PROXY", "1")
    for i in range(10):
        res = client.post(
            "/api/auth/login",
            json={"email": "target@example.com", "password": "WrongPassword1"},
            headers={"X-Forwarded-For": f"198.51.100.{i + 1}"},
        )
        assert res.status_code == 401

    blocked_acct = client.post(
        "/api/auth/login",
        json={"email": "target@example.com", "password": "WrongPassword1"},
        headers={"X-Forwarded-For": "198.51.100.250"},
    )
    assert blocked_acct.status_code == 429
    assert "retry-after" in blocked_acct.headers


def test_password_change_rotates_session_and_locks_out_on_wrong_current(client: TestClient, monkeypatch):
    monkeypatch.setenv("DISABLE_RATE_LIMIT", "1")
    s = _signup(client, "pwuser@example.com", "InitialPass1")
    old_token = s.json()["token"]
    headers = {"Authorization": f"Bearer {old_token}"}

    # Same password rejected
    same = client.post(
        "/api/auth/password",
        json={"current": "InitialPass1", "new": "InitialPass1"},
        headers=headers,
    )
    assert same.status_code == 400

    # 5 wrong attempts lock password changes
    for _ in range(5):
        bad = client.post(
            "/api/auth/password",
            json={"current": "WrongCurrent1", "new": "UpdatedPass2"},
            headers=headers,
        )
        assert bad.status_code == 401

    locked = client.post(
        "/api/auth/password",
        json={"current": "InitialPass1", "new": "UpdatedPass2"},
        headers=headers,
    )
    assert locked.status_code == 401

    import db as db_mod
    with db_mod.db() as conn:
        conn.execute("DELETE FROM auth_lockouts")

    ok = client.post(
        "/api/auth/password",
        json={"current": "InitialPass1", "new": "UpdatedPass2"},
        headers=headers,
    )
    assert ok.status_code == 200
    new_token = ok.json()["token"]
    assert new_token != old_token

    # Old token is revoked; new token works
    assert client.get("/api/auth/me", headers=headers).status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {new_token}"}).status_code == 200
