"""Append-only, hash-chained audit log.

Each row stores the hash of the previous row, so editing or deleting any row breaks the chain.
Payloads never contain restricted passage text: only chunk ids, hashes and PII-masked questions.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any

from app import db
from app.security.integrity import canonical_json, sha256_text

GENESIS = "0" * 64
_chain_lock = threading.Lock()


def _row_hash(ts: str, event: str, user_email: str | None, role: str | None, payload: str, prev_hash: str) -> str:
    return sha256_text(canonical_json([ts, event, user_email, role, payload, prev_hash]))


def audit(event: str, user_email: str | None, role: str | None, payload: dict[str, Any]) -> int:
    with _chain_lock:
        last = db.query_one("SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1")
        prev = last["row_hash"] if last else GENESIS
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        p = canonical_json(payload)
        h = _row_hash(ts, event, user_email, role, p, prev)
        return db.execute(
            "INSERT INTO audit_log(ts, event, user_email, role, payload, prev_hash, row_hash) VALUES (?,?,?,?,?,?,?)",
            (ts, event, user_email, role, p, prev, h),
        )


def verify_chain() -> dict[str, Any]:
    rows = db.query("SELECT * FROM audit_log ORDER BY id")
    prev = GENESIS
    for r in rows:
        if r["prev_hash"] != prev:
            return {"ok": False, "rows": len(rows), "broken_at": r["id"], "reason": "prev_hash mismatch"}
        if _row_hash(r["ts"], r["event"], r["user_email"], r["role"], r["payload"], r["prev_hash"]) != r["row_hash"]:
            return {"ok": False, "rows": len(rows), "broken_at": r["id"], "reason": "row content changed"}
        prev = r["row_hash"]
    return {"ok": True, "rows": len(rows), "head_hash": prev}


def get_entry(audit_id: int) -> dict[str, Any] | None:
    r = db.query_one("SELECT * FROM audit_log WHERE id=?", (audit_id,))
    if r:
        r["payload"] = json.loads(r["payload"])
    return r
