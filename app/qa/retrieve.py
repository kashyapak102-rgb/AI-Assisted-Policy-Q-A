"""Hybrid retrieval: role+version filtered dense and BM25 search, RRF fusion, cross-encoder rerank."""
from __future__ import annotations

from app.config import settings
from app.retrieval.index import INDEX, index_text
from app.retrieval.models import embedder, reranker

RRF_K = 60


def statuses_for(include_superseded: bool) -> tuple[str, ...]:
    return ("current", "unknown", "superseded") if include_superseded else ("current", "unknown")


def retrieve(
    query: str,
    role: str,
    include_superseded: bool = False,
    doc_ids: tuple[str, ...] | None = None,
    k_final: int | None = None,
    floor: float | None = None,
) -> list[dict]:
    k1 = settings.top_k_first_stage
    k_final = k_final or settings.top_k_final
    floor = settings.rerank_floor if floor is None else floor
    statuses = statuses_for(include_superseded)
    qvec = embedder.embed([query], is_query=True)[0]
    dense = INDEX.dense(qvec, role, statuses, doc_ids, k1)
    lex = INDEX.lexical(query, role, statuses, doc_ids, k1)
    fused: dict[str, float] = {}
    for ranking in (dense, lex):
        for rank, (cid, _) in enumerate(ranking):
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
    dense_sim = dict(dense)
    cands = sorted(fused, key=fused.get, reverse=True)[:k1]
    cands = [c for c in cands if c in INDEX.chunks]
    if not cands:
        return []
    missing = [c for c in cands if c not in dense_sim]
    if missing and not reranker.active:
        vecs = embedder.embed([index_text(INDEX.chunks[c]) for c in missing])
        for c, v in zip(missing, vecs):
            dense_sim[c] = float(v @ qvec)
    texts = [index_text(INDEX.chunks[c]) for c in cands]
    scores = reranker.score(query, texts, [dense_sim.get(c, 0.0) for c in cands])
    out = []
    for cid, s in sorted(zip(cands, scores), key=lambda x: x[1], reverse=True):
        if s < floor:
            continue
        rec = dict(INDEX.chunks[cid])
        rec["score"] = round(float(s), 4)
        rec["rrf"] = round(fused[cid], 5)
        out.append(rec)
        if len(out) >= k_final:
            break
    return out
