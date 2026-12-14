"""Server-side security primitives: rate limiting and strict input validation.

All components are stdlib + FastAPI only so no external dependencies are needed.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
import re
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Literal

from fastapi import HTTPException, Request

from db import db

# ── Client IP extraction ──────────────────────────────────────────────────────

def client_ip(request: Request) -> str:
    """Return the caller's IP address safely.

    Only trusts ``X-Forwarded-For`` when ``TRUST_PROXY=1`` is explicitly set;
    otherwise uses ``request.client.host`` so callers cannot spoof headers to
    bypass rate limits.
    """
    if os.environ.get("TRUST_PROXY", "").strip() in ("1", "true", "yes"):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            first = xff.split(",")[0].strip()
            if first and len(first) <= 64:
                return first
    return request.client.host if request.client and request.client.host else "unknown"


# ── Sliding-window rate limiter ───────────────────────────────────────────────

@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    reset_after: int
    retry_after: int

    def headers(self) -> dict[str, str]:
        h = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(self.remaining),
            "X-RateLimit-Reset": str(self.reset_after),
        }
        if not self.allowed:
            h["Retry-After"] = str(self.retry_after)
        return h


class RateLimiter:
    """Thread-safe in-memory sliding-window rate limiter with bounded key growth."""

    def __init__(self, max_keys: int = 10_000) -> None:
        self._max_keys = max_keys
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[int, deque[float]]] = {}
        self._ops = 0

    def check(self, key: str, limit: int, window_s: int, *, now_ts: float | None = None) -> RateLimitResult:
        now_t = time.monotonic() if now_ts is None else now_ts
        cutoff = now_t - window_s
        with self._lock:
            self._ops += 1
            if self._ops % 256 == 0 or len(self._buckets) > self._max_keys:
                self._prune(now_t)

            entry = self._buckets.get(key)
            if entry is None:
                q: deque[float] = deque()
                self._buckets[key] = (window_s, q)
            else:
                _, q = entry
                self._buckets[key] = (window_s, q)

            while q and q[0] <= cutoff:
                q.popleft()

            if len(q) >= limit:
                oldest = q[0]
                retry = max(1, math.ceil((oldest + window_s) - now_t))
                return RateLimitResult(
                    allowed=False,
                    limit=limit,
                    remaining=0,
                    reset_after=retry,
                    retry_after=retry,
                )

            q.append(now_t)
            remaining = max(0, limit - len(q))
            reset_after = max(1, math.ceil((q[0] + window_s) - now_t))
            return RateLimitResult(
                allowed=True,
                limit=limit,
                remaining=remaining,
                reset_after=reset_after,
                retry_after=0,
            )

    def _prune(self, now_t: float) -> None:
        expired = [
            k for k, (win, q) in self._buckets.items()
            if not q or q[-1] <= now_t - win
        ]
        for k in expired:
            del self._buckets[k]
        # If still above max_keys under a key-flood attack, evict oldest entries.
        if len(self._buckets) > self._max_keys:
            excess = len(self._buckets) - self._max_keys
            for k in list(self._buckets.keys())[:excess]:
                del self._buckets[k]

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._ops = 0


class SQLiteRateLimiter:
    """Shared SQLite-backed sliding-window rate limiter across server workers/restarts."""

    def __init__(self, max_window_s: int = 3600) -> None:
        self._max_window_s = max_window_s
        self._lock = threading.Lock()
        self._ops = 0

    def check(self, key: str, limit: int, window_s: int, *, now_ts: float | None = None) -> RateLimitResult:
        now_t = time.time() if now_ts is None else now_ts
        cutoff = now_t - window_s
        with self._lock:
            self._ops += 1
            prune_all = self._ops % 256 == 0
            try:
                with db() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "DELETE FROM rate_limits WHERE bucket_key = ? AND ts <= ?",
                        (key, cutoff),
                    )
                    if prune_all:
                        conn.execute(
                            "DELETE FROM rate_limits WHERE ts <= ?",
                            (now_t - self._max_window_s,),
                        )
                    row = conn.execute(
                        "SELECT COUNT(*) AS cnt, MIN(ts) AS oldest FROM rate_limits WHERE bucket_key = ?",
                        (key,),
                    ).fetchone()
                    cnt = int(row["cnt"]) if row else 0
                    oldest = row["oldest"] if row and row["oldest"] is not None else now_t

                    if cnt >= limit:
                        retry = max(1, math.ceil((float(oldest) + window_s) - now_t))
                        return RateLimitResult(
                            allowed=False,
                            limit=limit,
                            remaining=0,
                            reset_after=retry,
                            retry_after=retry,
                        )

                    conn.execute(
                        "INSERT INTO rate_limits (bucket_key, ts) VALUES (?, ?)",
                        (key, now_t),
                    )
                    new_oldest = min(float(oldest), now_t) if cnt > 0 else now_t
                    remaining = max(0, limit - (cnt + 1))
                    reset_after = max(1, math.ceil((new_oldest + window_s) - now_t))
                    return RateLimitResult(
                        allowed=True,
                        limit=limit,
                        remaining=remaining,
                        reset_after=reset_after,
                        retry_after=0,
                    )
            except sqlite3.OperationalError:
                # Fallback if DB hasn't been initialized yet in an isolated test context.
                return _memory_limiter.check(key, limit, window_s)

    def reset(self) -> None:
        _memory_limiter.reset()
        try:
            with db() as conn:
                conn.execute("DELETE FROM rate_limits")
        except sqlite3.OperationalError:
            pass


_memory_limiter = RateLimiter()
limiter = SQLiteRateLimiter()


def _rate_limits_disabled() -> bool:
    return os.environ.get("DISABLE_RATE_LIMIT", "").strip() in ("1", "true", "yes")


def enforce_rate_limit(
    request: Request,
    bucket: str,
    limit: int,
    window_s: int,
    *,
    ident: str | None = None,
    key_by: Literal["ip", "user"] = "ip",
) -> None:
    """Enforce a sliding-window rate limit for ``bucket`` and attach headers."""
    if _rate_limits_disabled():
        return
    if ident is None:
        if key_by == "user":
            ident = getattr(request.state, "user_id", None) or client_ip(request)
        else:
            ident = client_ip(request)
    res = limiter.check(f"{bucket}:{ident}", limit, window_s)
    existing = getattr(request.state, "rate_limit_headers", None)
    if existing is None or int(existing.get("X-RateLimit-Remaining", "999999")) >= res.remaining:
        request.state.rate_limit_headers = res.headers()
    if not res.allowed:
        raise HTTPException(
            status_code=429,
            detail="too many requests — please slow down and try again later",
            headers=res.headers(),
        )


def rate_limit(
    bucket: str,
    limit: int,
    window_s: int,
    *,
    key_by: Literal["ip", "user"] = "ip",
) -> Callable[[Request], None]:
    """Return a FastAPI dependency enforcing ``limit`` requests per ``window_s``."""

    def _dep(request: Request) -> None:
        enforce_rate_limit(request, bucket, limit, window_s, key_by=key_by)

    return _dep


# ── Server-side validation helpers ────────────────────────────────────────────

MIN_PASSWORD = 8
MAX_PASSWORD = 128

_EMAIL_RE = re.compile(
    r"^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_DATA_IMAGE_RE = re.compile(
    r"^data:image/(png|jpeg|jpg|webp|gif);base64,([A-Za-z0-9+/=]+)$",
    re.ASCII,
)
_BLOCKED_DOC_KEYS = frozenset({"__proto__", "constructor", "prototype"})


def _has_control_chars(value: str, *, allow_newlines: bool = False) -> bool:
    for ch in value:
        code = ord(ch)
        if allow_newlines and ch in ("\n", "\r", "\t"):
            continue
        if code < 0x20 or code == 0x7F:
            return True
    return False


def validate_email(raw: str) -> str:
    """Normalize and strictly validate an email address."""
    if not isinstance(raw, str) or _has_control_chars(raw):
        raise HTTPException(400, "invalid email")
    email = raw.strip().lower()
    if not email or len(email) > 254:
        raise HTTPException(400, "invalid email")
    local, sep, _domain = email.partition("@")
    if not sep or len(local) > 64 or not _EMAIL_RE.match(email):
        raise HTTPException(400, "invalid email")
    return email


def validate_password(pw: str) -> str:
    """Enforce server-side password length and complexity rules."""
    if not isinstance(pw, str):
        raise HTTPException(400, "invalid password")
    if len(pw) < MIN_PASSWORD:
        raise HTTPException(400, f"password must be at least {MIN_PASSWORD} characters")
    if len(pw) > MAX_PASSWORD:
        raise HTTPException(400, f"password must be at most {MAX_PASSWORD} characters")
    if _has_control_chars(pw):
        raise HTTPException(400, "password contains invalid control characters")
    if not pw.strip():
        raise HTTPException(400, "password cannot be blank")
    has_letter = any("a" <= c.lower() <= "z" for c in pw)
    has_digit = any("0" <= c <= "9" for c in pw)
    if not (has_letter and has_digit):
        raise HTTPException(400, "password must include at least one letter and one number")
    return pw


def validate_identifier(value: str, *, field: str = "id", max_len: int = 128) -> str:
    """Validate path/document identifiers against traversal and control chars."""
    if not isinstance(value, str) or not value or len(value) > max_len:
        raise HTTPException(400, f"invalid {field}")
    if value in (".", "..") or ".." in value or "/" in value or "\\" in value or _has_control_chars(value):
        raise HTTPException(400, f"invalid {field}")
    if not _ID_RE.match(value):
        raise HTTPException(400, f"invalid {field}: letters, digits, ., _ and - only")
    return value


def validate_no_crlf(value: str, *, field: str) -> str:
    """Reject CR/LF/NUL and other control characters in single-line fields."""
    if not isinstance(value, str) or _has_control_chars(value):
        raise HTTPException(400, f"invalid {field}")
    return value


def validate_json_document(
    data: Any,
    *,
    max_depth: int = 16,
    max_keys: int = 200,
    max_key_len: int = 128,
    max_bytes: int = 64_000,
    strip_keys: tuple[str, ...] = (),
) -> str:
    """Validate a JSON document's shape, depth, key safety, and serialized size."""
    if not isinstance(data, dict):
        raise HTTPException(400, "document body must be a JSON object")

    cleaned = dict(data)
    for k in strip_keys:
        cleaned.pop(k, None)

    key_count = 0

    def _walk(node: Any, depth: int) -> None:
        nonlocal key_count
        if depth > max_depth:
            raise HTTPException(400, f"document nesting depth exceeds maximum ({max_depth})")
        if isinstance(node, dict):
            for k, v in node.items():
                if not isinstance(k, str) or not k or len(k) > max_key_len:
                    raise HTTPException(400, f"document keys must be 1..{max_key_len} characters")
                if k in _BLOCKED_DOC_KEYS or _has_control_chars(k):
                    raise HTTPException(400, "document contains disallowed key")
                key_count += 1
                if key_count > max_keys:
                    raise HTTPException(400, f"document exceeds maximum key count ({max_keys})")
                _walk(v, depth + 1)
        elif isinstance(node, list):
            for item in node:
                _walk(item, depth + 1)
        elif isinstance(node, float):
            if not math.isfinite(node):
                raise HTTPException(400, "document contains non-finite numbers")
        elif isinstance(node, str):
            if "\x00" in node:
                raise HTTPException(400, "document contains invalid null byte")
        elif node is None or isinstance(node, (bool, int)):
            pass
        else:
            raise HTTPException(400, "document contains unsupported value type")

    _walk(cleaned, 0)
    serialized = json.dumps(cleaned, separators=(",", ":"), allow_nan=False, ensure_ascii=False)
    if len(serialized.encode("utf-8")) > max_bytes:
        raise HTTPException(413, "document too large")
    return serialized


def validate_data_image_uri(uri: str, *, max_bytes: int = 5 * 1024 * 1024) -> str:
    """Validate an inline base64 data:image URI and verify its decoded size."""
    if not isinstance(uri, str) or not uri:
        raise HTTPException(400, "invalid image payload")
    m = _DATA_IMAGE_RE.match(uri)
    if not m:
        raise HTTPException(400, "each image must be a valid data:image/(png|jpeg|webp|gif);base64 URI")
    b64_part = m.group(2)
    try:
        decoded = base64.b64decode(b64_part, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "image contains invalid base64 data")
    if not decoded:
        raise HTTPException(400, "image payload is empty")
    if len(decoded) > max_bytes:
        raise HTTPException(413, f"each image must be under {max_bytes // (1024 * 1024)} MB")
    return uri
