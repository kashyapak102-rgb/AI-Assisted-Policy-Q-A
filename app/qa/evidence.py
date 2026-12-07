"""Evidence check: is there enough support, what is its version status, do passages conflict?"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.config import settings
from app.qa.text import split_sentences
from app.retrieval.models import content_terms, lexical_coverage, nli, weighted_coverage

UNIT_RE = re.compile(
    r"(\$|usd|inr|₹)?\s?(\d+(?:[.,]\d+)?)\s?(%|percent|days?|weeks?|months?|hours?|nights?|years?|usd|dollars)?",
    re.IGNORECASE,
)


def quantities(sentence: str) -> set[tuple[str, str]]:
    out = set()
    for cur, num, unit in UNIT_RE.findall(sentence):
        unit = (unit or "").lower().rstrip("s")
        if cur:
            unit = "money"
        elif unit in ("usd", "dollar"):
            unit = "money"
        if not unit:
            continue
        out.add((unit, num.replace(",", "")))
    return out


def best_sentence(query: str, text: str) -> str:
    sents = split_sentences(text) or [text]
    return max(sents, key=lambda s: (lexical_coverage(query, s), bool(quantities(s))))


@dataclass
class EvidenceReport:
    sufficient: bool
    reason: str = ""
    top_score: float = 0.0
    coverage: float = 0.0
    status_note: str | None = None
    conflicts: list[dict] = field(default_factory=list)


def check(query: str, ev: list[dict]) -> EvidenceReport:
    if not ev:
        return EvidenceReport(False, "No passage in the documents you can access matches this question.")
    top = ev[0]["score"]
    strong = [e for e in ev if e["score"] >= max(settings.evidence_min_score, 0.5 * top)]
    joined = " ".join(e["text"] + " " + e["section_path"] for e in strong[:3])
    cov = lexical_coverage(query, joined)
    rep = EvidenceReport(True, top_score=top, coverage=cov)
    if top < settings.evidence_min_score:
        rep.sufficient = False
        rep.reason = "The closest passages are only weakly related to the question."
        return rep
    if cov < 0.25 and top < 0.5:
        rep.sufficient = False
        rep.reason = "The retrieved passages do not cover the key terms of the question."
        return rep
    statuses = {e["status"] for e in strong}
    if statuses == {"superseded"}:
        rep.status_note = "Only superseded versions contain this information."
    elif "current" not in statuses and "unknown" in statuses:
        rep.status_note = "The supporting document has no version or effective date, so its status is unknown."
    rep.conflicts = detect_conflicts(query, strong)
    return rep


def detect_conflicts(query: str, strong: list[dict]) -> list[dict]:
    """Two *current* documents of the same publisher that give different answers -> conflict."""
    current = [e for e in strong if e["status"] in ("current", "unknown")]
    seen_pairs = set()
    conflicts = []
    for i, a in enumerate(current):
        for b in current[i + 1:]:
            if a["policy_id"] == b["policy_id"] or a.get("publisher") != b.get("publisher"):
                continue
            key = tuple(sorted((a["policy_id"], b["policy_id"])))
            if key in seen_pairs:
                continue
            sa, sb = best_sentence(query, a["text"]), best_sentence(query, b["text"])
            qa_, qb = quantities(sa), quantities(sb)
            units = {u for u, _ in qa_} & {u for u, _ in qb}
            numeric = any({n for u2, n in qa_ if u2 == u} != {n for u2, n in qb if u2 == u} for u in units)
            from app.retrieval.index import INDEX

            on_topic = min(weighted_coverage(query, f"{a['section_path']} {sa}", INDEX.idf),
                           weighted_coverage(query, f"{b['section_path']} {sb}", INDEX.idf)) >= 0.6
            topical = on_topic and len(content_terms(sa) & content_terms(sb)) >= 3
            contra = 0.0
            if topical:
                p1, p2 = nli.probs([(sa, sb), (sb, sa)])
                contra = (p1.get("contradiction", 0) + p2.get("contradiction", 0)) / 2
            if (numeric and topical) or contra >= 0.6:
                seen_pairs.add(key)
                conflicts.append({
                    "a": {"chunk_id": a["chunk_id"], "sentence": sa},
                    "b": {"chunk_id": b["chunk_id"], "sentence": sb},
                    "kind": "different values" if numeric else "contradiction",
                    "score": round(contra, 3),
                })
    return conflicts
