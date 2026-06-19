"""
Central configuration for the SmartBell system.

All settings are environment-driven so the SAME codebase runs:
  * locally on SQLite (zero setup, great for development & demos)
  * in production on PostgreSQL

Override anything via a `.env` file (see .env.example) or real env vars.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/  (two parents up from this file: core/ -> app/ -> backend/)
BASE_DIR = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    # ── Identity / branding ─────────────────────────────────────
    APP_NAME: str = "SmartBell"
    SCHOOL_NAME: str = "KINGSAM SECONDARY SCHOOL"
    ASSISTANT_NAME: str = "School Assistant"

    # ── Environment ─────────────────────────────────────────────
    ENV: str = "development"          # development | production
    DEBUG: bool = True

    # ── Database ────────────────────────────────────────────────
    # Default: a SQLite file in backend/.  In production set e.g.
    #   DATABASE_URL=postgresql+psycopg2://user:pass@host:5432/smartbell
    DATABASE_URL: str = f"sqlite:///{BASE_DIR / 'smartbell.db'}"

    # ── Security / auth ─────────────────────────────────────────
    SECRET_KEY: str = "change-me-in-production-please-32-chars-min"
    JWT_ALGORITHM: str = "HS256"
    SESSION_MINUTES: int = 10          # 10 min INACTIVITY timeout (auto-renewed on activity)
    COOKIE_NAME: str = "smartbell_session"
    COOKIE_SECURE: bool = False        # True behind HTTPS in production

    # ── LLM (llama.cpp, OpenAI-compatible endpoint via the LLM router) ──
    # Legacy field name; holds an OpenAI-compatible base URL (router → llama.cpp
    # offline / Groq online). No trailing /v1 — the agent appends it.
    OLLAMA_BASE_URL: str = "http://localhost:4000"
    LLM_MODEL: str = "auto"
    LLM_TEMPERATURE: float = 0.3
    LLM_MAX_TOOL_ITERATIONS: int = 5   # safety cap on the agentic loop
    LLM_REQUEST_TIMEOUT: int = 120

    # ── MQTT (hardware bus: ESP32 bell, etc.) ───────────────────
    MQTT_ENABLED: bool = False         # turn on when a broker is available
    MQTT_HOST: str = "localhost"
    MQTT_PORT: int = 1883
    MQTT_USERNAME: str = ""
    MQTT_PASSWORD: str = ""
    MQTT_TOPIC_PREFIX: str = "smartbell"

    # ── Scheduler / bell ────────────────────────────────────────
    SCHEDULER_ENABLED: bool = True
    BELL_WARNING_SECONDS: int = 0      # optional pre-ring warning (0 = off)
    TIMEZONE: str = "Africa/Dar_es_Salaam"

    # ── School day defaults (used by seed + scheduler) ──────────
    PERIOD_MINUTES: int = 40
    SCHOOL_START: str = "08:00"
    SCHOOL_END: str = "15:20"

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @property
    def is_sqlite(self) -> bool:
        return self.DATABASE_URL.startswith("sqlite")

    @property
    def is_production(self) -> bool:
        return self.ENV.lower() == "production"


@lru_cache
def get_settings() -> Settings:
    """Cached singleton so we read the environment only once."""
    return Settings()


settings = get_settings()
