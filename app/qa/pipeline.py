"""The question-answering pipeline (Figure 1 of the architecture, online lane)."""
from __future__ import annotations

import asyncio
import re
import json
import time
import uuid
from difflib import SequenceMatcher
from functools import lru_cache

from app import db
from app.config import settings
from app.llm.providers import get_provider
from app.qa import evidence as evidence_mod
from app.qa.compare import compare, resolve_targets
from app.qa.generator import generate, render_citations
from app.qa.retrieve import retrieve
from app.qa.router import route
from app.qa.text import cite_label, shorten, strip_pii_context
from app.qa.verifier import confidence, verify, version_warnings
from app.retrieval.index import INDEX
from app.security.guardrails import DISCLAIMER, check_input, leaks_restricted, mask_pii
from app.security.integrity import answer_receipt, sha256_text


def _visible_docs(role: str) -> list[dict]:
    docs = db.query("SELECT * FROM documents")
    return [d for d in docs if role == "admin" or role in json.loads(d["allowed_roles"])]


@lru_cache(maxsize=16)
def _restricted_texts(generation: int, role: str) -> tuple[str, ...]:
    return tuple(c["text"] for c in INDEX.chunks.values()
                 if role != "admin" and role not in json.loads(c["allowed_roles"]))


def _version_target(r, docs: list[dict]) -> tuple[str, ...] | None:
    """If the question names a policy and a version (or 'old/previous'), search only that version."""
    if r.kind != "direct" or not r.policy_ids or not r.include_superseded:
        return None
    fam = [d for d in docs if d["policy_id"] == r.policy_ids[0]]
    if r.versions:
        sel = [d["doc_id"] for d in fam if d["version"].split(".")[0] == r.versions[0].split(".")[0]]
    else:
        sel = [d["doc_id"] for d in fam if d["status"] == "superseded"]
    return tuple(sel) or None


def _citation(e: dict, n: int) -> dict:
    row = db.query_one("SELECT text, sha256 FROM chunks WHERE chunk_id=?", (e["chunk_id"],))
    return {
        "n": n, "label": cite_label(e), "chunk_id": e["chunk_id"], "doc_id": e["doc_id"], "title": e["title"],
        "version": e["version"], "effective_date": e["effective_date"], "status": e["status"],
        "section": e["section_path"], "page_start": e.get("page_start"), "page_end": e.get("page_end"),
        "text": e["text"], "sha256": e["sha256"], "score": e.get("score"),
        "hash_verified": bool(row and sha256_text(row["text"]) == e["sha256"]),
    }


def _abstain_message(ev: list[dict], reason: str, question: str = "") -> str:
    where = ""
    if ev:
        titles = []
        for e in ev:
            if e["title"] not in titles:
                titles.append(e["title"])
        where = f" The closest material is in {', '.join(titles[:2])}, but it does not answer this question."
    m = re.search(r"\b(exception|leave|travel|expense|security|remote work|equipment|vendor)s?\b", question, re.I)
    target = f"the {m.group(1).lower()} policy" if m else "the relevant policy"
    return (f"The supplied documents do not establish that. {reason}{where} "
            f"Please check {target} or ask the policy owner.")


def _follow_ups(cited: list[dict], role: str, question: str) -> list[str]:
    out = []
    for c in cited[:2]:
        sibs = [x for x in INDEX.chunks.values() if x["doc_id"] == c["doc_id"] and x["chunk_id"] != c["chunk_id"]
                and not x["quarantined"]]
        sibs.sort(key=lambda x: abs(x["ord"] - c["ord"]))
        sibs = [x for x in sibs if not x["section_title"].startswith("(") and len(x["section_title"]) > 4]
        for s in sibs[:3]:
            q = f"What does {c['title']} say about {s['section_title'].lstrip('0123456789. ')}?"
            if q not in out and s["section_title"].lower() not in question.lower():
                out.append(q)
    return out[:3]


def _base(question_masked: str, user: dict) -> dict:
    return {
        "request_id": uuid.uuid4().hex, "question": question_masked, "role": user["role"], "type": "answer",
        "answer": "", "citations": [], "confidence": None, "warnings": [], "conflicts": [], "follow_ups": [],
        "missing": None, "receipt": None, "model": None, "prompt_version": settings.prompt_version,
        "disclaimer": DISCLAIMER, "comparison": None, "route": None, "dropped_claims": [], "notes": [],
        "closest_passages": [], "latency_ms": {}, "verification": None,
    }


async def ask(question: str, user: dict) -> dict:
    t0 = time.perf_counter()
    role = user["role"]
    masked, pii = mask_pii(question)
    res = _base(masked, user)
    if pii:
        res["notes"].append(f"Personal data was masked before processing: {', '.join(pii)}.")
    docs = _visible_docs(role)
    rq = strip_pii_context(masked) or masked  # retrieval query without masked personal data
    r = route(rq, docs)
    res["route"] = r.kind
    lat = res["latency_ms"]
    lat["route"] = round((time.perf_counter() - t0) * 1000, 1)

    # input guard runs in parallel with retrieval
    t1 = time.perf_counter()
    guard_task = asyncio.to_thread(check_input, question)
    retr_query = rq
    if r.kind == "ambiguous":  # widen the search so the clarifying question can offer real options
        retr_query = rq + " " + " ".join(sorted(_generic_words(rq))) + " up to maximum per"
    retr_task = asyncio.to_thread(retrieve, retr_query, role, r.include_superseded, _version_target(r, docs))
    guard, ev = await asyncio.gather(guard_task, retr_task)
    lat["guard_and_retrieval"] = round((time.perf_counter() - t1) * 1000, 1)
    res["guard_backend"] = guard.backend
    res["retrieved"] = [{"chunk_id": e["chunk_id"], "score": e["score"], "sha256": e["sha256"]} for e in ev]

    if not guard.ok:
        res.update(type="blocked", answer=f"This request was blocked by the input guardrails: {guard.reason} "
                                          f"Please rephrase your question about the policies.")
        res["retrieved"] = []
        return _finish(res, t0)

    if r.kind == "out_of_scope":
        if r.reason == "decision":
            msg = ("I can't approve requests or give a compliance decision. I can show what the policies say; "
                   "try asking, for example, what the policy requires for this kind of request.")
        else:
            msg = "That question is outside the indexed policy documents, so I can't answer it from them."
        res.update(type="abstain", answer=msg, missing="The question is not about the indexed policies.")
        return _finish(res, t0)

    if r.kind == "ambiguous":
        opts = []
        word = sorted(_generic_words(rq))[0]
        for e in ev[:6]:
            sec = e["section_title"].lstrip("0123456789. ")
            if sec.startswith("(") or len(sec) < 4:
                continue
            o = f"What is the {word} for {sec.lower()} in the {e['title']}?"
            if o not in opts:
                opts.append(o)
        res.update(type="clarify",
                   answer="Your question could refer to several policies. Which one do you mean?"
                   if opts else "Could you say which policy or topic you mean?",
                   follow_ups=opts[:3], missing="The question does not name a policy or topic.")
        return _finish(res, t0)

    if r.kind == "comparison":
        targets = resolve_targets(masked, role, r.policy_ids, r.versions)
        if targets:
            t2 = time.perf_counter()
            cmp = await asyncio.to_thread(compare, masked, role, targets[0], targets[1])
            lat["compare"] = round((time.perf_counter() - t2) * 1000, 1)
            res.update(type="comparison", comparison=cmp, answer=cmp["summary"], model=cmp["model"])
            cited_ids = [x for row in cmp["rows"] for x in (row["chunk_a"], row["chunk_b"])]
            cited = [INDEX.chunks[c] for c in dict.fromkeys(cited_ids) if c in INDEX.chunks]
            res["citations"] = [_citation(c, i + 1) for i, c in enumerate(cited)]
            res["confidence"] = 90 if cmp["rows"] else 30
            return _finish(res, t0)

    # direct question
    rep = evidence_mod.check(rq, ev)
    res["closest_passages"] = [cite_label(e) for e in ev[:3]]
    if not rep.sufficient:
        res.update(type="abstain", answer=_abstain_message(ev, rep.reason, rq), missing=rep.reason,
                   confidence=int(100 * rep.top_score * 0.5))
        return _finish(res, t0)

    use = ev[: settings.top_k_final]
    t3 = time.perf_counter()
    reply, model, fb_note = await asyncio.to_thread(generate, rq if rq != masked else masked, use)
    lat["generation"] = round((time.perf_counter() - t3) * 1000, 1)
    res["model"] = model
    if fb_note:
        res["notes"].append(fb_note)
    if reply.get("abstain") and not reply.get("answer"):
        why = reply.get("missing") or "The passages do not contain this information."
        res.update(type="abstain", answer=_abstain_message(ev, why, rq), missing=why, confidence=20)
        return _finish(res, t0)

    t4 = time.perf_counter()
    ver = await asyncio.to_thread(verify, str(reply.get("answer", "")), use)
    lat["verification"] = round((time.perf_counter() - t4) * 1000, 1)
    res["dropped_claims"] = ver.dropped
    res["verification"] = {"pass_rate": round(ver.pass_rate, 3), "kept": len(ver.kept), "dropped": len(ver.dropped),
                           "hash_ok": ver.hash_ok}
    if not ver.kept or not ver.cited_idx:
        res.update(type="abstain", answer=_abstain_message(ev, "No sentence of the draft answer could be verified "
                                                              "against the cited passages."),
                   missing="Verified supporting passage.", confidence=15)
        return _finish(res, t0)
    if not ver.hash_ok:
        res["warnings"].append({"type": "integrity", "message": "A passage hash did not match its ingestion hash."})

    answer_p, cited = compose_answer(ver, use)
    conflict = bool(rep.conflicts)
    weak = rep.status_note is not None
    conf = confidence(rep.top_score, rep.coverage, ver.pass_rate, conflict, weak)
    res["confidence"] = conf
    if conf < settings.confidence_tau and not conflict:
        res.update(type="abstain", answer=_abstain_message(ev, f"Confidence {conf}/100 is below the threshold."),
                   missing="Stronger supporting evidence.")
        return _finish(res, t0)

    res["answer"] = render_citations(answer_p, cited)
    res["answer_with_ids"] = answer_p
    res["citations"] = [_citation(c, i + 1) for i, c in enumerate(cited)]
    if rep.status_note:
        res["warnings"].append({"type": "version_status", "message": rep.status_note})
    res["warnings"].extend(version_warnings(cited, role))
    if conflict:
        for cf in rep.conflicts:
            a, b = INDEX.chunks[cf["a"]["chunk_id"]], INDEX.chunks[cf["b"]["chunk_id"]]
            res["conflicts"].append({
                "message": "These current documents give different answers. Both are shown; ask the policy owners "
                           "which one applies.",
                "a": {"label": cite_label(a), "text": cf["a"]["sentence"], "chunk_id": a["chunk_id"]},
                "b": {"label": cite_label(b), "text": cf["b"]["sentence"], "chunk_id": b["chunk_id"]},
                "kind": cf["kind"],
            })
            for c in (a, b):
                if c["chunk_id"] not in [x["chunk_id"] for x in cited]:
                    cited.append(c)
        res["citations"] = [_citation(c, i + 1) for i, c in enumerate(cited)]
        res["type"] = "conflict"
    fu = [q for q in (reply.get("follow_ups") or []) if isinstance(q, str) and 8 < len(q) < 160][:2]
    res["follow_ups"] = fu or _follow_ups(cited, role, masked)
    return _finish(res, t0)


def compose_answer(ver, use: list[dict]) -> tuple[str, list[dict]]:
    """Renumber [P#] to the passages actually cited and drop repeated citations on consecutive sentences."""
    import re as _re

    remap = {old: new for new, old in enumerate(ver.cited_idx)}
    cited = [use[i] for i in ver.cited_idx]
    sents = [_re.sub(r"\[P(\d+)\]", lambda m: f"[P{remap.get(int(m.group(1)) - 1, -1) + 1}]", k["sentence"])
             for k in ver.kept]
    for i in range(len(sents) - 1):
        ci, cn = _re.findall(r"\[P\d+\]", sents[i]), _re.findall(r"\[P\d+\]", sents[i + 1])
        if ci and ci == cn:
            sents[i] = _re.sub(r"\s*\[P\d+\]", "", sents[i])
    return " ".join(sents), cited


def _generic_words(q: str) -> set[str]:
    from app.qa.router import GENERIC
    from app.retrieval.models import content_terms

    g = content_terms(q) & GENERIC - {"policy", "policies", "much", "many", "long", "get", "need", "say", "says"}
    return g or {"rule"}


def _finish(res: dict, t0: float) -> dict:
    """Output guardrails: leak check, PII redaction, receipt."""
    role = res["role"]
    restricted = _restricted_texts(INDEX.generation, role)
    if res["answer"] and leaks_restricted(res["answer"], list(restricted)):
        res.update(type="blocked", answer="The answer was withheld because it matched restricted content.",
                   citations=[], comparison=None)
    allowed_ids = {c["chunk_id"] for c in INDEX.chunks.values()
                   if role == "admin" or role in json.loads(c["allowed_roles"])}
    if any(c["chunk_id"] not in allowed_ids for c in res["citations"]):
        res.update(type="blocked", answer="The answer was withheld by the access-control leak check.", citations=[])
    res["answer"], _ = mask_pii(res["answer"])
    hashes = [c["sha256"] for c in res["citations"]]
    res["receipt"] = answer_receipt(res["answer"], hashes, res.get("model") or "none", res["prompt_version"])
    res["latency_ms"]["total"] = round((time.perf_counter() - t0) * 1000, 1)
    return res


def audit_payload(res: dict) -> dict:
    return {
        "request_id": res["request_id"], "question": res["question"], "route": res["route"], "type": res["type"],
        "retrieved": res.get("retrieved", []),
        "cited": [{"chunk_id": c["chunk_id"], "sha256": c["sha256"]} for c in res["citations"]],
        "answer": res["answer"], "answer_with_ids": res.get("answer_with_ids"),
        "confidence": res["confidence"], "warnings": [w["type"] for w in res["warnings"]],
        "conflicts": len(res["conflicts"]), "model": res["model"], "prompt_version": res["prompt_version"],
        "receipt": res["receipt"], "latency_ms": res["latency_ms"], "verification": res.get("verification"), "guard_backend": res.get("guard_backend"),
        "comparison_docs": [res["comparison"]["doc_a"]["doc_id"], res["comparison"]["doc_b"]["doc_id"]]
        if res.get("comparison") else None,
    }


# ---------------------------------------------------------------- replay
def replay(entry: dict, viewer_role: str) -> dict:
    """Re-run an answer from its logged chunk ids, model and prompt version (no new retrieval)."""
    p = entry["payload"]
    if p.get("type") not in ("answer", "conflict"):
        return {"replayable": False, "reason": f"Entry type '{p.get('type')}' has no generated answer to replay."}
    ids = [r["chunk_id"] for r in p.get("retrieved", [])][: settings.top_k_final]
    ev, hash_report = [], []
    for cid in ids:
        row = db.query_one("""SELECT c.*, d.title, d.version, d.effective_date, d.status, d.policy_id,
                              d.allowed_roles, d.publisher FROM chunks c JOIN documents d ON d.doc_id=c.doc_id
                              WHERE chunk_id=?""", (cid,))
        logged = next((r["sha256"] for r in p["retrieved"] if r["chunk_id"] == cid), None)
        if not row:
            hash_report.append({"chunk_id": cid, "status": "missing"})
            continue
        ok = sha256_text(row["text"]) == logged
        hash_report.append({"chunk_id": cid, "status": "unchanged" if ok else "CHANGED"})
        row["score"] = next((r["score"] for r in p["retrieved"] if r["chunk_id"] == cid), 0)
        ev.append(row)
    logged_model = p.get("model") or "extractive"
    prov_name = logged_model.split(":")[0]
    provider = get_provider(prov_name)
    if ":" in logged_model:
        provider.model = logged_model.split(":", 1)[1]
    q = strip_pii_context(p["question"]) or p["question"]
    reply, model, note = generate(q, ev, provider)
    ver = verify(str(reply.get("answer", "")), ev)
    ans_p, cited = compose_answer(ver, ev)
    if p.get("type") == "conflict":
        for cf in evidence_mod.check(q, ev).conflicts:
            for cid in (cf["a"]["chunk_id"], cf["b"]["chunk_id"]):
                if cid not in [c["chunk_id"] for c in cited]:
                    cited.append(next(e for e in ev if e["chunk_id"] == cid))
    answer = mask_pii(render_citations(ans_p, cited))[0]
    receipt = answer_receipt(answer, [c["sha256"] for c in cited], model, p["prompt_version"])
    sim = SequenceMatcher(None, answer, p["answer"]).ratio()
    return {
        "replayable": True, "original_answer": p["answer"], "replayed_answer": answer,
        "original_receipt": p["receipt"], "replayed_receipt": receipt, "exact_match": receipt == p["receipt"],
        "similarity": round(sim, 3), "model": model, "prompt_version": p["prompt_version"],
        "prompt_version_matches": p["prompt_version"] == settings.prompt_version,
        "chunk_hashes": hash_report, "note": note,
    }


def shorten_for_log(text: str) -> str:
    return shorten(text, 200)
