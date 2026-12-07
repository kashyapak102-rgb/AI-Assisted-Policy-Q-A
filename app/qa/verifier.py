"""Citation verification, confidence score and superseded-version warnings.

For every sentence of the draft answer:
  1. each cited passage must exist in the evidence given to the model;
  2. the passage text must still hash to the SHA-256 stored at ingestion;
  3. the passage must support the sentence (NLI entailment, or exact number + term match).
Unsupported sentences are dropped. Confidence = reranker score, evidence coverage and pass rate.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app import db
from app.config import settings
from app.qa.text import attach_citations, cite_label, norm_section, shorten, split_sentences
from app.retrieval.models import lexical_coverage, nli, numbers_in
from app.security.integrity import sha256_text

CITE_RE = re.compile(r"\[P(\d+)\]")
HEDGE_RE = re.compile(r"\b(do(es)? not (say|state|establish|specify|mention)|not (stated|specified|covered)|"
                      r"no (information|passage)|conflict|disagree|older version|superseded)\b", re.IGNORECASE)


@dataclass
class Verification:
    kept: list[dict] = field(default_factory=list)       # {"sentence", "cites": [idx], "support": float}
    dropped: list[dict] = field(default_factory=list)
    pass_rate: float = 0.0
    hash_ok: bool = True
    cited_idx: list[int] = field(default_factory=list)


def _windows(text: str, size: int = 3) -> list[str]:
    s = split_sentences(text)
    if len(s) <= size:
        return [" ".join(s)] if s else [text]
    return [" ".join(s[i:i + size]) for i in range(0, len(s) - size + 1)]


def _support(sentence: str, passage: str) -> float:
    clean = CITE_RE.sub("", sentence).strip()
    wins = sorted(_windows(passage), key=lambda w: lexical_coverage(clean, w), reverse=True)[:3]
    probs = nli.probs([(w, clean) for w in wins])
    ent = max((p.get("entailment", 0.0) for p in probs), default=0.0)
    # deterministic check: every number in the claim appears in the passage and most terms match
    hn = numbers_in(clean)
    lex = lexical_coverage(clean, passage)
    if hn and hn <= numbers_in(passage) and lex >= 0.7:
        ent = max(ent, lex)
    elif not hn and lex >= 0.85:
        ent = max(ent, 0.6 * lex)
    return ent


def verify(answer: str, ev: list[dict]) -> Verification:
    v = Verification()
    # integrity: re-hash every passage shown to the model
    for e in ev:
        row = db.query_one("SELECT text, sha256 FROM chunks WHERE chunk_id=?", (e["chunk_id"],))
        if not row or sha256_text(row["text"]) != e["sha256"] or row["sha256"] != e["sha256"]:
            v.hash_ok = False
    claims = 0
    supported = 0
    for sent in split_sentences(attach_citations(answer)):
        cites = [int(x) - 1 for x in CITE_RE.findall(sent)]
        valid = [c for c in cites if 0 <= c < len(ev)]
        bare = CITE_RE.sub("", sent).strip()
        if not bare:
            continue
        if not valid:
            if HEDGE_RE.search(bare) and not numbers_in(bare):
                v.kept.append({"sentence": bare, "cites": [], "support": None})
                continue
            # uncited factual sentence: attach to the best supporting passage if it truly supports it
            scores = [(_support(bare, e["text"]), i) for i, e in enumerate(ev[:3])]
            best = max(scores, default=(0.0, -1))
            claims += 1
            if best[0] >= 0.5:
                supported += 1
                v.kept.append({"sentence": f"{bare} [P{best[1] + 1}]", "cites": [best[1]], "support": best[0]})
            else:
                v.dropped.append({"sentence": bare, "reason": "no citation and no supporting passage"})
            continue
        claims += 1
        s = max(_support(sent, ev[c]["text"]) for c in valid)
        if s >= 0.5:
            supported += 1
            v.kept.append({"sentence": sent, "cites": valid, "support": s})
        else:
            v.dropped.append({"sentence": bare, "reason": f"cited passage does not support it (support {s:.2f})"})
    v.pass_rate = supported / claims if claims else 0.0
    v.cited_idx = sorted({c for k in v.kept for c in k["cites"]})
    return v


def confidence(top_score: float, coverage: float, pass_rate: float, conflict: bool, weak_status: bool) -> int:
    c = 100 * (0.4 * min(1.0, top_score) + 0.3 * min(1.0, coverage) + 0.3 * pass_rate)
    if conflict:
        c -= 10
    if weak_status:
        c -= 10
    return int(max(0, min(100, round(c))))


# ---------------------------------------------------------------- version warnings
def _family(policy_id: str) -> list[dict]:
    return db.query("SELECT * FROM documents WHERE policy_id=? ORDER BY effective_date", (policy_id,))


def _matching_chunk(chunk: dict, other_doc_id: str) -> dict | None:
    rows = db.query("""SELECT c.*, d.title, d.version, d.effective_date, d.status, d.allowed_roles
                       FROM chunks c JOIN documents d ON d.doc_id=c.doc_id WHERE c.doc_id=? AND c.quarantined=0""",
                    (other_doc_id,))
    if not rows:
        return None
    target = norm_section(chunk["section_title"])
    same = [r for r in rows if norm_section(r["section_title"]) == target and target]
    if same:
        return max(same, key=lambda r: lexical_coverage(chunk["text"], r["text"]))
    best = max(rows, key=lambda r: lexical_coverage(chunk["text"], r["text"]))
    return best if lexical_coverage(chunk["text"], best["text"]) >= 0.45 else None


def _role_ok(doc: dict, role: str) -> bool:
    import json

    return role == "admin" or role in json.loads(doc["allowed_roles"])


def version_warnings(cited: list[dict], role: str) -> list[dict]:
    warnings = []
    seen = set()
    for c in cited:
        if c["chunk_id"] in seen:
            continue
        seen.add(c["chunk_id"])
        fam = _family(c["policy_id"])
        if c["status"] == "unknown":
            warnings.append({"type": "unknown_version",
                             "message": f"{c['title']} has no version number or effective date, so whether it is "
                                        f"current cannot be confirmed. Check with the policy owner."})
            continue
        if c["status"] == "superseded":
            cur = next((d for d in fam if d["status"] == "current"), None)
            if cur and _role_ok(cur, role):
                m = _matching_chunk(c, cur["doc_id"])
                msg = (f"{cite_label(c)} is from a superseded version. The current version is "
                       f"{cur['title']} v{cur['version']} (effective {cur['effective_date']}).")
                if m:
                    msg += f" Current clause [{cite_label(m)}]: \"{shorten(m['text'], 260)}\""
                warnings.append({"type": "superseded", "message": msg, "current_chunk_id": m["chunk_id"] if m else None})
            else:
                warnings.append({"type": "superseded", "message": f"{cite_label(c)} is from a superseded version."})
            continue
        # current clause: note what the previous version said if it differs
        older = [d for d in fam if d["status"] == "superseded" and _role_ok(d, role)]
        for od in older[-1:]:
            m = _matching_chunk(c, od["doc_id"])
            if m and " ".join(m["text"].split()) != " ".join(c["text"].split()):
                warnings.append({
                    "type": "superseded_note",
                    "message": (f"Version note: {od['title']} v{od['version']} (superseded) said in "
                                f"§{m['section_title']}: \"{shorten(m['text'], 200)}\". "
                                f"{c['title']} v{c['version']} (effective {c['effective_date']}) is the current "
                                f"version and applies."),
                    "old_chunk_id": m["chunk_id"],
                })
    return warnings
