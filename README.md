# SmartBell — Raspberry Pi 5 Implementation & Engineering Plan

> **LLM-Integrated SmartBell Schedule Management System** — a single Raspberry
> Pi 5 (8 GB) runs the FastAPI backend, an agentic LLM (online **and** offline),
> a class-status **display**, and a physical **bell**. This document is the
> authoritative engineering plan: it states *what the system does* and *exactly
> how to build it*, end-to-end, so any team member, supervisor, or new
> contributor can implement it without further explanation.

---

## Table of Contents

1. [System overview](#1-system-overview)
2. [Engineering implementation strategy (phases)](#2-engineering-implementation-strategy-phases)
3. [Technology stack](#3-technology-stack)
4. [Why agentic tool-calling — not RAG or fine-tuning](#4-why-agentic-tool-calling--not-rag-or-fine-tuning)
5. [Full system architecture](#5-full-system-architecture)
6. [The Brain — model strategy (online + offline)](#6-the-brain--model-strategy-online--offline)
7. [Online/offline connectivity-aware router](#7-onlineoffline-connectivity-aware-router)
8. [Backend logic (agent loop, tools, two-phase confirm)](#8-backend-logic-agent-loop-tools-two-phase-confirm)
   - [The tool catalogue — 17 base, 42 at runtime](#the-tool-catalogue--17-base-42-at-runtime)
   - [Coordinator: Command Broker · Scheduler · Emergency Override](#coordinator-components-command-broker--scheduler--emergency-override)
   - [Database structure](#database-structure)
9. [Chat flow](#9-chat-flow)
10. [Command → display & bell flow](#10-command--display--bell-flow)
11. [Bell subsystem — patterns, sounds & audio pipeline](#11-bell-subsystem--patterns-sounds--audio-pipeline)
12. [Display subsystem — SPI (Pattern B) client](#12-display-subsystem--spi-pattern-b-client)
13. [Hardware architecture & wiring](#13-hardware-architecture--wiring)
14. [Hardware BOM](#14-hardware-bom)
15. [Software BOM](#15-software-bom)
16. [Operating system & runtime](#16-operating-system--runtime)
17. [Installation & deployment](#17-installation--deployment)
18. [Configuration reference](#18-configuration-reference)
19. [Testing & verification](#19-testing--verification)
20. [Repository layout & implementation status](#20-repository-layout--implementation-status)
21. [Security & data integrity](#21-security--data-integrity)
22. [Run the full stack on your machine (pre-Pi testing)](#22-run-the-full-stack-on-your-machine-pre-pi-testing)

---

## 1. System overview

SmartBell lets teachers and administrators manage timetables, schedule changes,
and a physical bell through **natural-language conversation** with an AI
assistant. Schedule changes (postpone, cancel, swap, extend, self-study),
display updates, and bell rings happen in real time, every change is audited,
and the bell timing **cascades** automatically when a slot moves.

This implementation targets a **single Raspberry Pi 5 (8 GB)** acting as the
whole appliance:

- **Backend** — FastAPI app, SQLite database, scheduler, WebSocket push.
- **Brain** — an agentic LLM using **tool-calling**, served two ways: a cloud
  model (Groq) when the internet is up, and a local model (**llama.cpp**) when it
  is down, selected automatically by a connectivity-aware router.
- **Display** — a 2.8" ILI9341 SPI TFT shows live class status (Pattern B).
- **Bell** — a MAX98357A I²S amplifier + speaker plays bell patterns directly
  from the Pi.

### System block diagram

```mermaid
flowchart TB
    subgraph U["👥 USERS"]
        T["Teachers &amp; Admins<br/>natural-language chat"]
        V["Classroom viewers"]
    end

    subgraph APP["🍓 RASPBERRY PI 5 — SmartBell Appliance"]
        direction TB
        subgraph CMP[" Compute &amp; data "]
            direction LR
            BE["🧩 Backend &amp; Agent<br/>FastAPI · 42 tools · RBAC · audit"]
            BRAIN["🧠 Hybrid Brain<br/>llama.cpp 3B + Groq 70B"]
            DATA[("🗄️ Data<br/>SQLite · timetable · bell queue")]
        end
        subgraph IO[" Edge I/O "]
            direction LR
            DISP["🖥️ Display<br/>2.8in ILI9341 (SPI)"]
            BELL["🔔 Bell<br/>MAX98357A I²S → speaker"]
            CLK["⏰ RTC ML2020"]
        end
    end

    subgraph CLOUD["☁️ CLOUD (when online)"]
        GROQ["Groq API<br/>Llama-3.3-70B"]
    end

    T -->|chat| BE
    V -->|watch| DISP
    BE <-->|tool-calling| BRAIN
    BE --> DATA
    BE -->|live status| DISP
    BE -->|ring events| BELL
    BRAIN -. online .-> GROQ
    CLK -. timekeeping .-> BE

    classDef users fill:#e8f0fe,stroke:#1a73e8,color:#15233b;
    classDef appliance fill:#eef7ee,stroke:#2e7d32,color:#13351a;
    classDef cloud fill:#fff4e5,stroke:#ef6c00,color:#3b2611;
    class T,V users;
    class BE,BRAIN,DATA,DISP,BELL,CLK appliance;
    class GROQ cloud;
```

> **Legend** — 🟦 users · 🟩 Pi appliance (compute & edge I/O) · 🟧 cloud. Solid
> arrows = data/commands; dotted = online link / timekeeping.

---

## 2. Engineering implementation strategy (phases)

The build is delivered in five phases. Each phase is independently testable.

```mermaid
flowchart LR
    P1["Phase 1<br/>Backend + DB<br/>seed timetable"] --> P2["Phase 2<br/>Agentic LLM<br/>tool-calling"]
    P2 --> P3["Phase 3<br/>Online/offline<br/>router"]
    P3 --> P4["Phase 4<br/>Display client<br/>(SPI, Pattern B)"]
    P4 --> P5["Phase 5<br/>Bell subsystem<br/>(I2S audio)"]
```

| Phase | Deliverable | Done when |
|-------|-------------|-----------|
| 1 | FastAPI backend, SQLAlchemy models, base→live week generation, seed data, auth/RBAC | Timetable queryable via REST; displays render |
| 2 | Agent (17 base tools → 42 with the upgrade, two-phase confirm, validation, audit), llama.cpp (llama-server) serving | Chat can query and (confirm-)write schedule changes |
| 3 | Connectivity-aware LLM router (Groq ↔ local 3B) | Chat works online; auto-falls back offline |
| 4 | SPI display client (this repo) | 2.8" panel shows live status, updates on push |
| 5 | Bell player (I²S WAV playback) + scheduler wiring | Bells ring on schedule with correct patterns |

---

## 3. Technology stack

| Layer | Technology | Role |
|-------|-----------|------|
| Language | **Python 3.11** | Backend, agent, router, display client |
| Web framework | **FastAPI** + Uvicorn | REST + WebSocket server |
| ORM / DB | **SQLAlchemy 2.0** + **SQLite** (Postgres-ready) | Live timetable, bell queue, audit |
| Scheduler | **APScheduler** | Bell ring jobs, week generation |
| LLM serving (cloud) | **Groq** OpenAI-compatible API | Online brain (Llama-3.3-70B) |
| LLM serving (local) | **llama.cpp** (`llama-server`, GGUF Q4_K_M) | Offline brain (Qwen2.5-3B) |
| LLM routing | **FastAPI + httpx** (this repo) | Online/offline selection |
| Frontend | Vanilla JS, **Jinja2**, Web Audio API, Chart.js, Marked.js | Chat UI, admin, kiosk displays |
| Display (edge) | **Pillow**, **Adafruit Blinka**, `adafruit-circuitpython-rgb-display`, **lgpio** | 2.8" ILI9341 SPI rendering |
| Bell audio | **ALSA** (`aplay`) + I²S `hifiberry-dac` overlay | MAX98357A playback |
| Real-time | WebSocket push (`notifier.py`, `call_soon_threadsafe`) | Live display/bell updates |
| Auth | JWT cookie sessions, 10-min idle timeout | RBAC, password-gated writes |
| OS | **Raspberry Pi OS Lite 64-bit (Bookworm)** | Host |

---

## 4. Why agentic tool-calling — not RAG or fine-tuning

SmartBell is an **action agent** that performs governed operations on live,
structured data — not a document Q&A bot. The model's job is **routing +
argument extraction**; the **truth lives in the database**, enforced by code.

```mermaid
flowchart TB
    REQ["User request<br/>'cancel my Period 5'"]
    REQ --> A{"Architecture"}
    A --> RAG["RAG<br/>retrieve text → generate"]
    A --> FT["Fine-tuning<br/>train on utterance→action"]
    A --> TC["Tool-calling<br/>model picks function + args"]
    RAG --> RX["✗ cannot ACT<br/>✗ hallucinates tables<br/>✗ data is live/relational"]
    FT --> FX["✗ costly, slow to iterate<br/>✗ brittle when tools change<br/>✗ still needs RBAC in code"]
    TC --> TY["✓ model routes, code executes<br/>✓ schema/enum-validated args<br/>✓ RBAC + audit in code"]
    TY --> WIN["CHOSEN"]
```

| Approach | Verdict | Reason |
|----------|---------|--------|
| **RAG** | Rejected | Timetables are live relational rows, not documents; RAG can *describe* but **cannot act** (13 of 42 tools are writes); small models hallucinate retrieved tables. |
| **Fine-tuning** | Rejected | Needs a labelled (utterance→action) dataset + retraining whenever a tool/param changes; iteration is hours vs seconds; and RBAC/confirm/audit must still live in code regardless. |
| **Tool-calling** ✅ | **Chosen** | The model **chooses a typed function + arguments**; code does validation, the DB write, formatting, permissions, audit, and push. A single `TOOL_DEFS` list drives both the model-facing tools and the executor's validation, so they can't drift. Every fixed-value parameter is `enum`-constrained. |

**Guarantee:** schedule data only ever comes from the database via code. The
worst case is an awkwardly phrased reply — never a fabricated schedule. Upgrading
the model improves *routing*, never correctness or safety.

---

## 5. Full system architecture

```mermaid
flowchart TB
    subgraph CLIENTS["👥 CLIENTS"]
        BR["Browser — chat / admin"]
        KIOSK["Class-display viewers"]
    end

    subgraph PI["🍓 RASPBERRY PI 5 (8 GB) — APPLIANCE"]
      direction TB
      subgraph BE["⚙️ SmartBell backend — FastAPI"]
        direction TB
        AGENT["Agent engine<br/>42 tools · two-phase confirm"]
        VAL["validation_service<br/>RBAC + conflicts"]
        TT["timetable_ops<br/>live-table reads/writes"]
        SCHED["bell_scheduler<br/>APScheduler"]
        NOTE["notifier<br/>WebSocket push"]
      end
      subgraph BRAIN["🧠 Hybrid brain"]
        ROUTER["LLM router<br/>online/offline + fallback"]
        LOCAL["llama.cpp<br/>llama-server (3B)"]
      end
      subgraph EDGE["🔌 Edge I/O"]
        DISPCLI["SPI display client"]
        BELLPLAY["Bell player (I²S)"]
        PANEL["2.8in ILI9341"]
        AMP["MAX98357A → speaker"]
        RTC["RTC ML2020"]
      end
      DB[("🗄️ SQLite<br/>base · live · audit")]
    end

    subgraph CLOUD["☁️ CLOUD (when online)"]
        GROQ["Groq API<br/>Llama-3.3-70B"]
    end

    BR -->|WebSocket chat| AGENT
    KIOSK -->|HTTP / WS| NOTE
    AGENT --> VAL --> TT --> DB
    AGENT -->|/v1/chat/completions| ROUTER
    ROUTER -->|ONLINE| GROQ
    ROUTER -->|OFFLINE| LOCAL
    TT --> NOTE
    SCHED --> DB
    SCHED --> NOTE
    NOTE -->|push update| DISPCLI --> PANEL
    NOTE -->|push ring| BELLPLAY --> AMP
    RTC -. keeps time offline .-> BE

    classDef cloud fill:#fff4e5,stroke:#ef6c00,color:#3b2611;
    classDef be fill:#eef3fb,stroke:#1565c0,color:#13233b;
    classDef brain fill:#f3e8fd,stroke:#7b1fa2,color:#2a123b;
    classDef edge fill:#eef7ee,stroke:#2e7d32,color:#13351a;
    class GROQ cloud;
    class AGENT,VAL,TT,SCHED,NOTE be;
    class ROUTER,LOCAL brain;
    class DISPCLI,BELLPLAY,PANEL,AMP,RTC edge;
```

> **Legend** — 🟦 backend services · 🟪 hybrid brain (router + llama.cpp) · 🟩 edge I/O · 🟧 cloud. The bell pipeline (scheduler → notifier → bell player → amp) and the display pipeline (notifier → display client → panel) are fully on-device; only the brain reaches the cloud when online.

### Communication protocols

| Path | Protocol | Purpose |
|------|----------|---------|
| Browser ↔ backend | HTTP REST + WebSocket | Auth, CRUD, streaming chat |
| Backend ↔ LLM router | HTTP `POST /v1/chat/completions` | Tool-calling inference |
| Router ↔ Groq / llama.cpp | HTTP (OpenAI-compatible) | Cloud or local model |
| Backend ↔ display client | WebSocket `/ws/display/{class}` | Live schedule updates |
| Backend ↔ bell player | WebSocket / local call | Ring events |
| Display client ↔ panel | SPI + DC/RST GPIO | Pixels to the TFT |
| Bell player ↔ amp | I²S (GPIO18/19/21) | Audio to the speaker |

---

## 6. The Brain — model strategy (online + offline)

The single most important architectural decision in this project is **how the
LLM is provided**. SmartBell is an *action agent* on live institutional data, so
the brain must be (a) **accurate enough to route write commands**, (b) **fast
enough** for classroom use, and (c) **available even without internet**. No
single model on our hardware satisfies all three — so we use a **hybrid brain**.

| Mode | Model | Serving | Tool-calling | Latency | Role |
|------|-------|---------|:-----------:|---------|------|
| **Online** | **Llama-3.3-70B** (or Qwen2.5-72B) | **Groq** API (free tier) | ✅ writes + queries | ~1–3 s | **Primary** — full accuracy, frees Pi RAM |
| **Offline** | **Qwen2.5-3B-Instruct** Q4_K_M | **llama.cpp** (`llama-server`) on the Pi | ⚠️ queries reliable, writes degraded | ~5–15 s warm | **Fallback** — keeps the school running with no internet |

Both speak the identical OpenAI tool-calling API, so the backend is unchanged
when the brain switches.

### 6.1 Why a small offline-only LLM (3B) is NOT enough on its own

A fully-offline 3B is *tempting* (private, free, no internet) but **fails the
core job** — and we have the evidence from SmartBell's own model probing:

- **It mis-routes write commands.** A 3B handles read-only lookups acceptably but
  routes *commands* to the wrong tool — e.g. sending "cancel Period 5" to a
  *lookup* tool instead of `modify_period`. For a tool that teachers rely on to
  actually cancel/postpone classes, unreliable write-routing is disqualifying.
- **Prompt-only "ask before acting" failed 0/12** on the 3B — it committed
  immediately. (We fixed this *architecturally* with two-phase confirm, but it
  shows the model cannot be trusted with judgment.)
- **It hallucinates structured data.** Handed exact rows, a 3B retypes tables
  with dropped/invented rows and, on follow-ups, fabricates whole schedules.
- **Weak multi-step reasoning.** Batch/scoped operations ("self-study all my
  Physics periods next week") and "this week vs next week" reasoning are beyond
  it.

**Conclusion:** a 3B is usable for *queries and demos*, but **must not be the
sole brain** for a system that performs governed schedule changes.

### 6.2 Why a strong offline-only LLM (7B+) is NOT feasible on our hardware

"Then just run the 7B locally and stay offline" — we measured why that does not
work on a **Raspberry Pi 5 / 8 GB, CPU-only, no GPU**:

| Constraint | Reality on the Pi 5 | Consequence |
|-----------|---------------------|-------------|
| **Memory** | 7B Q4_K_M ≈ 4.7 GB + ~1.5 GB KV @ 8k = **~6–7 GB**, alongside the OS + FastAPI + SQLite + display + bell | RAM-starved; risks OOM under load |
| **Cold start** | First call ingests the ~4,700-token tool schema → **~10–16 min** | Unusable on boot / first message |
| **Warm latency** | **~30–90 s per reply** (CPU-only, 4 cores) | Too slow for live classroom use |
| **No GPU** | The Pi 5 has no LLM accelerator | The single biggest limiter; can't be tuned away |

So a *strong* model offline is too slow and too big; a *small* model offline is
too inaccurate. **Neither offline-only option is acceptable** for reliable,
responsive write actions.

### 6.3 Why the hybrid architecture is superior

The hybrid resolves every constraint at once:

- **Accuracy when it matters** — the online 70B routes writes reliably and
  reasons over multi-step/batch requests; this is the *primary* path.
- **Speed** — Groq returns in ~1–3 s, far better than any local CPU inference.
- **Zero RAM cost online** — the heavy model lives in the cloud, leaving the Pi's
  8 GB for the backend, display and bell.
- **Continuity offline** — when the link drops, the local 3B keeps the school
  operating (queries + confirm-protected actions) instead of going dark.
- **Graceful degradation, not failure** — connectivity is detected and switched
  automatically (with hysteresis + per-request fallback, §7); staff see an
  online/offline indicator on the display.
- **Cost** — Groq's free tier makes the powerful path **$0**; no GPU purchase.
- **Fits the deployment reality** — a Tanzanian school's internet is intermittent;
  a system that *only* works online, or *only* works (poorly) offline, is the
  wrong design. Hybrid is the honest fit.

> The 3B's weaker offline write-routing is **bounded** by the deterministic
> safety layer (§8): RBAC, scheduling validation and two-phase confirm run in
> code regardless of the model — so the worst offline case is "the assistant
> asks again," **never** a wrong, silent change. Intelligence buys better
> routing and presentation; it never holds the security, data integrity or audit.

### 6.4 Engineering decision matrix

| Option | Accuracy (writes) | Latency | RAM on Pi | Works offline | Cost | Verdict |
|--------|:----------------:|:-------:|:---------:|:-------------:|:----:|---------|
| Offline 3B only | ❌ unreliable | ✅ fast | ✅ ~3 GB | ✅ | $0 | ❌ unsafe for writes |
| Offline 7B only | ✅ good | ❌ 30–90 s | ⚠️ ~6–7 GB | ✅ | $0 | ❌ too slow/heavy on Pi |
| Online 70B only | ✅ excellent | ✅ 1–3 s | ✅ ~0 | ❌ dies offline | $0 (free tier) | ❌ no continuity |
| **Hybrid (70B + 3B)** | ✅ online / ⚠️ bounded offline | ✅ / ⚠️ | ✅ | ✅ | $0 | ✅ **chosen** |

### 6.5 Why llama.cpp (not Ollama) for the local model

We serve the local 3B with **llama.cpp's `llama-server`**, not Ollama, because on
constrained Pi hardware the low-level control matters:

- **Tool-calling control** — launch with `--jinja` so the OpenAI endpoint emits
  `tool_calls` (required for the agent).
- **Latency control** — `--reasoning off` (no hidden "thinking" tokens) and
  `--swa-full` (keeps the prompt-prefix cache so warm turns stay fast) and
  `-fa on` (flash attention) — flags Ollama does not expose as directly.
- **Lower overhead** — no extra daemon/abstraction layer; we pick the exact GGUF
  quant (Q4_K_M / IQ4_XS) to fit 8 GB.
- **Consistency** — Groq, llama.cpp and the router all speak the same
  OpenAI-compatible API, so one code path serves both modes.

Local launch (Pi):
```bash
llama-server -m models/Qwen2.5-3B-Instruct-Q4_K_M.gguf \
  -c 8192 --jinja --reasoning off --swa-full -fa on \
  -t 4 -tb 4 --alias qwen2.5-3b --host 127.0.0.1 --port 8080
```

Serving parameters held constant in both modes: `temperature=0.3` (consistent
tool selection), bounded agent loop (`max_tool_iterations=5`), and a request
timeout high enough to absorb a local cold start.

---

## 7. Online/offline connectivity-aware router

A small local proxy exposes one OpenAI-compatible endpoint to the backend
(keyless) and forwards to **Groq** (online) or **llama.cpp** (offline). It adds
the Groq API key, so the backend needs no code change — it simply points its
LLM endpoint at the router. (The backend setting is historically named
`OLLAMA_BASE_URL`; it is just an OpenAI-compatible base URL and now targets the
router, which fronts llama.cpp.)

```mermaid
flowchart TD
    BE["Backend<br/>LLM endpoint → localhost:4000"] --> R["LLM router :4000"]
    R --> ST{"state"}
    ST -->|ONLINE| G["Groq API<br/>+ Authorization key"]
    ST -->|OFFLINE| L["llama.cpp :8080<br/>llama-server · qwen2.5-3b"]
    MON["Monitor: probe Groq /models<br/>every 10 s"] -.sets.-> ST
    G -. "on error/429/timeout" .-> L
```

### Connectivity detection — state machine

The monitor probes the **provider endpoint** (not a generic internet ping, so a
captive LAN can't fool it), with **hysteresis** to prevent flapping, and keeps
the local model warm so the switch is instant.

```mermaid
stateDiagram-v2
    [*] --> ONLINE
    ONLINE --> OFFLINE: 2 consecutive probe failures
    OFFLINE --> ONLINE: 2 consecutive probe successes
    ONLINE: ONLINE — route to Groq
    OFFLINE: OFFLINE — route to local 3B<br/>(keep model warm)
```

Routing rules:
1. State = ONLINE → forward to Groq.
2. State = OFFLINE → forward to the local llama.cpp 3B.
3. **Per-request safety net:** even when ONLINE, a failed Groq call falls back to
   local for that single request.
4. The current mode is exposed at `/health` and surfaced on the display as a
   small "☁ online / ⛰ offline" indicator.

---

## 8. Backend logic (agent loop, tools, two-phase confirm)

### The tool catalogue — 17 base, **42 at runtime**

> **Why 17 *and* 42?** SmartBell *ships* with **17 broad, consolidated tools** —
> the safe default for a small model (fewer tools = better routing on a 3B). At
> startup the **agent upgrade** (`smartbell_agent_upgrade.install()`, §20)
> expands this to **42 tools** by adding granular query + action tools. This is
> the right design now that a strong **online 70B** is available: more, sharper
> tools give clearer intent and broader capability, while the broad tools remain
> for the offline 3B. The 17 were never a limit — they were the small-model
> baseline; 42 is the agentic target.

| Layer | Tools | Breakdown |
|-------|:-----:|-----------|
| Base (always loaded) | 17 | 10 query · 6 write · 1 control |
| + Upgrade (installed at startup) | +25 | +18 query · +7 write |
| **Total active** | **42** | **28 query · 13 write · 1 control** |

**Base 17** — `lookup_timetable`, `lookup_person`, `lookup_subject`,
`school_status`, `bell_schedule`, `list_staff`, `search_info`,
`check_availability`, `get_history`, `list_changes` · `modify_period`,
`notify_class`, `ring_bell`, `manage_request`, `assign_teacher`, `school_event`
· `confirm_action`.

**+18 query** — `current_datetime`, `teacher_timetable`, `teacher_workload`,
`teacher_info`, `class_subjects`, `class_week_timetable`, `class_now`,
`period_at_time`, `available_teachers`, `room_availability`, `unassigned_slots`,
`pending_requests`, `search_timetable`, `subject_info`, `user_profile`,
`todays_overrides`, `school_overview`, `next_bell`.

**+7 write** — `reschedule_class_day`, `adjust_bell_slot`, `running_late`,
`request_cover`, `approve_request`, `broadcast_announcement`, `stop_bell`.

(Full catalogue + handler mapping: `backend/app/services/smartbell_agent_upgrade/AGENT_UPGRADE.md`.)

Design rules enforced in code (apply to all 42):
- **Single-source catalogue** — one `TOOL_DEFS` projects both the model-facing
  tool list and the executor's required-param validation (can't drift).
- **Enum-constrained params** — every fixed-value argument is restricted.
- **Total executor** — `execute_tool` validates unknown tool / missing param and
  converts any handler exception into a structured error; it never raises.
- **Two-phase confirm + RBAC + audit** apply to every write tool (old and new).
- **Presentation** — offline (3B) renders tables in code (`formatting.py`);
  online (70B) may present tool data itself (`enable_model_formatting()`).

### Agent loop with two-phase preview/confirm

Prompt-only "ask before acting" fails on small models, so confirmation is
**architectural**: a write previews + validates and stores a TTL'd one-shot
`PendingAction`; only an explicit `confirm_action` (or a natural "yes/ndiyo/
sawa") commits. Pushes fire **only** on commit.

```mermaid
flowchart TD
    M["User message"] --> SP["Build per-user system prompt + 42 tools"]
    SP --> LLM["LLM via router"]
    LLM --> TCk{"tool_call?"}
    TCk -->|no| REPLY["Stream natural-language reply"]
    TCk -->|query| QEXE["execute query tool"] --> FMT["code formats table/answer"] --> REPLY
    TCk -->|write| RBAC{"RBAC + scheduling valid?"}
    RBAC -->|no| DENY["Polite refusal / clarify"] --> REPLY
    RBAC -->|yes| PREV["Phase 1: PREVIEW<br/>store TTL PendingAction"] --> ASK["'Confirm?'"] --> REPLY
    ASK --> CONF{"user confirms?"}
    CONF -->|yes| COMMIT["Phase 2: COMMIT<br/>write live table + audit"]
    COMMIT --> CASC["bell cascade if needed"]
    COMMIT --> PUSH["push update → display(s)"]
    CASC --> PUSH
    PUSH --> REPLY
    CONF -->|no / new command| REPLY
```

### Coordinator components (Command Broker · Scheduler · Emergency Override)

Mapping the COORDINATOR layer to real code:

| Component | States | Implemented as | Status |
|-----------|--------|----------------|:------:|
| **Command Broker** | listening → parsing → writing | The agentic loop: chat WebSocket (`api/chat.py`) → `run_agent` (LLM routes) → `execute_tool` (two-phase write) | ✅ (as the agent loop) |
| **Scheduler** | idle → ringing | `bell_scheduler.py` (APScheduler reads `active_bell_queue`, fires rings) + `bell_player` plays them | ✅ |
| **Emergency Override** | monitoring → override → cooldown | `src/emergency_override` — interrupt-driven GPIO panic button → CONTINUOUS alarm, **independent of the LLM**, with a local-audio fallback | ✅ |

The Emergency Override is deliberately decoupled: a physical panic/stress button
on **GPIO26** fires a `gpiozero` interrupt that rings the emergency pattern via
the backend (`POST /api/display/emergency`) — or, if the backend is unreachable,
**directly through local bell audio** — so the alarm works even with no internet
and no LLM. A status **LED** (`src/led_indicator`, **GPIO27**) shows
heartbeat (idle) / blink (ringing) / fast-blink (emergency). Both run in
**simulate** mode for testing without hardware.

#### Command Broker

The "Command Broker" is **not a separate module** — it is the **agent loop**
itself, implemented by `api/chat.py` (the chat WebSocket) + `run_agent()` in
`services/agent.py`. Its three states map directly to code:

- **Listening** — the chat WebSocket (`/ws/chat`) receives the user's message.
  A deterministic shortcut first checks for a plain affirmation ("yes / ndiyo /
  sawa") when a preview is pending, so a confirm never depends on the model.
- **Parsing** — it builds the per-user system prompt + the **42 tools** and
  calls the LLM through the router; the model parses the natural language and
  returns a `tool_call` with extracted arguments (no keyword routing).
- **Writing** — for a write tool, `execute_tool` validates (RBAC + scheduling),
  produces a **preview**, and stores a TTL'd `PendingAction`; only an explicit
  confirm commits the change, writes the audit row, and pushes the update.

The loop is bounded (`LLM_MAX_TOOL_ITERATIONS`) and streams the reply word‑by‑word.

```mermaid
flowchart TD
    L["LISTENING<br/>chat WebSocket receives message"] --> AFF{"affirmation<br/>&amp; pending preview?"}
    AFF -->|yes| CMT["commit pending (confirm_action)"] --> RPL["stream reply"]
    AFF -->|no| P["PARSING<br/>build prompt + 42 tools → LLM (router)"]
    P --> TC{"tool_call?"}
    TC -->|no| RPL
    TC -->|query| Q["execute query → format result"] --> RPL
    TC -->|write| W["WRITING<br/>validate RBAC + scheduling → preview<br/>store TTL PendingAction"] --> ASK["ask 'confirm?'"] --> RPL
    RPL --> L
```

Key files: `api/chat.py`, `services/agent.py` (`run_agent`, `execute_tool`),
`services/pending_actions.py`.

#### Scheduler

The "Scheduler" is the **existing** `services/bell_scheduler.py` — an
**APScheduler `BackgroundScheduler`** running inside the FastAPI process. *(We
did not add a new scheduler; this is how the current one works.)* It is
**deterministic and LLM‑independent** — the bell rings by the clock, not by the
model.

How it is implemented:
- `start_scheduler()` registers a **midnight cron job** (`daily_rebuild`) and
  immediately calls `rebuild_daily_schedule()`.
- `rebuild_daily_schedule()` clears old `bell_*` jobs, then reads the **LIVE
  `ActiveBellQueue`** (this week, today, `is_active`). For every slot whose
  `actual_start` is still in the future it adds an APScheduler **cron trigger**
  that calls `ring_bell()` at that exact time. Weekends and `holiday`/`mute`
  overrides ⇒ no jobs. (Falls back to base `bell_slots` if no live queue exists.)
- `ring_bell(slot_label, pattern, kind)` logs the ring, publishes MQTT (if
  enabled), and calls `notifier.push_bell_ring(pattern)` → the bell monitors and
  the Pi **`bell_player`** play the sound.
- `reschedule_today()` re‑runs the rebuild **immediately** after a mid‑day bell
  change (e.g. a shortened break / late start), so new times take effect now
  instead of waiting for midnight.

State mapping (honest): **IDLE** = the daemon waiting for the next cron trigger;
**RINGING** = `ring_bell()` executing + the push. There is **no separate
"cooldown" state on the Pi** — the daemon simply returns to waiting for the next
job (the *cooldown* the 4.3 diagram shows lived in the old ESP32 firmware state
machine; on the Pi a looping `CONTINUOUS` pattern is instead stopped by a stop
event, handled by `bell_player`).

```mermaid
flowchart TD
    S["start_scheduler()<br/>APScheduler BackgroundScheduler"] --> RB["rebuild_daily_schedule()"]
    RB --> G{"weekend OR<br/>holiday/mute override?"}
    G -->|yes| IDLE["IDLE — no jobs today"]
    G -->|no| RD["read LIVE ActiveBellQueue<br/>(this week · today · is_active)"]
    RD --> JOBS["add one cron job per slot<br/>at actual_start → ring_bell()"]
    JOBS --> IDLE
    IDLE --> F{"a slot's time reached?"}
    F -->|yes| RING["RINGING — ring_bell()<br/>log + MQTT + push_bell_ring(pattern)"]
    RING --> IDLE
    MID["mid-day bell change →<br/>reschedule_today()"] -. rebuild .-> RB
    MN["00:00 cron →<br/>daily_rebuild"] -. rebuild .-> RB
```

Key files: `services/bell_scheduler.py` (`start_scheduler`,
`rebuild_daily_schedule`, `ring_bell`, `reschedule_today`); reads
`ActiveBellQueue`; rings via `notifier.push_bell_ring`.

#### Emergency Override

Implemented in `src/emergency_override/` — an **interrupt‑driven** panic/stress
button that rings the emergency alarm **independently of the LLM**, with a
state machine and a graceful fallback.

- **Monitoring** — a `gpiozero` `Button` on **GPIO26** registers an interrupt
  (`when_pressed`); the service idles until it fires.
- **Override (ACTIVE)** — on press, `activate()` rings the `CONTINUOUS` pattern.
  **Primary:** `POST /api/display/emergency` → the backend pushes the ring to
  every bell monitor + an emergency notice to all displays. **Fallback:** if the
  backend is unreachable, it rings **locally** through `bell_player` — so the
  alarm works with no internet and no LLM.
- **Cooldown** — `clear()` stops the alarm and enters a short cooldown dwell
  before returning to IDLE (debounces re‑triggering).

```mermaid
flowchart TD
    IDLE["IDLE — monitoring GPIO26 (interrupt)"] --> PR{"button pressed?"}
    PR -->|yes| ACT["ACTIVE — activate()"]
    ACT --> POST{"POST /api/display/emergency OK?"}
    POST -->|yes| BK["backend: ring CONTINUOUS<br/>+ broadcast to displays"]
    POST -->|"no (offline)"| LOC["FALLBACK — bell_player rings<br/>CONTINUOUS locally (loop)"]
    BK --> CL{"cleared? (press / clear)"}
    LOC --> CL
    CL -->|yes| CD["COOLDOWN — stop alarm, dwell Ns"]
    CD --> IDLE
```

Key files: `src/emergency_override/service.py` (state machine + fallback),
`app.py` (button wiring / simulate), backend `POST /api/display/emergency`.

### Database structure

SmartBell uses a **dual-layer** relational schema (SQLite dev / PostgreSQL prod),
**18 tables**. Base tables are the immutable template; live tables are what the
LLM reads, displays show, and actions modify; overrides + logs are the audit.

**Layered overview** — how the 18 tables group, and how base → live → audit flows:

```mermaid
flowchart TB
    subgraph TPL["📐 REFERENCE — immutable template"]
        direction LR
        TE["timetable_entries<br/>weekly base"]
        BS["bell_slots<br/>daily bell template"]
        TV["timetable_versions"]
    end
    subgraph LIVE["🟢 LIVE — editable · read by LLM / displays / bell"]
        direction LR
        AW["active_week_timetable"]
        NW["next_week_timetable"]
        AB["active_bell_queue"]
        NB["next_week_bell_queue"]
    end
    subgraph CORE["👤 IDENTITY &amp; SCHOOL STRUCTURE"]
        direction LR
        U["users"]
        US["user_settings"]
        C["classes"]
        R["rooms"]
        SUB["subjects"]
        TA["teaching_assignments"]
    end
    subgraph AUD["📝 OVERRIDES &amp; AUDIT"]
        direction LR
        SO["schedule_overrides"]
        CL["command_logs"]
    end
    subgraph MISC["💬 CHAT &amp; 🔌 HARDWARE"]
        direction LR
        CONV["conversations"]
        MSG["messages"]
        DEV["devices"]
    end

    TE -->|"Sunday regen"| AW
    TE --> NW
    BS -->|"Sunday regen"| AB
    BS --> NB
    AW -->|"every commit"| SO
    SO --> CL

    classDef tpl fill:#eef3fb,stroke:#1565c0,color:#13233b;
    classDef live fill:#eef7ee,stroke:#2e7d32,color:#13351a;
    classDef core fill:#f6f1fb,stroke:#6a1b9a,color:#2a123b;
    classDef aud fill:#fff4e5,stroke:#ef6c00,color:#3b2611;
    classDef misc fill:#eceff1,stroke:#607d8b,color:#1b2733;
    class TE,BS,TV tpl;
    class AW,NW,AB,NB live;
    class U,US,C,R,SUB,TA core;
    class SO,CL aud;
    class CONV,MSG,DEV misc;
```

**Entity relationships** (keys + the main foreign-key links):

```mermaid
erDiagram
    USERS ||--o| USER_SETTINGS : has
    USERS ||--o{ TEACHING_ASSIGNMENTS : teaches
    SUBJECTS ||--o{ TEACHING_ASSIGNMENTS : in
    CLASSES ||--o{ TEACHING_ASSIGNMENTS : for
    CLASSES ||--o| ROOMS : "home room"
    CLASSES ||--o{ TIMETABLE_ENTRIES : has
    SUBJECTS ||--o{ TIMETABLE_ENTRIES : of
    USERS ||--o{ TIMETABLE_ENTRIES : teaches
    ROOMS ||--o{ TIMETABLE_ENTRIES : in
    TIMETABLE_VERSIONS ||--o{ TIMETABLE_ENTRIES : versions
    TIMETABLE_ENTRIES ||..|| ACTIVE_WEEK_TIMETABLE : "generates (Sun)"
    BELL_SLOTS ||..|| ACTIVE_BELL_QUEUE : "generates (Sun)"
    CLASSES ||--o{ ACTIVE_WEEK_TIMETABLE : "live week"
    CLASSES ||--o{ NEXT_WEEK_TIMETABLE : "next week"
    USERS ||--o{ SCHEDULE_OVERRIDES : "created by"
    CLASSES ||--o{ SCHEDULE_OVERRIDES : affects
    SCHEDULE_OVERRIDES ||--o{ COMMAND_LOGS : "audited by"
    USERS ||--o{ COMMAND_LOGS : issued
    USERS ||--o{ CONVERSATIONS : owns
    CONVERSATIONS ||--o{ MESSAGES : contains
    CLASSES ||--o{ DEVICES : "display for"

    ACTIVE_WEEK_TIMETABLE {
        int id PK
        date week_start_date
        int class_id FK
        int weekday "0=Mon..4=Fri"
        int period_number
        int subject_id FK
        int teacher_id FK
        int room_id FK
        enum status "NORMAL/POSTPONED/CANCELLED/SWAPPED/SELF_STUDY/SUBSTITUTE"
        time original_start_time
        time original_end_time
        time actual_start_time
        time actual_end_time
        text reason
        int modified_by FK
        datetime modified_at
    }
    ACTIVE_BELL_QUEUE {
        int id PK
        date week_start_date
        int weekday
        int sequence
        str label
        enum kind
        int period_number
        time original_start
        time original_end
        time actual_start
        time actual_end
        enum ring_pattern "SINGLE/DOUBLE/LONG/MELODY/CONTINUOUS"
        bool is_active
        text reason
    }
    SCHEDULE_OVERRIDES {
        str id PK
        enum event_type
        enum status
        date target_date
        int class_id FK
        int period_number
        int delta_minutes
        int swap_with_period
        text message
        int created_by FK
        datetime created_at
    }
```

#### Table catalogue (18)

| Group | Table | Purpose |
|-------|-------|---------|
| **Identity & access** | `users` | Staff: name, title, role, contact, auth hash |
| | `user_settings` | Per-user UI prefs (theme, font, etc.) |
| **School structure** | `classes` | Form/stream (e.g. Form 2C), home room, class teacher |
| | `rooms` | Rooms & labs (capacity, `is_lab`) |
| | `subjects` | Subjects: name, code, `is_core` |
| | `teaching_assignments` | Authority source: teacher × subject × class |
| **Bell skeleton** | `bell_slots` | Fixed daily bell template (assembly/periods/breaks/lunch/end) |
| **Base timetable** | `timetable_entries` | Immutable weekly template (class×weekday×period → subject/teacher/room), versioned |
| | `timetable_versions` | Base-timetable version history (admin reset) |
| **Live timetable** | `active_week_timetable` | **THIS week, editable** — what the LLM/displays read, actions modify |
| | `next_week_timetable` | Next week (advance planning) |
| **Live bell** | `active_bell_queue` | **THIS week's live bell timing** — scheduler reads this; cascades on change |
| | `next_week_bell_queue` | Next week's bell timing |
| **Overrides & audit** | `schedule_overrides` | Permanent record of every dynamic change (who/what/when/why) |
| | `command_logs` | Every NL command + interpreted tool/args + result |
| **Chat** | `conversations` | Chat sessions per user |
| | `messages` | Chat messages (user/assistant/tool, tool_calls JSON) |
| **Hardware** | `devices` | Registered bell + display devices (status, class, last seen) |

#### How the layers interact

- **Base → Live:** a Sunday job regenerates `active_week_*` and `next_week_*`
  from `timetable_entries` + `bell_slots` (all rows `NORMAL`).
- **Live edits:** a confirmed write updates the `active_week_timetable` /
  `active_bell_queue` row **in place** (`status`, `actual_*` times, `reason`,
  `modified_by/at`) and inserts a `schedule_overrides` audit row.
- **Bell cascade:** changing one `active_bell_queue` slot recomputes all later
  `actual_start/actual_end` times for the day.
- **The LLM only ever reads the LIVE tables**, so it sees real current state —
  never the immutable base.

---

## 9. Chat flow

End-to-end path of a single conversational command (e.g., "Postpone Period 3
Form 2C by 10 minutes").

```mermaid
sequenceDiagram
    autonumber
    participant U as User (browser)
    participant WS as WebSocket
    participant AG as Agent
    participant RT as LLM router
    participant LM as Groq / local 3B
    participant DB as Live tables + audit
    participant DS as Display(s)

    U->>WS: "postpone P3 Form 2C by 10 min"
    WS->>AG: message
    AG->>RT: prompt + 42 tools
    RT->>LM: /v1/chat/completions
    LM-->>AG: tool_call modify_period(postpone,...)
    AG->>AG: validate RBAC + scheduling
    AG-->>U: Phase 1 preview "Confirm?"
    U->>WS: "yes"
    WS->>AG: confirm
    AG->>DB: Phase 2 commit + ScheduleOverride
    AG->>DS: push update
    AG-->>U: "Period 3 postponed. New start 09:30."
```

---

## 10. Command → display & bell flow

How a committed change propagates to the physical world.

```mermaid
sequenceDiagram
    autonumber
    participant AG as Agent / scheduler
    participant DB as Live tables
    participant NO as notifier
    participant DC as Display client (SPI)
    participant BP as Bell player (I2S)

    AG->>DB: commit change (e.g., extend break)
    AG->>DB: cascade bell queue times
    AG->>NO: push_class_update("Form 2C")
    AG->>NO: push_bell_ring(pattern) (when a slot fires)
    NO-->>DC: {"type":"update"}
    DC->>DB: GET /api/display/Form 2C
    DB-->>DC: JSON state
    DC->>DC: render → SPI panel
    NO-->>BP: {"type":"ring","pattern":"DOUBLE"}
    BP->>BP: aplay double.wav via MAX98357A
```

---

## 11. Bell subsystem — patterns, sounds & audio pipeline

The Pi plays bell audio **locally** through the MAX98357A I²S amplifier (no
ESP32/MQTT in this single-Pi deployment). The `bell_scheduler` fires ring events;
the **bell player** maps the pattern to a WAV and plays it with `aplay`.

### Ring patterns

| Pattern | Tone profile | Duration | Trigger | WAV file |
|---------|-------------|----------|---------|----------|
| SINGLE | 880 Hz | 3 s | Period start/end | `single.wav` |
| DOUBLE | 1047 Hz ×2 | 1.5 s + gap + 1.5 s | Break | `double.wav` |
| LONG | 660 Hz | 5 s | Lunch | `long.wav` |
| MELODY | C5→E5→G5→C6 | 8 s | Assembly | `melody.wav` |
| CONTINUOUS | 1200/800 Hz alternating | until stop | Emergency | `continuous.wav` |

### Pattern → audio flow

```mermaid
flowchart TD
    EV["Ring event (pattern)"] --> MAP["sounds.json:<br/>pattern → file + volume"]
    MAP --> EX{"file exists?"}
    EX -->|yes| PLAY["aplay file via I2S (MAX98357A)"]
    EX -->|no| SYN["fallback: synth tone (sox)"]
    PLAY --> SPK["Speaker 4 ohm 3W"]
    SYN --> SPK
    CONT{"CONTINUOUS?"} -.loop until stop.-> PLAY
```

### Where to source the WAVs (royalty-free)

| Source | License | Use |
|--------|---------|-----|
| Pixabay SFX (`pixabay.com/sound-effects`) | Royalty-free, no attribution | Bells, chimes, alarms |
| Mixkit (`mixkit.co/free-sound-effects`) | Free, no attribution | Bells + emergency alarms |
| Freesound (`freesound.org`) | CC0 / CC-BY (per file) | Real recordings, variety |
| BBC Sound Effects (`sound-effects.bbcrewind.co.uk`) | Free educational (RemArc) | High-quality archival bells |

Prepare each file uniformly (mono, 44.1 kHz, 16-bit, normalised):

```bash
ffmpeg -i raw.mp3 -ac 1 -ar 44100 -sample_fmt s16 -af "loudnorm,atrim=0:5" single.wav
```

Emergency should use a distinct **alarm/klaxon** timbre so it is unmistakable.
Files live in `assets/sounds/`, mapped by `assets/sounds/sounds.json`.

---

## 12. Display subsystem — SPI (Pattern B) client

The class display is a **2.8" ILI9341 SPI TFT** driven by a Python client
(`src/smartbell_display/`). On a Pi 5 an SPI panel cannot host a browser, so the
client **draws the screen itself** from the same API the web page uses — this is
**Pattern B**.

```mermaid
flowchart LR
    REST["GET /api/display/{class}"] --> API["api.py<br/>REST + WebSocket"]
    WS["WS /ws/display/{class}"] --> API
    API --> MODEL["model.py<br/>DisplayState"]
    MODEL --> REND["renderer.py<br/>PIL 320x240"]
    REND --> BACK["backends.py<br/>ILI9341 / simulator"]
    BACK --> PANEL["2.8in panel"]
    APP["app.py<br/>1 fps loop · refetch on push/poll"] -.drives.-> API
    APP -.drives.-> BACK
```

### Render-decision flow

```mermaid
flowchart TD
    R(["render(state)"]) --> AL{"alarm ringing?"}
    AL -->|yes| EM["EMERGENCY screen<br/>flashing red + ⚠ warning triangle + message"] --> DONE([image])
    AL -->|no| ERR{"error?"}
    ERR -->|yes| OFF["Offline screen (red dot)"] --> DONE
    ERR -->|no| HDR["header bar — colour = status"]
    HDR --> SESS{"in session?"}
    SESS -->|yes| NOW["subject + status badge<br/>countdown + bar<br/>next event"] --> FOOT
    SESS -->|no| IDLE["idle message + next event"] --> FOOT["footer: link + date + sync + AI mode"]
    FOOT --> DONE
```

### What a class display looks like

**Normal (a lesson in progress):**

```
┌────────────────────────────────────────────────┐
│ FORM 1A                                09:42     │  ← header, colour = status
├────────────────────────────────────────────────┤
│ NOW                                              │
│ Mathematics                          [POSTPONED] │  ← subject + status badge
│ Period 3 · Mr. Mushi                             │
│                                                  │
│ Ends in                                          │
│ 12 min                 ▓▓▓▓▓▓▓▓░░░░░░░░           │  ← countdown + progress bar
│                                                  │
│ Next:  Break  ·  10:20                           │  ← next event
├────────────────────────────────────────────────┤
│ ● live          Fri 2026-06-19      upd 09:42:01 │  ← footer (link · date · sync)
└────────────────────────────────────────────────┘
```

**Emergency (alarm ringing)** — the whole screen flashes red, shows a yellow
**⚠ warning triangle**, the word **EMERGENCY**, and the emergency message:

```
┌────────────────────────────────────────────────┐   (black bar)
│ FORM 1A                                09:42     │
│                                                  │
│                      ◣!◢                         │  ← yellow warning triangle
│                                                  │   on a flashing-red field
│                   EMERGENCY                      │
│            Fire drill — evacuate calmly          │  ← alarm message
│ ● live          Fri 2026-06-19      upd 09:42:01 │
└────────────────────────────────────────────────┘
```

The alarm is driven by the backend's emergency notification (from the panic
button or an admin/LLM emergency): the display client sets an `alarm` flag on an
`emergency` WebSocket notice and clears it when the emergency is cleared. The
red field **flashes once per second** and the alarm view **overrides** the
normal layout so it is unmistakable from across the room.

### Colours (full specification)

Every colour the display uses (defined in `renderer.py`):

| Element | Colour | Hex |
|---------|--------|-----|
| Screen background | dark navy | `#10161E` |
| Primary text | near-white | `#ECF0F4` |
| Secondary / muted text | grey | `#96A2AE` |
| Bars / dividers | slate-card | `#1A222D` |
| Status — **Normal** | 🟩 green | `#2E7D32` |
| Status — **Postponed** | 🟧 orange | `#EF6C00` |
| Status — **Cancelled** | 🟥 red | `#C62828` |
| Status — **Swapped** | 🟦 blue | `#1565C0` |
| Status — **Self-study** | 🟪 purple | `#6A1B9A` |
| Status — **Substitute** | 🟦 teal | `#00838F` |
| Idle / off-hours header | slate | `#37474F` |
| Connection dot — online | green | `#4CAF50` |
| Connection dot — offline | red | `#C62828` |
| **Emergency banner (flash bright)** | red | `#D32F2F` |
| **Emergency banner (flash dim)** | dark red | `#821616` |
| **Warning triangle** | yellow | `#FFD600` |

The **header bar colour always equals the current period's status**, and the
matching status word appears as a badge — so a teacher glancing at the screen
reads the state from colour alone. A pure-Pillow **simulator** backend renders
frames to PNG for development without hardware.

---

## 13. Hardware architecture & wiring

The SPI display, the I²S bell, and the RTC use **non-overlapping** Pi 5 resources.
The bell's I²S pins (**GPIO18/19/21**) are never touched by the SPI display.

```mermaid
flowchart LR
    subgraph PI["Raspberry Pi 5 — 40-pin header"]
        direction TB
        P33["3.3V · pin 1/17"]
        P5["5V · pin 2"]
        GND["GND · pin 6/9"]
        G8["GPIO8 CE0 · pin 24"]
        G25["GPIO25 · pin 22"]
        G24["GPIO24 · pin 18"]
        G10["GPIO10 MOSI · pin 19"]
        G11["GPIO11 SCLK · pin 23"]
        G9["GPIO9 MISO · pin 21"]
        I18["GPIO18 BCLK · pin 12"]
        I19["GPIO19 LRC · pin 35"]
        I21["GPIO21 DIN · pin 40"]
        BAT["BAT connector (J5)"]
    end
    subgraph TFT["2.8in ILI9341 SPI"]
        direction TB
        TV["VCC"]
        TL["LED"]
        TG["GND"]
        TCS["CS"]
        TR["RESET"]
        TD["DC"]
        TM["MOSI"]
        TSCK["SCK"]
        TMI["MISO"]
    end
    subgraph AMP["MAX98357A + speaker"]
        direction TB
        AV["VIN"]
        AG["GND"]
        AB["BCLK"]
        AL["LRC"]
        AD["DIN"]
        SPK(["Speaker 4 ohm 3W"])
    end
    RTCB["ML2020 RTC battery"]

    P33 --- TV
    P33 --- TL
    GND --- TG
    G8 --- TCS
    G25 --- TR
    G24 --- TD
    G10 --- TM
    G11 --- TSCK
    G9 --- TMI
    P5 --- AV
    GND --- AG
    I18 --- AB
    I19 --- AL
    I21 --- AD
    AV -. "1000uF + 0.1uF to GND" .- AG
    AD --> SPK
    BAT --- RTCB

    classDef disp fill:#1565c0,stroke:#0d47a1,color:#fff;
    classDef bell fill:#37474f,stroke:#263238,color:#fff;
    class TFT,TV,TL,TG,TCS,TR,TD,TM,TSCK,TMI disp;
    class AMP,AV,AG,AB,AL,AD,SPK bell;
```

### Pin map

| Device | Pin | Pi BCM | Pi physical |
|--------|-----|--------|-------------|
| TFT | VCC / LED | 3.3 V | 1 / 17 |
| TFT | GND | GND | 6 |
| TFT | CS | GPIO8 (CE0) | 24 |
| TFT | RESET | GPIO25 | 22 |
| TFT | DC | GPIO24 | 18 |
| TFT | MOSI / SCK / MISO | GPIO10 / 11 / 9 | 19 / 23 / 21 |
| Amp | VIN / GND | 5 V / GND | 2 / 9 |
| Amp | BCLK / LRC / DIN | GPIO18 / 19 / 21 | 12 / 35 / 40 |
| RTC | battery | BAT (J5) | — (not GPIO) |
| Panic button | one leg (other leg → GND) | GPIO26 | 37 |
| Status LED | anode via 330 Ω (cathode → GND) | GPIO27 | 13 |

A 1000 µF + 0.1 µF cap across the amp's VIN/GND keeps the 5 V rail stable during
loud rings.

---

## 14. Hardware BOM

| # | Component | Exact model / value | Qty |
|---|-----------|--------------------|-----|
| 1 | **Display** | 2.8" TFT SPI, 240×320, **ILI9341** (KMR-TM28028-SPI; XPT2046 touch unused) | 1 |
| 2 | Compute | **Raspberry Pi 5 (8 GB)** | 1 |
| 3 | Bell amp + DAC | **MAX98357A** I²S Class-D, 3.2 W | 1 |
| 4 | Speaker | **4 Ω, 3 W, 40 mm** | 1 |
| 5 | RTC battery | **Official Raspberry Pi RTC Battery — ML2020** (Pi 5 BAT connector) | 1 |
| 6 | Power supply | Official Pi 5 **27 W USB-C** (5.1 V/5 A) | 1 |
| 7 | Cooling | Official Pi 5 **Active Cooler** | 1 |
| 8 | Storage | **NVMe SSD (via HAT)** preferred, or microSD 64 GB A2/U3 | 1 |
| 9 | Panic button | **Momentary push button** (normally-open) for Emergency Override → GPIO26 | 1 |

### Passives & prototyping

| Component | Value / spec | Qty |
|-----------|--------------|-----|
| Resistors | 330 Ω, 1 kΩ, 4.7 kΩ, 10 kΩ, 100 kΩ | assorted 1/4 W kit |
| Capacitors | 0.1 µF, 100 µF, 470 µF, 1000 µF / 16 V | assorted kit |
| Status LED | 5 mm + 330 Ω series | ×2 |
| Breadboard | MB-102, 830 tie-point | 1 |
| Jumper wires | 120-pc Dupont kit | 1 |
| Perfboard | double-sided FR4, mixed pack | 1 |
| Headers / solder / T-Cobbler | 2.54 mm strips · 60/40 wire · 40-pin GPIO breakout | — |

---

## 15. Software BOM

| Component | Package / artifact | Where |
|-----------|--------------------|-------|
| Backend | FastAPI, Uvicorn, SQLAlchemy 2.0, APScheduler, httpx, Jinja2, PyJWT, paho-mqtt (optional) | bundled in `backend/` |
| Database | SQLite (dev) / PostgreSQL (prod) | Pi |
| Cloud LLM | Groq account + API key (Llama-3.3-70B) | groq.com |
| Local LLM | **llama.cpp** (`llama-server`) + **Qwen2.5-3B GGUF** (Q4_K_M) | Pi |
| LLM router | FastAPI + httpx (connectivity-aware proxy) | this repo |
| Display client | `requests`, `websocket-client`, `Pillow`, `adafruit-blinka`, `adafruit-circuitpython-rgb-display`, `lgpio` | this repo (`requirements*.txt`) |
| Bell audio | `alsa-utils` (`aplay`), `sox` (fallback tones), I²S overlay | Pi OS |
| Fonts | DejaVu Sans (bundled) | `assets/fonts/` |
| OS | Raspberry Pi OS Lite 64-bit (Bookworm) | Pi |

---

## 16. Operating system & runtime

- **OS:** Raspberry Pi OS **Lite 64-bit** (Bookworm). 64-bit is mandatory for
  LLM performance and to use all 8 GB; *Lite* (no desktop) frees RAM because the
  display is Pattern B (no browser).
- **Enable interfaces:** `dtparam=spi=on` (display) and `dtoverlay=hifiberry-dac`
  with `dtparam=audio=off` (I²S bell) in `/boot/firmware/config.txt`.
- **RTC:** plug the ML2020 into the BAT connector; enable trickle charging per
  the Raspberry Pi RTC docs.
- **Cooling + storage:** Active Cooler (sustained inference throttles otherwise);
  NVMe SSD strongly preferred for fast model loading.

### Memory budget (8 GB)

| Component | Approx RAM |
|-----------|-----------|
| OS (Lite) + FastAPI + SQLite | ~1.0–1.5 GB |
| Local 3B (Q4_K_M) + KV @ 8k | ~3 GB |
| Display client + bell player + router | ~0.3 GB |
| **Headroom** | comfortable |

> Online mode uses Groq, so the local 3B is only resident as the offline
> fallback — the Pi is never memory-starved.

---

## 17. Installation & deployment

```bash
# 1. Backend (SmartBell repo) — see that repo's setup
python -m app.seed --reset
uvicorn app.main:app --host 0.0.0.0 --port 8000

# 2. Local model (offline fallback) — llama.cpp llama-server
#    Build llama.cpp for the Pi 5, fetch the GGUF, and serve it:
cmake -B build -DGGML_NATIVE=ON && cmake --build build -j4
#    download Qwen2.5-3B-Instruct Q4_K_M GGUF into ./models, then:
./build/bin/llama-server -m models/Qwen2.5-3B-Instruct-Q4_K_M.gguf \
  -c 8192 --jinja --reasoning off --swa-full -fa on \
  -t 4 -tb 4 --alias qwen2.5-3b --host 127.0.0.1 --port 8080

# 3. LLM router (this repo) — keyless local endpoint with Groq key + failover
#    (configure GROQ_API_KEY etc. in its .env)

# 4. Display client (this repo)
git clone https://github.com/KINGSAMDEKL/smartbell-raspberrypPi5.git smartbell-pi && cd smartbell-pi
bash scripts/install.sh        # enables SPI, installs deps, seeds .env
# edit .env → SBD_CLASS, SBD_BASE_URL

# 5. Bell: enable I2S, place WAVs in assets/sounds/, wire MAX98357A
aplay assets/sounds/single.wav  # sanity test
```

### Services (systemd) on the Pi

```mermaid
flowchart LR
    BOOT([Pi boot]) --> S1["smartbell-backend.service"]
    BOOT --> S2["llama-server (local 3B)"]
    BOOT --> S3["smartbell-llm-router.service"]
    BOOT --> S4["smartbell-display.service"]
    BOOT --> S5["smartbell-bell.service"]
    BOOT --> S6["smartbell-emergency.service"]
    BOOT --> S7["smartbell-led.service"]
    S1 --> READY([appliance ready])
    S2 --> READY
    S3 --> READY
    S4 --> READY
    S5 --> READY
    S6 --> READY
    S7 --> READY
```

Each unit sets `Restart=always`; the display unit is included
(`systemd/smartbell-display.service`).

---

## 18. Configuration reference

### Backend (`backend/.env`)
```ini
# Historically named OLLAMA_BASE_URL; it is just an OpenAI-compatible base URL.
# Point it at the LLM router (NO trailing /v1 — the backend appends it).
OLLAMA_BASE_URL=http://localhost:4000        # → the LLM router
LLM_MODEL=auto                               # router maps to Groq or local
LLM_TEMPERATURE=0.3
LLM_REQUEST_TIMEOUT=900
TIMEZONE=Africa/Dar_es_Salaam
```

### LLM router (`.env`)
```ini
GROQ_BASE_URL=https://api.groq.com/openai/v1   # ends in /v1
GROQ_API_KEY=...
GROQ_MODEL=llama-3.3-70b-versatile
LOCAL_BASE_URL=http://localhost:8080/v1        # llama.cpp llama-server (ends in /v1)
LOCAL_MODEL=qwen2.5-3b                          # matches llama-server --alias
PROBE_INTERVAL=10
FAIL_THRESHOLD=2
OK_THRESHOLD=2
```

### Display client (`.env`) — see `.env.example`
```ini
SBD_CLASS=Form 1A
SBD_BASE_URL=http://localhost:8000
SBD_BACKEND=ili9341      # or "simulate"
SBD_ROTATION=90
SBD_GPIO_DC=24
SBD_GPIO_RST=25
```

---

## 19. Testing & verification

| Layer | How |
|-------|-----|
| Backend | `pytest` + Hypothesis (tool routing, RBAC, cascade, two-phase confirm) |
| Frontend | Vitest + fast-check + jsdom (kiosk helpers) |
| Agent (live) | `probe_agent.py` fires real tool-calls at the model → `probe_results.json` |
| Display client | `python run.py --backend simulate --once` renders a PNG with no hardware; CI runs a compile + simulator smoke test |
| Router | mocked Groq/llama.cpp; verify state flips with hysteresis and per-request fallback |
| Bell | `aplay` each WAV; confirm cascade reschedules same-day rings |

---

## 20. Repository layout & implementation status

```
sh/
├── README.md                         # this engineering plan
├── pyproject.toml                    # packaging + console script
├── requirements.txt                  # display client core deps (any machine)
├── requirements-pi.txt               # display client hardware deps (Pi only)
├── requirements-router.txt           # LLM router deps (fastapi/uvicorn/httpx)
├── .env.example                      # display client config
├── run.py                            # display client entry point
├── assets/
│   ├── fonts/                        # bundled DejaVu fonts
│   └── sounds/                       # bell sounds, one folder PER EVENT + sounds.json
│       ├── period/ break/ lunch/ assembly/ emergency/   # drop .wav/.mp3 here
│       └── sounds.json               # pattern → folder map
├── scripts/install.sh                # one-shot Pi installer
├── systemd/                          # backend, router, llama, bell, display, emergency, led units
├── backend/                          # BUNDLED SmartBell backend (FastAPI + agent + DB)
│   └── app/services/smartbell_agent_upgrade/   # 42-tool agentic upgrade (installed at startup)
└── src/
    ├── smartbell_display/            # SPI display client       [IMPLEMENTED]
    ├── llm_router/                   # online/offline LLM router [IMPLEMENTED]
    ├── bell_player/                  # I2S bell playback         [IMPLEMENTED]
    ├── emergency_override/           # GPIO panic button → alarm [IMPLEMENTED]
    └── led_indicator/                # status LED driver         [IMPLEMENTED]
```

| Module | Status |
|--------|--------|
| SPI display client (`smartbell_display`) | ✅ Implemented & tested (simulator + CI) |
| **LLM router (`llm_router`)** | ✅ **Implemented & tested** (connectivity monitor + routing + fallback) |
| **Bell player (`bell_player`) + sound folders** | ✅ **Implemented & tested** (simulate + pattern→file mapping) |
| **Emergency Override (`emergency_override`)** | ✅ **Implemented & tested** (panic-button state machine + local-audio fallback) |
| **Status LED (`led_indicator`)** | ✅ **Implemented & tested** (heartbeat / ringing / emergency) |
| **Agent upgrade (42 tools)** | ✅ **Implemented & tested** against the real agent (17 → 42) |
| SmartBell backend + agent | ✅ **Bundled** in `backend/` (from KINGSAMDEKL/smartbell) with the upgrade + `/api/display/emergency` wired |

---

## 21. Security & data integrity

- **RBAC in code** — every write checks the user's role/assignment before
  preview; security never depends on the model.
- **Two-phase confirm** — writes preview first; only an explicit confirm commits.
- **Audit trail** — every committed change writes a `schedule_overrides` row
  (who/what/when/why).
- **Password-gated admin actions** — destructive operations require re-auth.
- **Sessions** — JWT cookie, 10-minute idle timeout, heartbeat during chat.
- **Deterministic source of truth** — schedule data always comes from the
  database via code; the model can never fabricate a timetable.

---

## 22. Run the full stack on your machine (pre-Pi testing)

> 📘 **Testing on macOS with Groq?** See **[docs/TESTING.md](docs/TESTING.md)** for
> the exact, verified step-by-step (pinned deps, router → Groq, seeding, the
> accuracy probe). The summary below is the same flow in brief.

Everything runs on a normal computer (no Pi, no display, no speaker) so you can
test end-to-end before deploying. Use four terminals:

```bash
# 0. Python 3.11+ recommended (the backend uses 3.10+ type syntax)

# 1. Backend (FastAPI + agent + bell scheduler + WebSocket push)
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # set OLLAMA_BASE_URL=http://localhost:4000 (no /v1)
python -m app.seed --reset      # seed demo school data
uvicorn app.main:app --reload --port 8000
#   → the 42-tool agentic upgrade installs automatically at startup

# 2. LLM router (online Groq ↔ offline local; keyless to the backend)
pip install -r requirements-router.txt
GROQ_API_KEY=<your-free-groq-key> GROQ_MODEL=llama-3.3-70b-versatile \
  PYTHONPATH=src python -m llm_router
#   → check it:  curl http://localhost:4000/health

# 3. Bell player (SIMULATE mode — logs the sound it would play)
pip install -r requirements.txt          # websocket-client
BELL_MODE=simulate PYTHONPATH=src python -m bell_player
#   test a pattern:  PYTHONPATH=src python -m bell_player --simulate --play DOUBLE

# 4. Display client (SIMULATE mode — writes frames/frame.png)
python run.py --backend simulate --url http://localhost:8000 --class "Form 1A"

# 5. Emergency Override (SIMULATE — press Enter to toggle the alarm)
EMG_MODE=simulate PYTHONPATH=src python -m emergency_override --simulate
#   one-shot test:  PYTHONPATH=src python -m emergency_override --simulate --trigger

# 6. Status LED (SIMULATE — logs heartbeat/ringing/emergency)
LED_MODE=simulate PYTHONPATH=src python -m led_indicator --simulate
#   demo the states:  PYTHONPATH=src python -m led_indicator --simulate --demo
```

Then open `http://localhost:8000` to chat, watch the bell-player terminal log a
ring on schedule changes, and open `frames/frame.png` to see the class display.
No internet? Stop providing a Groq key (or pull the network) and the router
flips to the local model automatically — verify the mode at `/health`.

For the **Pi**, the same components run as the `systemd/` units; see §16–17.

---

*This document is the implementation contract for SmartBell on a Raspberry Pi 5.
The SPI display client, the connectivity-aware LLM router, the I²S bell player +
sound folders, and the 42-tool agentic upgrade are all implemented and tested in
this repository; the SmartBell backend is bundled in `backend/` (from
[KINGSAMDEKL/smartbell](https://github.com/KINGSAMDEKL/smartbell)) with the
upgrade wired into startup.*
