"""FastAPI backend. Run: uvicorn app.main:app --port 8000"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from fastapi.responses import JSONResponse

from app import db
from app.audit import audit, get_entry, verify_chain
from app.config import ROLES, settings
from app.ingestion.ingest import delete_document, ingest_bytes
from app.llm.providers import get_provider
from app.qa import pipeline
from app.qa.compare import compare as compare_docs
from app.retrieval import models
from app.retrieval.index import INDEX
from app.security import auth
from app.security.guardrails import prompt_guard

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("api")
STATE: dict = {}


def _rate_key(request: Request) -> str:
    h = request.headers.get("authorization", "")
    if h.lower().startswith("bearer "):
        try:
            return "user:" + str(auth.decode_token(h[7:])["sub"])
        except HTTPException:
            pass
    return "ip:" + (request.client.host if request.client else "unknown")


limiter = Limiter(key_func=_rate_key, default_limits=[])


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.conn()
    STATE["models"] = await asyncio.to_thread(models.warm_up)
    await asyncio.to_thread(prompt_guard.load)
    if settings_auto_seed() and not db.query_one("SELECT doc_id FROM documents LIMIT 1"):
        from scripts.seed import seed_all

        log.info("Empty database: seeding sample policies and demo users...")
        await asyncio.to_thread(seed_all)
    await asyncio.to_thread(INDEX.sync)
    auth.deactivate_leavers()
    auth.blocklist.rebuild()
    task = asyncio.create_task(auth.daily_lwd_job())
    llm = get_provider()
    ok, msg = await asyncio.to_thread(llm.available)
    STATE["llm"] = {"provider": llm.label, "available": ok, "detail": msg,
                    "fallback": settings.llm_fallback_provider}
    log.info("Ready. Models: %s | Prompt guard: %s | LLM: %s", STATE["models"], prompt_guard.backend, STATE["llm"])
    yield
    task.cancel()


def settings_auto_seed() -> bool:
    import os

    return os.getenv("AUTO_SEED", "true").lower() in ("1", "true", "yes")


app = FastAPI(title="Policy Q&A and Compliance Evidence Assistant", version=settings.app_version, lifespan=lifespan)
app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)


@app.exception_handler(RateLimitExceeded)
async def _rl(request: Request, exc: RateLimitExceeded):
    return JSONResponse({"detail": f"Rate limit exceeded ({settings.rate_limit}). Please wait a moment."}, 429)


# ---------------------------------------------------------------- schemas
class LoginIn(BaseModel):
    email: str
    password: str


class RegisterIn(BaseModel):
    email: str
    name: str
    password: str


class AskIn(BaseModel):
    question: str = Field(..., min_length=2, max_length=4000)


class CompareIn(BaseModel):
    doc_a: str
    doc_b: str
    topic: str | None = None


class FeedbackIn(BaseModel):
    request_id: str
    rating: int = Field(..., ge=-1, le=1)
    note: str | None = Field(None, max_length=2000)


class LwdIn(BaseModel):
    last_working_day: str | None = None


class RoleIn(BaseModel):
    role: str


# ---------------------------------------------------------------- health
@app.get("/health")
def health():
    return {
        "status": "ok", "version": settings.app_version, "documents": len(db.query("SELECT doc_id FROM documents")),
        "chunks": len(INDEX.chunks), "models": STATE.get("models"), "prompt_guard": prompt_guard.backend,
        "llm": STATE.get("llm"), "prompt_version": settings.prompt_version,
    }


# ---------------------------------------------------------------- auth
@app.post("/auth/login")
@limiter.limit(settings.login_rate_limit)
def login(request: Request, body: LoginIn):
    return auth.login(body.email, body.password)


@app.post("/auth/register")
@limiter.limit("5/minute")
def register(request: Request, body: RegisterIn):
    uid = auth.create_user(body.email, body.name, body.password, "employee")
    audit("register", body.email.lower(), "employee", {"user_id": uid})
    return {"id": uid, "role": "employee"}


@app.get("/auth/me")
def me(user: dict = Depends(auth.current_user)):
    row = db.query_one("SELECT * FROM users WHERE id=?", (user["id"],))
    return auth.public_user(row)


# ---------------------------------------------------------------- ask / compare
@app.post("/ask")
@limiter.limit(settings.rate_limit)
async def ask(request: Request, body: AskIn, background: BackgroundTasks, user: dict = Depends(auth.current_user)):
    res = await pipeline.ask(body.question, user)
    background.add_task(audit, "ask", user["email"], user["role"], pipeline.audit_payload(res))
    return res


@app.post("/compare")
@limiter.limit(settings.rate_limit)
def compare(request: Request, body: CompareIn, background: BackgroundTasks, user: dict = Depends(auth.current_user)):
    docs = {d["doc_id"]: d for d in pipeline._visible_docs(user["role"])}
    if body.doc_a not in docs or body.doc_b not in docs:
        raise HTTPException(404, "Document not found.")
    res = compare_docs(body.topic or "", user["role"], docs[body.doc_a], docs[body.doc_b], topic=body.topic or "")
    background.add_task(audit, "compare", user["email"], user["role"], {
        "doc_a": body.doc_a, "doc_b": body.doc_b, "topic": body.topic, "rows": len(res["rows"]),
        "cited": [x for r in res["rows"] for x in (r["chunk_a"], r["chunk_b"])], "model": res["model"]})
    return res


# ---------------------------------------------------------------- documents
@app.get("/documents")
def documents(user: dict = Depends(auth.current_user)):
    out = []
    for d in pipeline._visible_docs(user["role"]):
        d = dict(d)
        d["allowed_roles"] = json.loads(d["allowed_roles"])
        d["quarantined_chunks"] = db.query_one(
            "SELECT COUNT(*) n FROM chunks WHERE doc_id=? AND quarantined=1", (d["doc_id"],))["n"]
        out.append(d)
    return sorted(out, key=lambda d: (d["title"], d["version"]))


@app.get("/documents/{doc_id}/file")
def document_file(doc_id: str, user: dict = Depends(auth.current_user)):
    docs = {d["doc_id"]: d for d in pipeline._visible_docs(user["role"])}
    if doc_id not in docs:
        raise HTTPException(404, "Document not found.")
    path = settings.upload_dir / docs[doc_id]["file_name"]
    return FileResponse(path, filename=docs[doc_id]["file_name"].split("_", 1)[-1])


@app.get("/documents/{doc_id}/chunks")
def document_chunks(doc_id: str, user: dict = Depends(auth.current_user)):
    docs = {d["doc_id"]: d for d in pipeline._visible_docs(user["role"])}
    if doc_id not in docs:
        raise HTTPException(404, "Document not found.")
    return db.query("SELECT chunk_id, ord, section_path, page_start, page_end, sha256, quarantined, "
                    "quarantine_reason, text FROM chunks WHERE doc_id=? ORDER BY ord", (doc_id,))


@app.post("/ingest")
async def ingest(
    file: UploadFile = File(...),
    title: str | None = Form(None),
    version: str | None = Form(None),
    effective_date: str | None = Form(None),
    policy_id: str | None = Form(None),
    allowed_roles: str | None = Form(None),
    publisher: str | None = Form(None),
    user: dict = Depends(auth.require_roles("admin")),
):
    data = await file.read()
    roles = [r.strip() for r in allowed_roles.split(",")] if allowed_roles else ROLES
    try:
        return await asyncio.to_thread(
            ingest_bytes, data, file.filename or "upload.txt", title=title or None, version=version or None,
            effective_date=effective_date or None, policy_id=policy_id or None, allowed_roles=roles,
            publisher=publisher or None, uploaded_by=user["email"])
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/documents/{doc_id}")
def remove_document(doc_id: str, user: dict = Depends(auth.require_roles("admin"))):
    try:
        delete_document(doc_id, user["email"])
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"deleted": doc_id}


# ---------------------------------------------------------------- feedback
@app.post("/feedback")
def feedback(body: FeedbackIn, user: dict = Depends(auth.current_user)):
    row = db.query_one("SELECT id FROM audit_log WHERE event='ask' AND json_extract(payload,'$.request_id')=?",
                       (body.request_id,))
    if not row:
        raise HTTPException(404, "Answer not found in the audit log yet; try again in a second.")
    db.execute("INSERT INTO feedback(audit_id, reviewer, rating, note) VALUES (?,?,?,?)",
               (row["id"], user["email"], body.rating, body.note))
    audit("feedback", user["email"], user["role"], {"audit_id": row["id"], "rating": body.rating, "note": body.note})
    return {"ok": True, "audit_id": row["id"]}


# ---------------------------------------------------------------- audit
def _redact_for(entry: dict, role: str) -> dict:
    """Viewers only see answers whose cited documents their role may read."""
    p = entry["payload"]
    if isinstance(p, str):
        p = json.loads(p)
    ids = [c["chunk_id"] for c in p.get("cited", []) or []] if isinstance(p.get("cited"), list) else []
    ids = [i if isinstance(i, str) else i.get("chunk_id") for i in ids]
    blocked = [i for i in ids if i in INDEX.chunks and role != "admin"
               and role not in json.loads(INDEX.chunks[i]["allowed_roles"])]
    if blocked:
        p = dict(p)
        p["answer"] = "[redacted: this answer cites documents outside your role]"
        p["answer_with_ids"] = None
    entry["payload"] = p
    return entry


@app.get("/audit")
def audit_list(limit: int = 100, event: str | None = None,
               user: dict = Depends(auth.require_roles("auditor", "admin"))):
    sql = "SELECT * FROM audit_log"
    params: list = []
    if event:
        sql += " WHERE event=?"
        params.append(event)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(min(limit, 1000))
    rows = db.query(sql, params)
    fb = {r["audit_id"]: r for r in db.query("SELECT * FROM feedback")}
    out = []
    for r in rows:
        r["payload"] = json.loads(r["payload"])
        r = _redact_for(r, user["role"])
        if r["id"] in fb:
            r["feedback"] = {k: fb[r["id"]][k] for k in ("rating", "note", "reviewer", "ts")}
        out.append(r)
    return out


@app.get("/audit/verify")
def audit_verify(user: dict = Depends(auth.require_roles("auditor", "admin"))):
    return verify_chain()


@app.post("/audit/{audit_id}/replay")
def audit_replay(audit_id: int, user: dict = Depends(auth.require_roles("auditor", "admin"))):
    e = get_entry(audit_id)
    if not e or e["event"] != "ask":
        raise HTTPException(404, "No answer with that audit id.")
    e = _redact_for(e, user["role"])
    if e["payload"]["answer"].startswith("[redacted"):
        raise HTTPException(403, "This answer cites documents outside your role.")
    result = pipeline.replay(e, user["role"])
    audit("replay", user["email"], user["role"], {"audit_id": audit_id, "exact_match": result.get("exact_match"),
                                                 "similarity": result.get("similarity")})
    return result


# ---------------------------------------------------------------- admin / HR
@app.get("/admin/users")
def users(user: dict = Depends(auth.require_roles("hr", "admin"))):
    return [auth.public_user(u) for u in db.query("SELECT * FROM users ORDER BY email")]


@app.put("/admin/users/{user_id}/lwd")
def set_lwd(user_id: int, body: LwdIn, user: dict = Depends(auth.require_roles("hr", "admin"))):
    try:
        return auth.set_lwd(user_id, body.last_working_day or None, user)
    except ValueError:
        raise HTTPException(400, "Date must be YYYY-MM-DD.")


@app.put("/admin/users/{user_id}/role")
def set_role(user_id: int, body: RoleIn, user: dict = Depends(auth.require_roles("admin"))):
    return auth.set_role(user_id, body.role, user)


# ---------------------------------------------------------------- evaluation
@app.get("/eval/runs")
def eval_runs(user: dict = Depends(auth.require_roles("auditor", "admin"))):
    rows = db.query("SELECT id, ts, build, llm, summary FROM eval_runs ORDER BY id DESC LIMIT 50")
    for r in rows:
        r["summary"] = json.loads(r["summary"])
    return rows


@app.get("/eval/runs/{run_id}")
def eval_run(run_id: int, user: dict = Depends(auth.require_roles("auditor", "admin"))):
    r = db.query_one("SELECT * FROM eval_runs WHERE id=?", (run_id,))
    if not r:
        raise HTTPException(404, "Run not found.")
    r["summary"], r["details"] = json.loads(r["summary"]), json.loads(r["details"])
    return r
