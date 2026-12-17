"""Configuration and filesystem paths (no secrets are ever stored in files)."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
ALPHA_DATA_DIR = DATA_DIR / "alpha"
UPLOAD_DIR = ALPHA_DATA_DIR / "uploads"
DB_PATH = Path(os.environ.get("CSE_ALPHA_DB", ALPHA_DATA_DIR / "research.db"))
UNIVERSE_PATH = DATA_DIR / "cse-universe.json"
HISTORY_DIR = DATA_DIR / "history"
FUNDAMENTALS_PATH = ALPHA_DATA_DIR / "fundamentals.json"
BUILD_INFO_PATH = DATA_DIR / "build-info.json"
STATIC_DIR = ROOT

HOST = os.environ.get("CSE_ALPHA_HOST") or os.environ.get("HOST") or "127.0.0.1"
PORT = int(os.environ.get("CSE_ALPHA_PORT") or os.environ.get("PORT") or "8000")
ALLOWED_ORIGINS = {
    origin.strip().rstrip("/")
    for origin in os.environ.get(
        "CSE_ALPHA_ALLOWED_ORIGINS",
        "https://simplycse.injasmohamed123.workers.dev,http://localhost:8000,http://127.0.0.1:8000",
    ).split(",")
    if origin.strip()
}

SESSION_DAYS = 14
MAX_UPLOAD_BYTES = 30 * 1024 * 1024
ALLOWED_UPLOAD_EXT = {".pdf", ".csv", ".tsv", ".xlsx", ".pptx", ".txt", ".md"}

# Optional server-side LLM (OpenAI-compatible). Read only from environment.
LLM_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
LLM_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
LLM_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip()
LLM_ENABLED_BY_ENV = os.environ.get("CSE_ALPHA_LLM", "auto").strip().lower()  # auto | off | on

DATA_AS_OF = None  # filled at runtime from the universe snapshot
