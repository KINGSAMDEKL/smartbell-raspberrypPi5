"""Connectivity monitor with hysteresis + local keep-warm.

Probes the CLOUD PROVIDER endpoint (not a generic internet ping — a captive LAN
can answer DNS but not reach Groq), and flips ONLINE/OFFLINE only after N
consecutive identical results (hysteresis) so a flaky link doesn't thrash.

State machine:
    ONLINE  --(fail_threshold consecutive probe failures)--> OFFLINE
    OFFLINE --(ok_threshold  consecutive probe successes)--> ONLINE
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

from .config import RouterConfig

log = logging.getLogger("llm_router.monitor")

ONLINE = "online"
OFFLINE = "offline"


class ConnectivityMonitor:
    def __init__(self, cfg: RouterConfig):
        self.cfg = cfg
        # Optimistic start when a key is configured; otherwise offline.
        self.state = ONLINE if cfg.groq_api_key else OFFLINE
        self._ok = 0
        self._fail = 0
        self._last_probe_ok: bool | None = None
        self._last_probe_at: float = 0.0
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    # ── public ──────────────────────────────────────────────
    @property
    def online(self) -> bool:
        return self.state == ONLINE and bool(self.cfg.groq_api_key)

    def current_target(self) -> str:
        """Which backend to route to right now."""
        return ONLINE if self.online else OFFLINE

    def snapshot(self) -> dict:
        return {
            "mode": self.current_target(),
            "state": self.state,
            "groq_key_configured": bool(self.cfg.groq_api_key),
            "groq_model": self.cfg.groq_model,
            "local_model": self.cfg.local_model,
            "ok_streak": self._ok,
            "fail_streak": self._fail,
            "last_probe_ok": self._last_probe_ok,
            "last_probe_age_s": round(time.monotonic() - self._last_probe_at, 1) if self._last_probe_at else None,
        }

    def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            self._task = None

    # ── internals ───────────────────────────────────────────
    async def _probe_once(self) -> bool:
        if not self.cfg.groq_api_key:
            return False
        url = f"{self.cfg.groq_base_url}/models"
        headers = {"Authorization": f"Bearer {self.cfg.groq_api_key}"}
        try:
            async with httpx.AsyncClient(timeout=4.0) as c:
                r = await c.get(url, headers=headers)
            return r.status_code == 200
        except Exception:
            return False

    def _apply(self, ok: bool) -> None:
        self._last_probe_ok = ok
        self._last_probe_at = time.monotonic()
        if ok:
            self._ok += 1
            self._fail = 0
            if self.state == OFFLINE and self._ok >= self.cfg.ok_threshold:
                self.state = ONLINE
                log.info("connectivity → ONLINE (Groq reachable)")
        else:
            self._fail += 1
            self._ok = 0
            if self.state == ONLINE and self._fail >= self.cfg.fail_threshold:
                self.state = OFFLINE
                log.info("connectivity → OFFLINE (falling back to local model)")

    async def _keep_local_warm(self) -> None:
        """Best-effort tiny request so the local model is hot when needed."""
        if not self.cfg.keep_warm:
            return
        try:
            async with httpx.AsyncClient(timeout=8.0) as c:
                await c.post(
                    f"{self.cfg.local_base_url}/chat/completions",
                    json={"model": self.cfg.local_model,
                          "messages": [{"role": "user", "content": "ping"}],
                          "max_tokens": 1, "stream": False},
                )
        except Exception:
            pass  # local not up yet — fine

    async def _loop(self) -> None:
        while not self._stop.is_set():
            self._apply(await self._probe_once())
            await self._keep_local_warm()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.cfg.probe_interval)
            except asyncio.TimeoutError:
                pass
