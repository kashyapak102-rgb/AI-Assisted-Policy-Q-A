"""Central configuration, loaded once from environment variables and .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _random_secret() -> str:
    import logging
    import secrets

    logging.getLogger("config").warning("JWT_SECRET is not set in .env; using a random secret (sign-ins reset on restart).")
    return secrets.token_hex(32)


@dataclass
class Settings:
    # --- paths ---
    data_dir: Path = field(default_factory=lambda: ROOT_DIR / _env("DATA_DIR", "data"))

    # --- LLM provider: groq | ollama | gemini | openai | anthropic | extractive ---
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "groq").lower())
    llm_fallback_provider: str = field(default_factory=lambda: _env("LLM_FALLBACK_PROVIDER", "extractive").lower())
    llm_timeout_s: float = field(default_factory=lambda: _float("LLM_TIMEOUT_S", 60))
    groq_api_key: str = field(default_factory=lambda: _env("GROQ_API_KEY"))
    groq_model: str = field(default_factory=lambda: _env("GROQ_MODEL", "openai/gpt-oss-20b"))
    ollama_base_url: str = field(default_factory=lambda: _env("OLLAMA_BASE_URL", "http://localhost:11434"))
    ollama_model: str = field(default_factory=lambda: _env("OLLAMA_MODEL", "llama3.1:8b"))
    gemini_api_key: str = field(default_factory=lambda: _env("GEMINI_API_KEY"))
    gemini_model: str = field(default_factory=lambda: _env("GEMINI_MODEL", "gemini-2.5-flash"))
    openai_api_key: str = field(default_factory=lambda: _env("OPENAI_API_KEY"))
    openai_model: str = field(default_factory=lambda: _env("OPENAI_MODEL", "gpt-4o-mini"))
    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    anthropic_model: str = field(default_factory=lambda: _env("ANTHROPIC_MODEL", "claude-haiku-5-5"))

    # --- models (all small, CPU friendly, downloaded once from Hugging Face) ---
    embedding_model: str = field(default_factory=lambda: _env("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5"))
    reranker_model: str = field(default_factory=lambda: _env("RERANKER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2"))
    nli_model: str = field(default_factory=lambda: _env("NLI_MODEL", "cross-encoder/nli-deberta-v3-small"))
    enable_reranker: bool = field(default_factory=lambda: _bool("ENABLE_RERANKER", True))
    enable_nli: bool = field(default_factory=lambda: _bool("ENABLE_NLI", True))

    # --- prompt guard: auto | groq | local | off ---
    prompt_guard_backend: str = field(default_factory=lambda: _env("PROMPT_GUARD_BACKEND", "auto").lower())
    prompt_guard_model: str = field(default_factory=lambda: _env("PROMPT_GUARD_MODEL", "meta-llama/Llama-Prompt-Guard-2-22M"))
    prompt_guard_groq_model: str = field(default_factory=lambda: _env("PROMPT_GUARD_GROQ_MODEL", "meta-llama/llama-prompt-guard-2-22m"))
    prompt_guard_threshold: float = field(default_factory=lambda: _float("PROMPT_GUARD_THRESHOLD", 0.8))

    # --- retrieval and answering thresholds ---
    top_k_first_stage: int = field(default_factory=lambda: _int("TOP_K_FIRST_STAGE", 20))
    top_k_final: int = field(default_factory=lambda: _int("TOP_K_FINAL", 5))
    rerank_floor: float = field(default_factory=lambda: _float("RERANK_FLOOR", 0.05))
    evidence_min_score: float = field(default_factory=lambda: _float("EVIDENCE_MIN_SCORE", 0.20))
    confidence_tau: float = field(default_factory=lambda: _float("CONFIDENCE_TAU", 40))
    chunk_min_tokens: int = field(default_factory=lambda: _int("CHUNK_MIN_TOKENS", 400))
    chunk_max_tokens: int = field(default_factory=lambda: _int("CHUNK_MAX_TOKENS", 800))

    # --- security ---
    jwt_secret: str = field(default_factory=lambda: _env("JWT_SECRET") or _random_secret())
    jwt_minutes: int = field(default_factory=lambda: _int("JWT_MINUTES", 30))
    allowed_email_domains: list[str] = field(
        default_factory=lambda: [d.strip().lower() for d in _env("ALLOWED_EMAIL_DOMAINS", "example.com").split(",") if d.strip()]
    )
    company_timezone: str = field(default_factory=lambda: _env("COMPANY_TIMEZONE", "Asia/Kolkata"))
    rate_limit: str = field(default_factory=lambda: _env("RATE_LIMIT", "30/minute"))
    login_rate_limit: str = field(default_factory=lambda: _env("LOGIN_RATE_LIMIT", "10/minute"))
    max_question_chars: int = field(default_factory=lambda: _int("MAX_QUESTION_CHARS", 1000))
    max_upload_mb: int = field(default_factory=lambda: _int("MAX_UPLOAD_MB", 20))

    # --- misc ---
    api_base_url: str = field(default_factory=lambda: _env("API_BASE_URL", "http://127.0.0.1:8000"))
    prompt_version: str = "grounded-qa-v1.3"
    app_version: str = "1.0.0"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def chroma_dir(self) -> Path:
        return self.data_dir / "index" / "chroma"

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def eval_dir(self) -> Path:
        return self.data_dir / "eval_runs"


settings = Settings()
for p in (settings.data_dir, settings.chroma_dir, settings.upload_dir, settings.eval_dir):
    p.mkdir(parents=True, exist_ok=True)

ROLES = ["employee", "manager", "hr", "auditor", "admin"]
