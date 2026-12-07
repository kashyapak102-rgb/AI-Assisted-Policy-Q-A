"""Ingestion pipeline: check -> hash -> parse -> register version -> chunk -> scan -> index."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from app import db
from app.audit import audit
from app.config import ROLES, settings
from app.ingestion.chunker import chunk_blocks
from app.ingestion.parser import check_file_type, parse_file
from app.retrieval.index import INDEX
from app.security.guardrails import scan_chunk_for_injection
from app.security.integrity import sha256_bytes, sha256_text

log = logging.getLogger("ingest")


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "doc"


def _version_key(v: str) -> tuple:
    if v == "unknown":
        return (-1,)
    return tuple(int(x) for x in re.findall(r"\d+", v)) or (-1,)


def recompute_statuses(policy_id: str) -> None:
    """Newest version of a policy is current; older ones are superseded; undated/unversioned = unknown."""
    docs = db.query("SELECT * FROM documents WHERE policy_id=?", (policy_id,))
    if not docs:
        return
    known = [d for d in docs if d["version"] != "unknown" or d["effective_date"] != "unknown"]
    ordered = sorted(known, key=lambda d: (d["effective_date"] if d["effective_date"] != "unknown" else "",
                                           _version_key(d["version"])))
    updates: dict[str, tuple[str, str | None, str | None]] = {}
    for d in docs:
        if d not in known:
            updates[d["doc_id"]] = ("unknown", None, None)
    for i, d in enumerate(ordered):
        prev_id = ordered[i - 1]["doc_id"] if i > 0 else None
        next_id = ordered[i + 1]["doc_id"] if i + 1 < len(ordered) else None
        status = "current" if next_id is None else "superseded"
        updates[d["doc_id"]] = (status, prev_id, next_id)
    with db.tx() as c:
        for d in docs:
            status, sup, sup_by = updates[d["doc_id"]]
            if d["status_locked"]:
                status = d["status"]
            c.execute("UPDATE documents SET status=?, supersedes=?, superseded_by=? WHERE doc_id=?",
                      (status, sup, sup_by, d["doc_id"]))


def ingest_bytes(
    data: bytes,
    file_name: str,
    *,
    title: str | None = None,
    version: str | None = None,
    effective_date: str | None = None,
    policy_id: str | None = None,
    allowed_roles: list[str] | None = None,
    publisher: str | None = None,
    source_note: str | None = None,
    uploaded_by: str = "system",
    sync_index: bool = True,
) -> dict:
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise ValueError(f"File is larger than {settings.max_upload_mb} MB.")
    ext = check_file_type(file_name, data)
    file_hash = sha256_bytes(data)
    dup = db.query_one("SELECT * FROM documents WHERE file_sha256=?", (file_hash,))
    if dup:
        return {"doc_id": dup["doc_id"], "duplicate": True, "title": dup["title"], "version": dup["version"]}

    safe_name = re.sub(r"[^\w.\-]+", "_", Path(file_name).name)
    stored = settings.upload_dir / f"{file_hash[:12]}_{safe_name}"
    stored.write_bytes(data)

    parsed = parse_file(stored)
    title = (title or parsed.title or Path(file_name).stem.replace("_", " ")).strip()
    version = (version or parsed.version or "unknown").strip().lstrip("vV") or "unknown"
    effective_date = (effective_date or parsed.effective_date or "unknown").strip()
    base_title = re.sub(r"\b(v(ersion)?\s*\d+(\.\d+)*)\b", "", title, flags=re.IGNORECASE).strip(" -–:")
    policy_id = slugify(policy_id or base_title)
    roles = [r for r in (allowed_roles or ROLES) if r in ROLES]
    if "admin" not in roles:
        roles.append("admin")
    doc_id = f"{policy_id}-v{slugify(version)}-{file_hash[:6]}"

    chunks = chunk_blocks(parsed.blocks, title)
    if not chunks:
        raise ValueError("No text could be extracted from this file (is it a scanned image?).")

    quarantined = 0
    with db.tx() as c:
        c.execute(
            """INSERT INTO documents(doc_id, policy_id, title, version, effective_date, status, publisher,
               source_note, allowed_roles, file_name, file_type, file_sha256, num_pages, num_chunks, uploaded_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (doc_id, policy_id, title, version, effective_date, "unknown", publisher or "unknown", source_note,
             json.dumps(roles), stored.name, ext.lstrip("."), file_hash, parsed.num_pages, len(chunks), uploaded_by),
        )
        for ch in chunks:
            reason = scan_chunk_for_injection(ch.text)
            quarantined += 1 if reason else 0
            c.execute(
                """INSERT INTO chunks(chunk_id, doc_id, ord, section_path, section_title, page_start, page_end,
                   text, sha256, quarantined, quarantine_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (f"{doc_id}:{ch.ord:04d}", doc_id, ch.ord, ch.section_path, ch.section_title, ch.page_start,
                 ch.page_end, ch.text, sha256_text(ch.text), 1 if reason else 0, reason),
            )
    recompute_statuses(policy_id)
    if sync_index:
        INDEX.sync()
    doc = db.query_one("SELECT * FROM documents WHERE doc_id=?", (doc_id,))
    audit("ingest", uploaded_by, None, {
        "doc_id": doc_id, "title": title, "version": version, "file_sha256": file_hash,
        "chunks": len(chunks), "quarantined_chunks": quarantined, "allowed_roles": roles,
    })
    return {
        "doc_id": doc_id, "duplicate": False, "title": title, "version": version,
        "effective_date": effective_date, "status": doc["status"], "chunks": len(chunks),
        "quarantined_chunks": quarantined, "file_sha256": file_hash, "allowed_roles": roles,
    }


def ingest_path(path: Path, **kw) -> dict:
    return ingest_bytes(path.read_bytes(), path.name, **kw)


def delete_document(doc_id: str, actor: str) -> None:
    doc = db.query_one("SELECT * FROM documents WHERE doc_id=?", (doc_id,))
    if not doc:
        raise ValueError("Document not found.")
    with db.tx() as c:
        c.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
        c.execute("DELETE FROM documents WHERE doc_id=?", (doc_id,))
    recompute_statuses(doc["policy_id"])
    INDEX.sync()
    audit("document_deleted", actor, None, {"doc_id": doc_id, "title": doc["title"], "file_sha256": doc["file_sha256"]})
