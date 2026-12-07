"""Check that everything is set up. Run: python -m scripts.doctor"""
from __future__ import annotations

import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OK, WARN, BAD = "[ OK ]", "[WARN]", "[FAIL]"


def main() -> int:
    problems = 0
    v = sys.version_info
    print(f"{OK if (3, 10) <= v[:2] <= (3, 12) else WARN} Python {platform.python_version()} on "
          f"{platform.system()} {platform.machine()} (3.11 or 3.12 recommended)")
    for mod in ("fastapi", "streamlit", "pymupdf", "docx", "chromadb", "rank_bm25", "sentence_transformers",
                "torch", "bcrypt", "jwt", "slowapi"):
        try:
            __import__(mod)
            print(f"{OK} import {mod}")
        except Exception as e:
            problems += 1
            print(f"{BAD} import {mod}: {e}")
    if not (ROOT / ".env").exists():
        problems += 1
        print(f"{BAD} .env missing: copy .env.example to .env (the setup script does this)")
        return problems
    from app.config import settings
    from app.llm.providers import get_provider

    p = get_provider()
    ok, msg = p.available()
    print(f"{OK if ok else WARN} LLM provider {p.label}: {msg}")
    if ok and p.name != "extractive":
        try:
            out = p.generate("Reply with the single word: pong", "ping", max_tokens=20)
            print(f"{OK} LLM test call answered: {out[:40]!r}")
        except Exception as e:
            print(f"{WARN} LLM test call failed: {e}. Answers will use the '{settings.llm_fallback_provider}' fallback.")
    if not ok:
        print(f"       Answers will use the '{settings.llm_fallback_provider}' fallback until this is fixed.")
    from app.retrieval import models

    print("       Loading models (first run downloads ~400 MB from Hugging Face)...")
    m = models.warm_up()
    for k, val in m.items():
        print(f"{WARN if 'fallback' in val or 'onnx:' in val else OK} {k}: {val}")
    from app.security.guardrails import prompt_guard

    prompt_guard.load()
    print(f"{OK if 'regex-only' not in prompt_guard.backend else WARN} prompt guard: {prompt_guard.backend}")
    from app import db

    n_docs = len(db.query("SELECT doc_id FROM documents"))
    n_users = len(db.query("SELECT id FROM users"))
    print(f"{OK if n_docs and n_users else WARN} database: {n_docs} documents, {n_users} users "
          f"({'run: python -m scripts.seed' if not n_docs else 'seeded'})")
    print("\nAll good." if not problems else f"\n{problems} problem(s) found.")
    return problems


if __name__ == "__main__":
    sys.exit(main())
