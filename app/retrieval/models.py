"""Small CPU models, loaded once at start-up, each with a graceful fallback.

- Embeddings: BAAI/bge-small-en-v1.5 (fallback: Chroma's bundled ONNX all-MiniLM-L6-v2)
- Reranker:   cross-encoder/ms-marco-MiniLM-L-6-v2 (fallback: dense + lexical score)
- NLI:        cross-encoder/nli-deberta-v3-small (fallback: lexical + number support check)
"""
from __future__ import annotations

import logging
import math
import re
import threading

import numpy as np

from app.config import settings

log = logging.getLogger("models")
BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


class Embedder:
    def __init__(self) -> None:
        self.name = "none"
        self._st = None
        self._onnx = None
        self._lock = threading.Lock()

    def load(self) -> None:
        if self._st is not None or self._onnx is not None:
            return
        try:
            from sentence_transformers import SentenceTransformer

            self._st = SentenceTransformer(settings.embedding_model, device="cpu")
            self.name = settings.embedding_model
        except Exception as e:
            log.warning("Embedding model %s unavailable (%s); using Chroma ONNX MiniLM fallback.",
                        settings.embedding_model, str(e).splitlines()[0][:160])
            from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

            self._onnx = ONNXMiniLM_L6_V2()
            self.name = "onnx:all-MiniLM-L6-v2"

    def embed(self, texts: list[str], is_query: bool = False) -> np.ndarray:
        self.load()
        with self._lock:
            if self._st is not None:
                if is_query and "bge" in self.name.lower():
                    texts = [BGE_QUERY_PREFIX + t for t in texts]
                v = self._st.encode(texts, normalize_embeddings=True, batch_size=32, show_progress_bar=False)
                return np.asarray(v, dtype=np.float32)
            v = np.asarray(self._onnx(texts), dtype=np.float32)
            v /= np.linalg.norm(v, axis=1, keepdims=True) + 1e-9
            return v


_WORD = re.compile(r"[a-z0-9$%.]+")
STOP = set(
    "a an the of to in on for and or is are was were be by with at as from that this it its what when how which who "
    "whom do does did can could should would may might must i we you my our your me us there their they them if "
    "than then so not no yes any all about into per under over between up down out also only get gets got many much "
    "please tell know".split()
)


def content_terms(text: str) -> set[str]:
    return {w.strip(".") for w in _WORD.findall(text.lower()) if w.strip(".") and w.strip(".") not in STOP}


def lexical_coverage(query: str, passage: str) -> float:
    q = content_terms(query)
    if not q:
        return 0.0
    p = content_terms(passage)
    # light stemming: match on 5-char prefixes too
    pp = {w[:5] for w in p}
    hit = sum(1 for w in q if w in p or w[:5] in pp)
    return hit / len(q)


LOW_WEIGHT = set(
    "limit limits policy policies rule rules amount deadline allowed allowance maximum minimum max min long days day "
    "time old older new newer current previous earlier version versions latest company employee employees staff "
    "happens happen say says".split()
)


VERSION_TOKEN = re.compile(r"^v?\d+(\.\d+)*$")


def _stem(w: str) -> str:
    for suf in ("ations", "ation", "ments", "ment", "ings", "ing", "ies", "ed", "es", "s", "ly"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: len(w) - len(suf)]
    return w


def weighted_coverage(query: str, passage: str, idf: dict[str, float] | None = None) -> float:
    """Share of the query's content terms (weighted by rarity) that appear in the passage."""
    q = {w for w in content_terms(query) if not VERSION_TOKEN.match(w)}
    if not q:
        return 0.0
    p = content_terms(passage)
    pp = {w[:5] for w in p}
    ps = {_stem(w) for w in p}

    def stem_hit(w: str) -> bool:
        a = _stem(w)
        return any((b.startswith(a) or a.startswith(b)) and min(len(a), len(b)) >= 4 for b in ps)

    idf = idf or {}
    tot = hit = 0.0
    for w in q:
        wt = idf.get(w, idf.get(w[:5], 3.0))
        if w in LOW_WEIGHT:
            wt *= 0.2
        tot += wt
        if w in p or w[:5] in pp or stem_hit(w):
            hit += wt
    return hit / tot if tot else 0.0


class Reranker:
    def __init__(self) -> None:
        self.name = "none"
        self._ce = None
        self._lock = threading.Lock()
        self._loaded = False

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not settings.enable_reranker:
            self.name = "disabled (dense+lexical score)"
            return
        try:
            from sentence_transformers import CrossEncoder

            self._ce = CrossEncoder(settings.reranker_model, device="cpu", max_length=512)
            self.name = settings.reranker_model
        except Exception as e:
            log.warning("Reranker unavailable (%s); using dense+lexical score.", str(e).splitlines()[0][:160])
            self.name = "fallback (dense+lexical score)"

    @property
    def active(self) -> bool:
        return self._ce is not None

    def score(self, query: str, passages: list[str], dense_sims: list[float]) -> list[float]:
        """Relevance in [0, 1] for each passage."""
        self.load()
        if not passages:
            return []
        if self._ce is not None:
            with self._lock:
                raw = self._ce.predict([(query, p) for p in passages], show_progress_bar=False)
            raw = [float(x) for x in np.ravel(raw)]
            if any(x < 0 or x > 1 for x in raw):
                raw = [_sigmoid(x) for x in raw]
            return raw
        out = []
        for p, sim in zip(passages, dense_sims):
            dense = max(0.0, min(1.0, (sim - 0.15) / 0.55))
            out.append(0.6 * dense + 0.4 * lexical_coverage(query, p))
        return out


class NLI:
    def __init__(self) -> None:
        self.name = "none"
        self._ce = None
        self._labels: dict[int, str] = {}
        self._lock = threading.Lock()
        self._loaded = False

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not settings.enable_nli:
            self.name = "disabled (lexical support check)"
            return
        try:
            from sentence_transformers import CrossEncoder

            self._ce = CrossEncoder(settings.nli_model, device="cpu", max_length=512)
            cfg = getattr(self._ce, "config", None) or self._ce.model.config
            self._labels = {int(k): v.lower() for k, v in cfg.id2label.items()}
            self.name = settings.nli_model
        except Exception as e:
            log.warning("NLI model unavailable (%s); using lexical support check.", str(e).splitlines()[0][:160])
            self.name = "fallback (lexical support check)"

    def probs(self, pairs: list[tuple[str, str]]) -> list[dict[str, float]]:
        """For (premise, hypothesis) pairs return {'entailment','contradiction','neutral'} probabilities."""
        self.load()
        if not pairs:
            return []
        if self._ce is not None:
            with self._lock:
                logits = np.asarray(self._ce.predict(pairs, show_progress_bar=False, apply_softmax=False))
            if logits.ndim == 1:
                logits = logits[None, :]
            e = np.exp(logits - logits.max(axis=1, keepdims=True))
            pr = e / e.sum(axis=1, keepdims=True)
            return [{self._labels.get(i, str(i)): float(row[i]) for i in range(row.shape[0])} for row in pr]
        return [_lexical_nli(p, h) for p, h in pairs]


NUM_RE = re.compile(r"\$?\d+(?:[.,]\d+)?%?")


def numbers_in(text: str) -> set[str]:
    return {n.replace(",", "").lstrip("$").rstrip("%") for n in NUM_RE.findall(text)}


def _lexical_nli(premise: str, hypothesis: str) -> dict[str, float]:
    cov = lexical_coverage(hypothesis, premise)
    hn, pn = numbers_in(hypothesis), numbers_in(premise)
    nums_ok = hn <= pn
    ent = cov if nums_ok else cov * 0.3
    contra = 0.6 if (hn and not nums_ok and cov > 0.5) else 0.05
    return {"entailment": ent, "contradiction": contra, "neutral": max(0.0, 1 - ent - contra)}


embedder = Embedder()
reranker = Reranker()
nli = NLI()


def warm_up() -> dict[str, str]:
    embedder.load()
    embedder.embed(["warm up"], is_query=True)
    reranker.load()
    reranker.score("warm up", ["warm up"], [0.5])
    nli.load()
    nli.probs([("warm up", "warm up")])
    return {"embedder": embedder.name, "reranker": reranker.name, "nli": nli.name}
