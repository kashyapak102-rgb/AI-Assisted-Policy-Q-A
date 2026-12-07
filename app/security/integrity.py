"""SHA-256 fingerprints for files, chunks, audit rows and answer receipts."""
from __future__ import annotations

import hashlib
import json
from typing import Any


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def answer_receipt(answer: str, chunk_hashes: list[str], model: str, prompt_version: str) -> str:
    """Short receipt an auditor can recompute: hash of answer text + cited chunk hashes + model + prompt."""
    payload = canonical_json(
        {"answer": answer, "chunks": sorted(chunk_hashes), "model": model, "prompt": prompt_version}
    )
    return sha256_text(payload)[:16]
