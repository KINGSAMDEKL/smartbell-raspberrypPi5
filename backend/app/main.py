"""
SmartBell — application entry point.

Serves:
  * the auth API (/api/auth/*)
  * HTML pages (login, chat, class display)
Pages are protected by checking the session cookie and redirecting to /login
when needed. Deeper feature routers (chat, admin, display) are mounted in
later phases.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from fastapi import Depends, FastAPI, Request, WebSocket
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.api import admin as admin_api
from app.api import auth as auth_api
from app.api import chat as chat_api
from app.api import display as display_api
from app.api.deps import get_current_user_optional
from app.core.config import settings
from app.db.base import Base
from app.db.session import engine
from app.models.db_models import User

# Ensure tables exist (safe no-op if already created / seeded)
import app.models.db_models  # noqa: F401  (register models)
Base.metadata.create_all(engine)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

app = FastAPI(title=f"{settings.APP_NAME} — {settings.SCHOOL_NAME}")


# ── Lifecycle: start/stop the bell scheduler ────────────────────
@app.on_event("startup")
async def on_startup():
    from app.services import notifier
    from app.services.bell_scheduler import start_scheduler
    from app.services.week_generator import ensure_weeks_exist
    from app.db.session import session_scope
    # Capture the main event loop FIRST so the sync→async push bridge is live
    # before the scheduler starts (R14.4: first bell ring can be delivered).
    notifier.bind_event_loop(asyncio.get_running_loop())
    # Generate active week timetables if not exist
    db = session_scope()
    try:
        ensure_weeks_exist(db)
    finally:
        db.close()
    start_scheduler()
    # Install the extended 40+ agentic tool catalogue (additive, idempotent).
    # Brings the agent from 17 → 42 tools and wires the new handlers. Safe no-op
    # if already installed or if the upgrade package is absent.
    try:
        from app.services import smartbell_agent_upgrade as _upgrade
        _upgrade.install()
        # Let the strong ONLINE model (e.g. Groq Llama-3.3-70B) present
        # timetables/lists itself rather than the in-code renderer. Controlled by
        # ENABLE_MODEL_FORMATTING (default on). Turn OFF when serving the local 3B,
        # which is not reliable enough to format tables.
        if os.environ.get("ENABLE_MODEL_FORMATTING", "true").lower() in ("1", "true", "yes"):
            _upgrade.enable_model_formatting()
    except Exception:
        pass
    # Pre-warm the LLM prompt cache in the background (decision B): pay the cold
    # prompt-ingestion pass now so the first real chat message is fast, not a
    # multi-minute cold hit. Fire-and-forget; never blocks startup, never raises.
    asyncio.create_task(_prewarm_llm())


async def _prewarm_llm():
    """Warm the llama.cpp prompt-prefix cache with the real system+tools prefix."""
    try:
        import httpx
        from sqlalchemy import select as _select
        from app.db.session import session_scope
        from app.models.db_models import User as _User
        from app.services.context import build_system_prompt
        from app.services.agent import TOOLS

        _db = session_scope()
        try:
            user = _db.scalars(_select(_User)).first()
            if user is None:
                return
            sys_prompt = build_system_prompt(_db, user)
        finally:
            _db.close()
        payload = {
            "model": settings.LLM_MODEL,
            "temperature": settings.LLM_TEMPERATURE,
            "stream": False,
            "tools": TOOLS,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": "hello"},
            ],
        }
        async with httpx.AsyncClient(timeout=settings.LLM_REQUEST_TIMEOUT) as client:
            await client.post(f"{settings.OLLAMA_BASE_URL}/v1/chat/completions", json=payload)
    except Exception:
        pass  # warm-up is best-effort; never affects startup


@app.on_event("shutdown")
def on_shutdown():
    from app.services.bell_scheduler import stop_scheduler
    stop_scheduler()


# ── Session auto-renewal middleware ─────────────────────────────
from starlette.middleware.base import BaseHTTPMiddleware
from fastapi import Response

class SessionRenewalMiddleware(BaseHTTPMiddleware):
    """Renew the JWT cookie on every authenticated request (activity-based expiry).

    The login and logout endpoints manage the cookie themselves, so they are
    excluded — otherwise logout's cookie deletion would be immediately undone by
    re-issuing a fresh cookie from the still-valid request token.
    """

    _SKIP_PATHS = {"/api/auth/logout", "/api/auth/login"}

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if request.url.path in self._SKIP_PATHS:
            return response
        # Only renew on successful authenticated requests
        if response.status_code < 400:
            token = request.cookies.get(settings.COOKIE_NAME)
            if token:
                from app.core.security import decode_access_token, create_access_token
                payload = decode_access_token(token)
                if payload:
                    # Issue a fresh token with new expiry
                    new_token = create_access_token(
                        user_id=int(payload["sub"]),
                        role=payload.get("role", ""),
                    )
                    response.set_cookie(
                        key=settings.COOKIE_NAME,
                        value=new_token,
                        max_age=settings.SESSION_MINUTES * 60,
                        httponly=True,
                        secure=settings.COOKIE_SECURE,
                        samesite="lax",
                        path="/",
                    )
        return response

app.add_middleware(SessionRenewalMiddleware)


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# ── API routers ─────────────────────────────────────────────────
app.include_router(auth_api.router)
app.include_router(chat_api.router)
app.include_router(admin_api.router)
app.include_router(display_api.router)

# ── WebSocket (separate from REST router) ───────────────────────
@app.websocket("/ws/chat/{conversation_id}")
async def ws_chat(websocket: WebSocket, conversation_id: str):
    await chat_api.chat_websocket(websocket, conversation_id)


@app.websocket("/ws/display/{class_name}")
async def ws_display(websocket: WebSocket, class_name: str):
    await display_api.display_websocket(websocket, class_name)


@app.websocket("/ws/bell-monitor")
async def ws_bell_monitor(websocket: WebSocket):
    await display_api.bell_monitor_websocket(websocket)


# ── Common template context ─────────────────────────────────────
def _ctx(request: Request, **extra) -> dict:
    base = {
        "request": request,
        "app_name": settings.APP_NAME,
        "school_name": settings.SCHOOL_NAME,
        "assistant_name": settings.ASSISTANT_NAME,
    }
    base.update(extra)
    return base


# ── Pages ───────────────────────────────────────────────────────
@app.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    user: User | None = Depends(get_current_user_optional),
):
    if user is not None:
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse("login.html", _ctx(request))


@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    user: User | None = Depends(get_current_user_optional),
):
    if user is None:
        return RedirectResponse(url="/login", status_code=302)
    # Chat UI is built in Phase 4; placeholder until then.
    chat_tpl = TEMPLATES_DIR / "chat.html"
    if chat_tpl.exists():
        return templates.TemplateResponse("chat.html", _ctx(request))
    return HTMLResponse(
        f"<h1>Welcome, {user.display_name}</h1>"
        f"<p>Role: {user.role.value}</p>"
        f"<p>Chat UI coming in Phase 4.</p>"
        f'<form method="post" action="/api/auth/logout"><button>Logout</button></form>'
    )


@app.get("/display/{class_name}", response_class=HTMLResponse)
def display_page(request: Request, class_name: str):
    """Public display page for a class (Pi/tablet kiosk)."""
    return templates.TemplateResponse("display.html", _ctx(request, class_name=class_name))


@app.get("/bell-monitor", response_class=HTMLResponse)
def bell_monitor_page(
    request: Request,
    user: User | None = Depends(get_current_user_optional),
):
    """Bell monitor page — shows bell queue + plays audio at ring times.

    Admin-only (same access rule as the Admin Panel): unauthenticated users are
    sent to /login and non-admins are sent back to the chat home.
    """
    if user is None:
        return RedirectResponse(url="/login", status_code=302)
    from app.api.deps import is_admin_like
    if not is_admin_like(user):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse("bell_monitor.html", _ctx(request))


@app.get("/admin", response_class=HTMLResponse)
def admin_page(
    request: Request,
    user: User | None = Depends(get_current_user_optional),
):
    if user is None:
        return RedirectResponse(url="/login", status_code=302)
    from app.api.deps import is_admin_like
    if not is_admin_like(user):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse("admin.html", _ctx(request))


@app.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    user: User | None = Depends(get_current_user_optional),
):
    if user is None:
        return RedirectResponse(url="/login", status_code=302)
    return templates.TemplateResponse("settings.html", _ctx(request))


@app.get("/healthz")
def healthz():
    return {"status": "ok", "app": settings.APP_NAME, "school": settings.SCHOOL_NAME}
