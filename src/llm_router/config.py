"""Connectivity-aware LLM router configuration."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass
class RouterConfig:
    # Cloud (online) — Groq by default
    groq_base_url: str
    groq_api_key: str
    groq_model: str
    # Local (offline) — llama.cpp (llama-server) by default
    local_base_url: str
    local_model: str
    # Connectivity detection
    probe_interval: float       # seconds between provider probes
    fail_threshold: int         # consecutive failures → OFFLINE
    ok_threshold: int           # consecutive successes → ONLINE
    request_timeout: float
    keep_warm: bool             # keep the local model warm while online
    # Serving
    host: str
    port: int


def load_config() -> RouterConfig:
    return RouterConfig(
        groq_base_url=os.environ.get("GROQ_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/"),
        groq_api_key=os.environ.get("GROQ_API_KEY", ""),
        groq_model=os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile"),
        local_base_url=os.environ.get("LOCAL_BASE_URL", "http://localhost:8080/v1").rstrip("/"),
        local_model=os.environ.get("LOCAL_MODEL", "qwen2.5-3b"),
        probe_interval=float(os.environ.get("PROBE_INTERVAL", "10")),
        fail_threshold=int(os.environ.get("FAIL_THRESHOLD", "2")),
        ok_threshold=int(os.environ.get("OK_THRESHOLD", "2")),
        request_timeout=float(os.environ.get("ROUTER_REQUEST_TIMEOUT", "900")),
        keep_warm=os.environ.get("KEEP_WARM", "true").lower() in ("1", "true", "yes"),
        host=os.environ.get("ROUTER_HOST", "0.0.0.0"),
        port=int(os.environ.get("ROUTER_PORT", "4000")),
    )
