"""Small text helpers shared by the QA modules."""
from __future__ import annotations

import re

_ABBR = re.compile(r"\b(e\.g|i\.e|etc|vs|approx|no|dept|inc|ltd|u\.s)\.$", re.IGNORECASE)


def split_sentences(text: str) -> list[str]:
    parts: list[str] = []
    for line in re.split(r"\n+", text):
        line = line.strip()
        if not line:
            continue
        buf = ""
        for piece in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])", line):
            buf = f"{buf} {piece}".strip() if buf else piece
            if _ABBR.search(buf):
                continue
            parts.append(buf)
            buf = ""
        if buf:
            parts.append(buf)
    return [p for p in parts if len(p) > 2]


def cite_label(c: dict) -> str:
    v = c.get("version", "unknown")
    vs = f"v{v}" if v != "unknown" else "version unknown"
    sec = c.get("section_title") or c.get("section_path") or ""
    page = ""
    if c.get("page_start"):
        page = f", p.{c['page_start']}" if c["page_start"] == c.get("page_end") or not c.get("page_end") \
            else f", pp.{c['page_start']}-{c['page_end']}"
    return f"{c['title']} {vs}, §{sec}{page}"


def norm_section(s: str) -> str:
    s = re.sub(r"^(section\s+)?\d+(\.\d+)*[.)]?\s*", "", s.strip(), flags=re.IGNORECASE)
    return re.sub(r"[^a-z ]", "", s.lower()).strip()


def shorten(text: str, n: int = 320) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…"


def attach_citations(text: str) -> str:
    """Move citations that follow a full stop onto their sentence: 'x. [P1] Y' -> 'x [P1]. Y'."""
    return re.sub(r"([.!?])\s*((?:\[P\d+\]\s*)+)", lambda m: " " + " ".join(m.group(2).split()) + m.group(1) + " ",
                  text).strip()


_PII_CTX = re.compile(
    r"\b(?:my|our|the)?\s*(?:e-?mail|phone|mobile|contact|number|employee id|id|card|pan|aadhaar|ssn)"
    r"(?:\s+(?:number|no\.?|address))?\s*(?:is|:)?\s*\[(?:EMAIL|PHONE|CARD|AADHAAR|PAN|SSN|EMPLOYEE_ID)\]\s*(?:and|,)?",
    re.IGNORECASE,
)


def strip_pii_context(masked: str) -> str:
    """Remove masked personal data and the words that introduce it, for retrieval only."""
    s = _PII_CTX.sub(" ", masked)
    s = re.sub(r"\[(?:EMAIL|PHONE|CARD|AADHAAR|PAN|SSN|EMPLOYEE_ID)\]", " ", s)
    s = re.sub(r"^\W+|\s+,", " ", s)
    return " ".join(s.split())
