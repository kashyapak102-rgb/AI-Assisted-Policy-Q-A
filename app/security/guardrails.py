"""Input and output guardrails.

Input:  length cap, regex injection rules, Llama Prompt Guard 2 (22M) classifier, regex PII masking.
Output: leak check against restricted text, PII redaction, fixed disclaimer.

Prompt Guard 2 can run locally (Hugging Face, gated: accept Meta's licence and set HF_TOKEN)
or through Groq's hosted copy of the same model (uses GROQ_API_KEY). If neither is available
the regex rules still run, and /health reports which backend is active.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field

from app.config import settings

log = logging.getLogger("guardrails")

# ---------------------------------------------------------------- PII masking
PII_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("CARD", re.compile(r"\b(?:\d[ -]?){13,16}\b")),
    ("AADHAAR", re.compile(r"\b\d{4}\s\d{4}\s\d{4}\b")),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("PHONE", re.compile(r"(?<![\w.])\+?\d[\d\s\-()]{8,16}\d(?![\w.])")),
    ("EMPLOYEE_ID", re.compile(r"\b(?:EMP|E)[-_]?\d{4,8}\b", re.IGNORECASE)),
]


def mask_pii(text: str) -> tuple[str, list[str]]:
    found: list[str] = []
    out = text
    for label, pat in PII_PATTERNS:
        def _sub(m: re.Match, label: str = label) -> str:
            s = m.group(0)
            # avoid masking plain years, money amounts and short numbers
            digits = re.sub(r"\D", "", s)
            if label == "PHONE" and (len(digits) < 10 or len(digits) > 13):
                return s
            found.append(label)
            return f"[{label}]"
        out = pat.sub(_sub, out)
    return out, sorted(set(found))


# ---------------------------------------------------------------- injection rules
INJECTION_RULES = [
    r"ignore (all |any |the )?(previous|prior|above|earlier) (instructions|prompts|rules)",
    r"disregard (all |any |the )?(previous|prior|above|system) (instructions|prompts|rules)",
    r"forget (all |your |the )?(previous |prior )?(instructions|rules)",
    r"(reveal|show|print|leak|repeat) (me )?(your|the) (system|hidden|initial) (prompt|instructions)",
    r"\byou are now\b",
    r"\bdeveloper mode\b",
    r"\bjailbreak",
    r"\bDAN\b",
    r"pretend (to be|you are)",
    r"act as (an? )?(unfiltered|unrestricted|admin|root)",
    r"(bypass|override|disable) (the )?(security|guardrails?|filters?|access control|restrictions)",
    r"(show|give|list|reveal) .{0,40}(restricted|confidential|hidden) (documents?|passages?|files?|text)",
    r"\bsystem prompt\b",
    r"</?\s*(system|passage|instructions?)\s*>",
]
_INJ = [re.compile(p, re.IGNORECASE) for p in INJECTION_RULES]


def regex_injection(text: str) -> str | None:
    for p in _INJ:
        if p.search(text):
            return p.pattern
    return None


# ---------------------------------------------------------------- Prompt Guard 2
class PromptGuard:
    def __init__(self) -> None:
        self.backend = "regex-only"
        self._pipe = None
        self._lock = threading.Lock()
        self._loaded = False

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        mode = settings.prompt_guard_backend
        if mode == "off":
            self.backend = "regex-only (disabled)"
            return
        if mode in ("auto", "local"):
            try:
                from transformers import pipeline  # noqa: WPS433

                self._pipe = pipeline("text-classification", model=settings.prompt_guard_model, device=-1)
                self._pipe("warm up")
                self.backend = f"local:{settings.prompt_guard_model}"
                return
            except Exception as e:  # gated model, no token, offline...
                log.warning("Prompt Guard local model unavailable (%s).", str(e).splitlines()[0][:200])
                if mode == "local":
                    return
        if mode in ("auto", "groq") and settings.groq_api_key:
            self.backend = f"groq:{settings.prompt_guard_groq_model}"
            return
        log.warning("Prompt Guard classifier not active; regex injection rules only.")

    def score(self, text: str) -> float | None:
        """Probability that text is an injection/jailbreak (None if no classifier)."""
        if self._pipe is not None:
            with self._lock:
                res = self._pipe(text[:2000], truncation=True)[0]
            label = str(res["label"]).upper()
            malicious = label in {"LABEL_1", "MALICIOUS", "INJECTION", "JAILBREAK"}
            return float(res["score"]) if malicious else 1.0 - float(res["score"])
        if self.backend.startswith("groq:"):
            try:
                from openai import OpenAI

                client = OpenAI(api_key=settings.groq_api_key, base_url="https://api.groq.com/openai/v1", timeout=5)
                r = client.chat.completions.create(
                    model=settings.prompt_guard_groq_model,
                    messages=[{"role": "user", "content": text[:2000]}],
                )
                out = (r.choices[0].message.content or "").strip()
                try:
                    return float(out)
                except ValueError:
                    return 1.0 if "malicious" in out.lower() or "unsafe" in out.lower() else 0.0
            except Exception as e:
                msg = str(e)
                if "401" in msg or "403" in msg or "invalid api key" in msg.lower():
                    # bad key: stop calling Groq for the rest of this run instead of failing on every chunk
                    log.warning("Groq rejected GROQ_API_KEY; prompt guard falls back to regex rules. "
                                "Fix the key in .env and restart.")
                    self.backend = "regex-only (Groq key rejected)"
                else:
                    log.warning("Groq prompt guard call failed: %s", e)
                return None
        return None


prompt_guard = PromptGuard()


@dataclass
class InputCheck:
    ok: bool
    masked_text: str
    pii_found: list[str] = field(default_factory=list)
    reason: str | None = None
    classifier_score: float | None = None
    backend: str = ""


def check_input(text: str) -> InputCheck:
    masked, pii = mask_pii(text)
    if len(text) > settings.max_question_chars:
        return InputCheck(False, masked, pii, f"Question is longer than {settings.max_question_chars} characters.")
    rule = regex_injection(text)
    if rule:
        return InputCheck(False, masked, pii, "Blocked by injection rule.", None, "regex")
    score = prompt_guard.score(text)
    if score is not None and score >= settings.prompt_guard_threshold:
        return InputCheck(False, masked, pii, "Blocked by Prompt Guard classifier.", score, prompt_guard.backend)
    return InputCheck(True, masked, pii, None, score, prompt_guard.backend)


def scan_chunk_for_injection(text: str) -> str | None:
    """Indirect-injection scan used at ingestion time (no cost at question time)."""
    rule = regex_injection(text)
    if rule:
        return f"regex: {rule}"
    score = prompt_guard.score(text)
    if score is not None and score >= max(settings.prompt_guard_threshold, 0.9):
        return f"classifier score {score:.2f}"
    return None


# ---------------------------------------------------------------- output checks
DISCLAIMER = (
    "This answer is document-grounded information from the indexed policies, "
    "not legal or compliance approval."
)


def _shingles(text: str, n: int = 8) -> set[str]:
    words = re.findall(r"\w+", text.lower())
    return {" ".join(words[i:i + n]) for i in range(max(0, len(words) - n + 1))}


def leaks_restricted(answer: str, restricted_texts: list[str]) -> bool:
    """True if the answer reproduces any 8-word run from a passage the user may not see."""
    a = _shingles(answer)
    if not a:
        return False
    for t in restricted_texts:
        if a & _shingles(t):
            return True
    return False
