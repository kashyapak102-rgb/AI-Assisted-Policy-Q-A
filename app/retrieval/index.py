"""Index layer: ChromaDB (dense) + rank-bm25 (lexical) + an in-memory chunk cache.

The role filter and version filter are applied inside both searches, before ranking:
- Chroma: a `where` clause on per-role boolean metadata and status.
- BM25: the index is built only over the chunks that pass the same filter.
So restricted text never becomes a candidate and never reaches the reranker or LLM.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from functools import lru_cache

from app import db
from app.config import ROLES, settings
from app.retrieval.models import embedder

log = logging.getLogger("index")
_TOKEN = re.compile(r"[a-z0-9]+(?:[.$%][0-9]+)?")


def tokenize(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def index_text(c: dict) -> str:
    """Text used for embedding and BM25: title + section path prepended so headings help retrieval."""
    return f"{c['title']} (version {c['version']}) | {c['section_path']}\n{c['text']}"


class Index:
    def __init__(self) -> None:
        self._client = None
        self._col = None
        self.chunks: dict[str, dict] = {}
        self._tokens: dict[str, list[str]] = {}
        self._lock = threading.RLock()
        self.generation = 0
        self.idf: dict[str, float] = {}

    # ------------------------------------------------------------ chroma
    def _collection(self):
        if self._col is None:
            import chromadb
            from chromadb.config import Settings as CSettings

            self._client = chromadb.PersistentClient(
                path=str(settings.chroma_dir), settings=CSettings(anonymized_telemetry=False)
            )
            embedder.load()
            self._col = self._client.get_or_create_collection(
                "policy_chunks", metadata={"hnsw:space": "cosine", "embedder": embedder.name}
            )
            if (self._col.metadata or {}).get("embedder") != embedder.name:
                log.warning("Embedding model changed; rebuilding the vector index.")
                self._client.delete_collection("policy_chunks")
                self._col = self._client.get_or_create_collection(
                    "policy_chunks", metadata={"hnsw:space": "cosine", "embedder": embedder.name}
                )
        return self._col

    def _meta(self, c: dict) -> dict:
        roles = json.loads(c["allowed_roles"])
        m = {
            "doc_id": c["doc_id"],
            "policy_id": c["policy_id"],
            "status": c["status"],
            "quarantined": bool(c["quarantined"]),
        }
        for r in ROLES:
            m[f"role_{r}"] = r in roles or r == "admin"
        return m

    # ------------------------------------------------------------ cache
    def refresh_cache(self) -> None:
        rows = db.query(
            """SELECT c.*, d.title, d.version, d.effective_date, d.status, d.policy_id, d.allowed_roles,
                      d.publisher, d.file_name
               FROM chunks c JOIN documents d ON d.doc_id = c.doc_id"""
        )
        with self._lock:
            self.chunks = {r["chunk_id"]: r for r in rows}
            self._tokens = {cid: tokenize(index_text(r)) for cid, r in self.chunks.items()}
            self.generation += 1
            _bm25_for.cache_clear()
            import math

            df: dict[str, int] = {}
            for toks in self._tokens.values():
                for t in set(toks):
                    df[t] = df.get(t, 0) + 1
                    if len(t) > 5:
                        df[t[:5]] = df.get(t[:5], 0) + 1
            n = max(1, len(self._tokens))
            self.idf = {t: math.log(1 + n / (1 + c)) for t, c in df.items()}

    def sync(self) -> None:
        """Make Chroma match SQLite (adds missing chunks, refreshes metadata, drops stale ids)."""
        self.refresh_cache()
        col = self._collection()
        existing = set(col.get(include=[])["ids"]) if col.count() else set()
        wanted = set(self.chunks)
        stale = list(existing - wanted)
        if stale:
            col.delete(ids=stale)
        missing = [cid for cid in wanted if cid not in existing]
        for i in range(0, len(missing), 64):
            batch = missing[i:i + 64]
            texts = [index_text(self.chunks[c]) for c in batch]
            vecs = embedder.embed(texts)
            col.add(ids=batch, embeddings=vecs.tolist(), metadatas=[self._meta(self.chunks[c]) for c in batch],
                    documents=texts)
        present = list(wanted - set(missing))
        for i in range(0, len(present), 256):
            batch = present[i:i + 256]
            col.update(ids=batch, metadatas=[self._meta(self.chunks[c]) for c in batch])

    # ------------------------------------------------------------ filters
    def allowed(self, c: dict, role: str, statuses: tuple[str, ...], doc_ids: tuple[str, ...] | None) -> bool:
        if c["quarantined"]:
            return False
        if role != "admin" and role not in json.loads(c["allowed_roles"]):
            return False
        if c["status"] not in statuses:
            return False
        if doc_ids is not None and c["doc_id"] not in doc_ids:
            return False
        return True

    def _where(self, role: str, statuses: tuple[str, ...], doc_ids: tuple[str, ...] | None) -> dict:
        conds: list[dict] = [{f"role_{role}": True}, {"quarantined": False}, {"status": {"$in": list(statuses)}}]
        if doc_ids is not None:
            conds.append({"doc_id": {"$in": list(doc_ids)}})
        return {"$and": conds}

    # ------------------------------------------------------------ search
    def dense(self, qvec, role, statuses, doc_ids, k) -> list[tuple[str, float]]:
        col = self._collection()
        if col.count() == 0:
            return []
        res = col.query(query_embeddings=[qvec.tolist()], n_results=min(k, col.count()),
                        where=self._where(role, statuses, doc_ids), include=["distances"])
        ids = res["ids"][0]
        dists = res["distances"][0]
        return [(i, 1.0 - float(d)) for i, d in zip(ids, dists)]

    def lexical(self, query: str, role, statuses, doc_ids, k) -> list[tuple[str, float]]:
        bm, ids = _bm25_for(self.generation, role, statuses, doc_ids)
        if bm is None:
            return []
        scores = bm.get_scores(tokenize(query))
        order = sorted(range(len(ids)), key=lambda i: scores[i], reverse=True)[:k]
        return [(ids[i], float(scores[i])) for i in order if scores[i] > 0]


INDEX = Index()


@lru_cache(maxsize=64)
def _bm25_for(generation: int, role: str, statuses: tuple[str, ...], doc_ids: tuple[str, ...] | None):
    from rank_bm25 import BM25Okapi

    ids = [cid for cid, c in INDEX.chunks.items() if INDEX.allowed(c, role, statuses, doc_ids)]
    if not ids:
        return None, []
    return BM25Okapi([INDEX._tokens[c] for c in ids]), ids
