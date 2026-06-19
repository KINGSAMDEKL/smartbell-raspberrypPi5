# Testing SmartBell on macOS (Hackintosh) with Groq

This is the exact, end-to-end procedure to run and test SmartBell on a Mac using
**Groq** as the LLM, so you can evaluate its **performance and accuracy**. No
Raspberry Pi and no hardware are needed — the display, bell, emergency button and
LED all run in **simulate** mode.

> Verified: the backend boots, installs **42 tools** at startup, and serves the
> display/login routes. The only environment gotchas are pinned dependencies and
> the Python version — both covered below.

---

## 0. Prerequisites & gotchas (read first)

| Requirement | Why |
|-------------|-----|
| **Python 3.11+** | The backend uses `str \| None` SQLAlchemy annotations (need 3.10+); 3.11 is recommended. macOS's system Python may be too old — use Homebrew (`brew install python@3.11`) or pyenv. |
| **Install the PINNED `backend/requirements.txt`** | ⚠️ **Do NOT `pip install fastapi` unpinned.** Newer FastAPI/Starlette changed `TemplateResponse` and the HTML pages break with `unhashable type: 'dict'`. The repo pins `fastapi==0.115.0` etc. — install exactly those. |
| **The LLM router is mandatory for Groq** | The backend talks **keyless** to an OpenAI-compatible endpoint and appends `/v1/chat/completions`. It cannot call Groq directly (Groq needs an `Authorization` header). The router injects the key and rewrites the model. |
| A **Groq API key** | Free at <https://console.groq.com> |
| Simulate the hardware | macOS has no GPIO; run the edge services with their `--simulate` flags. |

---

## 1. Get the code + a virtual environment

```bash
git clone https://github.com/KINGSAMDEKL/smartbell-raspberrypPi5.git smartbell && cd smartbell
python3.11 -m venv .venv
source .venv/bin/activate
python -V        # must be 3.11+
```

## 2. Install dependencies (pinned)

```bash
# Backend (PINNED — important)
pip install -r backend/requirements.txt

# LLM router (FastAPI proxy)
pip install -r requirements-router.txt

# Edge clients core (display + bell, simulate mode) — no hardware libs
pip install -r requirements.txt
```
*(Skip `requirements-pi.txt` — those are GPIO/Blinka libraries for the Pi only.)*

## 3. Seed the database

```bash
cd backend
export DATABASE_URL="sqlite:///./smartbell.db"
python -m app.seed --reset
cd ..
```
This creates ~20 staff, classes (Form 1A … Form 4C), subjects, the base
timetable and bell slots. **Login accounts** use password **`smartbell123`**:
- `admin` (System Admin — full read, ring bell)
- teachers e.g. `amina`, `daniel`, `anna` (for testing schedule *changes*)

## 4. Start the LLM router (Terminal A) → Groq

```bash
source .venv/bin/activate
export GROQ_API_KEY="gsk_...your key..."
export GROQ_MODEL="llama-3.3-70b-versatile"     # strong tool-calling on Groq
export GROQ_BASE_URL="https://api.groq.com/openai/v1"
PYTHONPATH=src python -m llm_router               # serves on :4000
```
Verify it sees Groq (in another shell):
```bash
curl -s http://localhost:4000/health
# {"mode":"online","state":"online","groq_key_configured":true,...}
```
> If `mode` is `offline`, your key is missing/invalid or there's no internet —
> the router would then look for a local llama.cpp server (not needed on Mac).

## 5. Start the backend (Terminal B)

```bash
source .venv/bin/activate
cd backend
export DATABASE_URL="sqlite:///./smartbell.db"
export SECRET_KEY="any-long-random-string-at-least-32-chars"
export OLLAMA_BASE_URL="http://localhost:4000"   # → the router (NO trailing /v1)
export LLM_MODEL="auto"                            # router maps to the Groq model
export LLM_REQUEST_TIMEOUT="120"
uvicorn app.main:app --host 127.0.0.1 --port 8000
```
Open <http://localhost:8000>, log in as `admin` / `smartbell123`.

## 6. Test in the chat UI

Try queries (read-only, should answer fast and correctly):
- "What is the timetable for Form 2C today?"
- "Who teaches Physics?"
- "What is happening right now?"
- "What time is break?"
- "List all teachers and their workload"

Try a **write** (two-phase confirm) — log in as a teacher (e.g. `amina`):
- "Postpone my Period 3 for Form 2C by 10 minutes because of a lab setup"
  → the assistant previews the change and asks to confirm
- Reply "yes" → it commits, audits, and the class display updates.

Watch Groq's **speed** (replies in ~1–3 s) and **accuracy** (correct tool +
arguments, correct confirm-before-write behaviour).

## 7. Measure routing accuracy (the probe harness)

`probe_agent.py` fires a battery of representative utterances at the model
through the router (→ Groq) and records the tool + arguments it picked vs the
expected one — this is your **accuracy report**.

```bash
cd backend
export OLLAMA_BASE_URL="http://localhost:4000"   # router → Groq
export LLM_MODEL="auto"
python probe_agent.py
# → prints a per-case pass/fail summary and writes probe_results.json
```
*(It probes the base tool set by default; that is the right baseline accuracy
measure.)*

## 8. See the full appliance in simulate mode (optional, no hardware)

Each in its own terminal (all `source .venv/bin/activate` first):

```bash
# Class display (writes frames/frame.png — open it to see the screen)
python run.py --backend simulate --url http://localhost:8000 --class "Form 1A"

# Bell player (logs the sound it would play on each scheduled/triggered ring)
BELL_MODE=simulate PYTHONPATH=src python -m bell_player

# Emergency override (press Enter to toggle the alarm)
EMG_MODE=simulate PYTHONPATH=src python -m emergency_override --simulate

# Status LED (logs heartbeat / ringing / emergency)
LED_MODE=simulate PYTHONPATH=src python -m led_indicator --simulate
```
You can also open the web bell monitor at <http://localhost:8000/bell-monitor>
(it plays a Web-Audio bell) and a class display at
<http://localhost:8000/display/Form%201A>.

---

## 9. Optional: let Groq format tables itself

By default the backend renders timetables/lists in code (safe for small models).
With Groq's 70B you can hand presentation to the model. Add this once, right
after `_upgrade.install()` in `backend/app/main.py`'s startup:
```python
_upgrade.enable_model_formatting()   # ONLY with the strong online model
```

## 10. Troubleshooting

| Symptom | Fix |
|--------|-----|
| `unhashable type: 'dict'` on a page | You installed unpinned FastAPI. `pip install -r backend/requirements.txt` (pinned). |
| `Could not reach the language model` | Router not running, or `OLLAMA_BASE_URL` wrong. It must be `http://localhost:4000` (no `/v1`). |
| `/health` shows `offline` | Bad/missing `GROQ_API_KEY`, no internet, or wrong `GROQ_MODEL`. |
| 401 / auth errors to Groq | You pointed the backend straight at Groq. Always go through the router. |
| `ModuleNotFoundError: sqlalchemy` etc. | venv not activated, or deps not installed for *this* Python. |
| Bell plays nothing on Mac | Use `BELL_MODE=simulate` (macOS has no `aplay`); the web bell-monitor also works. |

---

## What you need to ADD to start testing
1. A **Groq API key** (`GROQ_API_KEY`).
2. **Python 3.11+** and the **pinned** dependencies.
3. Nothing else — no Pi, no llama.cpp, no hardware. Everything else is in the repo.
