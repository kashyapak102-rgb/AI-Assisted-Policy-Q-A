"""Rule-based query router (<1 ms): direct | comparison | ambiguous | out_of_scope.

Also detects which policies and versions a question names, so retrieval can include
superseded versions only when the user asks about them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.retrieval.models import content_terms

COMPARE_RE = re.compile(
    r"\b(compare|comparison|difference|differences|differ|changed?|changes|vs\.?|versus|what'?s new|"
    r"how did .* change|between .* and)\b",
    re.IGNORECASE,
)
OLD_VERSION_RE = re.compile(r"\b(old|older|previous|earlier|prior|superseded|outdated|former|history|used to)\b",
                            re.IGNORECASE)
VERSION_RE = re.compile(r"\b(?:v|version\s*)(\d+(?:\.\d+)?)\b", re.IGNORECASE)
OUT_OF_SCOPE_RE = re.compile(
    r"^\s*(hi|hello|hey|thanks|thank you)\W*$|\b(weather|stock price|joke|poem|song|recipe|football|cricket score|"
    r"write (me )?(a |some )?(code|program|story|essay|email)|translate|who won|capital of)\b",
    re.IGNORECASE,
)
DECISION_RE = re.compile(r"\b(approve|authori[sz]e|sign off on) (my|this|our)\b|\bam i (legally )?compliant\b|"
                         r"\bis (this|it) legal\b", re.IGNORECASE)
GENERIC = set(
    "limit limits policy policies rule rules amount amounts deadline deadlines allowed allowance maximum minimum max "
    "min much many long days day time approval approve process procedure requirement requirements need get "
    "allowed eligible eligibility cap number say says said tell answer question info information details "
    "happens happen".split()
)
TITLE_STOP = {"policy", "standard", "guidelines", "guideline", "procedure", "sop", "handbook", "excerpt",
              "the", "and", "of", "for", "global", "public", "reference", "note", "company"}


@dataclass
class Route:
    kind: str
    include_superseded: bool = False
    versions: list[str] = field(default_factory=list)
    policy_ids: list[str] = field(default_factory=list)
    reason: str = ""


def mentioned_policies(question: str, docs: list[dict]) -> list[str]:
    q = content_terms(question)
    qp = {w[:5] for w in q}
    scores: dict[str, float] = {}
    for d in docs:
        t = {w for w in content_terms(d["title"]) if w not in TITLE_STOP and not w.isdigit() and len(w) > 2}
        t = {w for w in t if not re.fullmatch(r"v?\d+(\.\d+)*", w)}
        if not t:
            continue
        hit = sum(1 for w in t if w in q or w[:5] in qp)
        if hit and hit / len(t) >= 0.5:
            scores[d["policy_id"]] = max(scores.get(d["policy_id"], 0), hit / len(t))
    return sorted(scores, key=scores.get, reverse=True)


def route(question: str, docs: list[dict]) -> Route:
    q = question.strip()
    versions = VERSION_RE.findall(q)
    policies = mentioned_policies(q, docs)
    include_old = bool(versions) or bool(OLD_VERSION_RE.search(q))
    if OUT_OF_SCOPE_RE.search(q):
        return Route("out_of_scope", reason="The question is not about the indexed policy documents.")
    if DECISION_RE.search(q):
        return Route("out_of_scope", reason="decision")
    if COMPARE_RE.search(q) and (len(policies) >= 2 or len(set(versions)) >= 2 or policies):
        return Route("comparison", True, versions, policies)
    terms = content_terms(q) - GENERIC
    terms = {t for t in terms if not t.isdigit()}
    if not terms and not policies:
        return Route("ambiguous", reason="The question does not say which policy or topic it is about.")
    return Route("direct", include_old, versions, policies)
