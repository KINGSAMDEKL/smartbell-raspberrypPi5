"""Connectivity-aware OpenAI-compatible router (FastAPI).

Exposes ONE keyless endpoint to the SmartBell backend:
    POST /v1/chat/completions   → forwarded to Groq (online) or llama.cpp (offline)
    GET  /v1/models             → simple model list
    GET  /health                → current mode + monitor snapshot

Routing:
  * monitor decides ONLINE/OFFLINE (hysteresis, provider-probe).
  * ONLINE  → Groq, with the API key injected and the model rewritten.
  * OFFLINE → local llama.cpp (llama-server), model rewritten to the local model.
  * Per-request safety net: if an ONLINE call fails, fall back to local once.

The backend stays keyless: point its LLM endpoint at http://<router>:4000
(NO trailing /v1 — the backend appends /v1/chat/completions itself).
Upstream base URLs (GROQ_BASE_URL / LOCAL_BASE_URL) END in /v1; this module
appends '/chat/completions'.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import RouterConfig, load_config
from .monitor import ConnectivityMonitor, ONLINE, OFFLINE

log = logging.getLogger("llm_router")


def target_base_and_model(cfg: RouterConfig, target: str) -> tuple[str, str, dict]:
    """Resolve (base_url, model, headers) for a routing target."""
    if target == ONLINE:
        headers = {"Authorization": f"Bearer {cfg.groq_api_key}"} if cfg.groq_api_key else {}
        return cfg.groq_base_url, cfg.groq_model, headers
    return cfg.local_base_url, cfg.local_model, {}


async def _forward(cfg: RouterConfig, target: str, body: dict) -> dict:
    base, model, headers = target_base_and_model(cfg, target)
    payload = dict(body)
    payload["model"] = model            # rewrite model id for the chosen backend
    payload.setdefault("stream", False)
    async with httpx.AsyncClient(timeout=cfg.request_timeout) as c:
        r = await c.post(f"{base}/chat/completions", json=payload, headers=headers)
        r.raise_for_status()
        return r.json()


def create_app(cfg: RouterConfig | None = None) -> FastAPI:
    cfg = cfg or load_config()
    monitor = ConnectivityMonitor(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        monitor.start()
        try:
            yield
        finally:
            await monitor.stop()

    app = FastAPI(title="SmartBell LLM Router", lifespan=lifespan)
    app.state.monitor = monitor
    app.state.cfg = cfg

    @app.get("/health")
    async def health():
        return monitor.snapshot()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "auto", "object": "model"},
            {"id": cfg.groq_model, "object": "model"},
            {"id": cfg.local_model, "object": "model"},
        ]}

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        body = await request.json()
        target = monitor.current_target()
        try:
            return JSONResponse(await _forward(cfg, target, body))
        except Exception as exc:  # noqa: BLE001
            # Per-request safety net: a failed ONLINE call falls back to local.
            if target == ONLINE:
                log.warning("online call failed (%s) — falling back to local", exc)
                try:
                    return JSONResponse(await _forward(cfg, OFFLINE, body))
                except Exception as exc2:  # noqa: BLE001
                    log.error("local fallback also failed: %s", exc2)
                    return JSONResponse({"error": {"message": "All LLM backends unreachable."}}, status_code=502)
            log.error("local call failed: %s", exc)
            return JSONResponse({"error": {"message": "Local LLM unreachable."}}, status_code=502)

    return app


app = create_app()
