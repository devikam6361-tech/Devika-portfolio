"""Generic per-user JSON document store.

    GET    /api/c/{col}?sort=-updated&limit=200   list
    POST   /api/c/{col}                            create (id assigned if absent) → 201
    GET    /api/c/{col}/{id}
    PUT    /api/c/{col}/{id}                       full replace of the body
    DELETE /api/c/{col}/{id}                       → 204
    GET    /api/export                             every collection of the signed-in user

Every route requires a signed-in user and only ever touches that user's rows.
Documents are free-form JSON objects; `id`, `_created`, `_updated` are managed
by the server and returned on every document.

Collection names starting with ``_`` are RESERVED for the platform services
(``_uploads``, ``_payments``, …): their rows are written only by server code
(``services/*.py``) and read through those services' own routes. /api/c refuses
them outright — a hand-written ``_uploads`` row could point at another user's
storage key, a hand-written ``_payments`` row could pose as a paid order.
/api/export still includes the signed-in user's own reserved rows (read-only).
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from auth import current_user, rate_limit_user
from db import db, now
from security import validate_identifier, validate_json_document

router = APIRouter(prefix="/api")

_MAX_BODY_CHARS = 64_000
_COL_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SORTABLE = {"updated", "created"}
_VALID_SORTS = {"updated", "-updated", "created", "-created"}
_MANAGED = ("id", "_created", "_updated")


def _check_col(col: str) -> None:
    if not _COL_RE.match(col):
        raise HTTPException(400, "collection name: letters, digits, _ and - only")
    if col.startswith("_"):
        raise HTTPException(400, "collection names starting with _ are reserved")


def _dump(body: dict[str, Any]) -> str:
    return validate_json_document(
        body,
        max_depth=16,
        max_keys=200,
        max_key_len=128,
        max_bytes=_MAX_BODY_CHARS,
        strip_keys=_MANAGED,
    )


def _doc(row) -> dict[str, Any]:
    d = json.loads(row["body"])
    d["id"] = row["id"]
    d["_created"] = row["created"]
    d["_updated"] = row["updated"]
    return d


def _get(conn, user: dict, col: str, doc_id: str):
    row = conn.execute(
        "SELECT * FROM docs WHERE owner = ? AND col = ? AND id = ?",
        (user["id"], col, doc_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "not found")
    return row


@router.get("/c/{col}", dependencies=[Depends(rate_limit_user("docs_read", 120, 60))])
def list_docs(
    col: str,
    sort: str = "-updated",
    limit: int = Query(200, ge=1, le=1000),
    user: dict = Depends(current_user),
) -> list[dict[str, Any]]:
    _check_col(col)
    if sort not in _VALID_SORTS:
        raise HTTPException(400, f"sort must be one of {sorted(_SORTABLE)} (prefix - for descending)")
    desc = sort.startswith("-")
    field = sort.lstrip("-")
    with db() as conn:
        rows = conn.execute(
            f"SELECT * FROM docs WHERE owner = ? AND col = ? "
            f"ORDER BY {field} {'DESC' if desc else 'ASC'}, rowid {'DESC' if desc else 'ASC'} LIMIT ?",
            (user["id"], col, limit),
        ).fetchall()
    return [_doc(r) for r in rows]


@router.post("/c/{col}", status_code=201, dependencies=[Depends(rate_limit_user("docs_write", 60, 60))])
def create_doc(col: str, body: dict[str, Any], user: dict = Depends(current_user)) -> dict[str, Any]:
    _check_col(col)
    if not isinstance(body, dict):
        raise HTTPException(400, "document body must be a JSON object")
    raw_id = body.get("id")
    if raw_id is not None and raw_id != "":
        if not isinstance(raw_id, str):
            raise HTTPException(400, "document id must be a string")
        doc_id = validate_identifier(raw_id, field="id")
    else:
        doc_id = uuid.uuid4().hex
    payload = _dump(body)
    t = now()
    conflict = False
    with db() as conn:
        if conn.execute(
            "SELECT 1 FROM docs WHERE owner = ? AND col = ? AND id = ?", (user["id"], col, doc_id)
        ).fetchone():
            conflict = True
        else:
            conn.execute(
                "INSERT INTO docs (col, id, owner, body, created, updated) VALUES (?,?,?,?,?,?)",
                (col, doc_id, user["id"], payload, t, t),
            )
            row = _get(conn, user, col, doc_id)
    if conflict:
        raise HTTPException(409, "a document with that id already exists")
    return _doc(row)


@router.get("/c/{col}/{doc_id}", dependencies=[Depends(rate_limit_user("docs_read", 120, 60))])
def get_doc(col: str, doc_id: str, user: dict = Depends(current_user)) -> dict[str, Any]:
    _check_col(col)
    doc_id = validate_identifier(doc_id, field="id")
    with db() as conn:
        return _doc(_get(conn, user, col, doc_id))


@router.put("/c/{col}/{doc_id}", dependencies=[Depends(rate_limit_user("docs_write", 60, 60))])
def put_doc(col: str, doc_id: str, body: dict[str, Any], user: dict = Depends(current_user)) -> dict[str, Any]:
    _check_col(col)
    doc_id = validate_identifier(doc_id, field="id")
    payload = _dump(body)
    not_found = False
    with db() as conn:
        cur = conn.execute(
            "UPDATE docs SET body = ?, updated = ? WHERE owner = ? AND col = ? AND id = ?",
            (payload, now(), user["id"], col, doc_id),
        )
        if cur.rowcount == 0:
            not_found = True
        else:
            row = _get(conn, user, col, doc_id)
    if not_found:
        raise HTTPException(404, "not found")
    return _doc(row)


@router.delete("/c/{col}/{doc_id}", status_code=204, dependencies=[Depends(rate_limit_user("docs_write", 60, 60))])
def delete_doc(col: str, doc_id: str, user: dict = Depends(current_user)) -> Response:
    _check_col(col)
    doc_id = validate_identifier(doc_id, field="id")
    deleted = 0
    with db() as conn:
        cur = conn.execute(
            "DELETE FROM docs WHERE owner = ? AND col = ? AND id = ?", (user["id"], col, doc_id)
        )
        deleted = cur.rowcount
    if deleted == 0:
        raise HTTPException(404, "not found")
    return Response(status_code=204)


@router.get("/export", dependencies=[Depends(rate_limit_user("docs_export", 10, 60))])
def export_all(user: dict = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM docs WHERE owner = ? ORDER BY col, created, rowid", (user["id"],)
        ).fetchall()
    collections: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        collections.setdefault(r["col"], []).append(_doc(r))
    return {"exported": now(), "user": user["email"], "collections": collections}
