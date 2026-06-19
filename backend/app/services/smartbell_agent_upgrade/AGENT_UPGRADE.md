# SmartBell Agent Upgrade — 40+ tools, fully agentic (70B online + 3B offline)

This package **upgrades SmartBell's agent** from the 17-tool consolidated
catalogue to a **42-tool** granular, fully-agentic catalogue, tuned for the
hybrid brain: a strong **online model (Llama-3.3-70B via Groq)** that performs
"anything imaginable" on the school's data and presents results itself, with the
**local 3B** as a safe offline fallback.

It is **additive and non-destructive**: it does *not* rewrite
`app/services/agent.py`. It appends new tools to the single-source `TOOL_DEFS`
and re-projects the model-facing `TOOLS` and executor-facing `TOOL_SPECS`. All
existing guarantees — the total executor, **two-phase preview/confirm**, RBAC,
scheduling validation and the audit trail — apply to the new tools unchanged.

---

## 1. What changes

| | Before | After |
|---|--------|-------|
| Tool count | 17 (10 query · 6 write · 1 control) | **42** (28 query · 13 write · 1 control) |
| Tool style | Few broad tools (good for a 3B) | Many **granular** tools (a 70B routes them precisely) |
| Live clock | Injected per-turn only | Plus an explicit **`current_datetime`** tool + clock in the online prompt |
| Presentation | Tables rendered in **code** (3B can't be trusted) | Online 70B **draws tables itself**; 3B keeps code rendering |
| Source of truth | Database via code | **Unchanged** — still the database; nothing hardcoded, nothing invented |

> The model now *decides everything*: it interprets natural language, extracts
> parameters, picks the right tool(s), calls them, and either explains the
> result or performs the change. There is no keyword routing and no hardcoded
> answer — but data still comes only from governed tool calls.

---

## 2. The full 42-tool catalogue

### Existing tools (unchanged — 17)

| Tool | Kind | Purpose |
|------|------|---------|
| `lookup_timetable` | query | Class/teacher/own timetable (day or week, subject/period filters) |
| `lookup_person` | query | Staff profile + contact |
| `lookup_subject` | query | Who teaches a subject (optionally in a class) |
| `school_status` | query | What's happening now / at a time / for a class |
| `bell_schedule` | query | Daily bell timing |
| `list_staff` | query | Staff list with roles + workload |
| `search_info` | query | Classes/subjects/overview/admins |
| `check_availability` | query | Who/what is free at a period |
| `get_history` | query | Recent action log |
| `list_changes` | query | Schedule changes/events (week/day/class) |
| `modify_period` | write | postpone/cancel/swap/extend/shorten/self_study (single + batch) |
| `notify_class` | write | Display message / running-late |
| `ring_bell` | write | Manual bell ring |
| `manage_request` | write | Request/approve/deny/pending cover |
| `assign_teacher` | write | Assign teacher to subject+class |
| `school_event` | write | cancel_day/modify_bell/cancel_assembly/stop_bell/move_day/holiday/early_closure |
| `confirm_action` | control | Commit a previewed write |

### New query tools (+18)

| Tool | Purpose | Wraps (`timetable_ops`) |
|------|---------|--------------------------|
| `current_datetime` | Live clock: time, day, date, week, school-day, current period | _(built-in)_ + `get_today_status`, `get_current_period` |
| `teacher_timetable` | A named teacher's periods for a day | `get_teacher_info` |
| `teacher_workload` | A teacher's weekly workload by subject/class | `get_teacher_workload` |
| `teacher_info` | A teacher's full profile | `get_teacher_info` |
| `class_subjects` | Every subject a class takes + teachers | `get_class_subjects` |
| `class_week_timetable` | A class's full Mon–Fri timetable | `get_weekly_timetable` |
| `class_now` | What a class is doing right now | `get_class_current_period` |
| `period_at_time` | What's scheduled at HH:MM today | `get_period_at_time` |
| `available_teachers` | Teachers free at a period/day | `get_available_teachers` |
| `room_availability` | Whether a room/class is free | `get_room_availability` |
| `unassigned_slots` | Slots with no teacher (gaps) | `get_unassigned_slots` |
| `pending_requests` | Open cover requests | `get_pending_requests` |
| `search_timetable` | Free-text timetable search | `search_timetable` |
| `subject_info` | Subject code, teachers, classes | `get_subject_info` |
| `user_profile` | A staff member's (or your) profile | `get_user_details` |
| `todays_overrides` | Active changes on a day | `get_active_overrides` |
| `school_overview` | Classes/subjects/overview/admins | `search_school_info` |
| `next_bell` | Current period + next bell + countdown | `get_today_status`, `get_current_period` |

### New write tools (+7, all two-phase preview→confirm)

| Tool | Purpose | Wraps (`timetable_ops`) |
|------|---------|--------------------------|
| `reschedule_class_day` | Move/swap all of a class's lessons between two weekdays | `bulk_reschedule` |
| `adjust_bell_slot` | Set a break/lunch/assembly/period bell-slot duration (cascades) | `modify_bell_time` |
| `running_late` | Tell a class you're N minutes late (records the shift) | `set_running_late` |
| `request_cover` | Request a substitute for a class period | `request_substitute` |
| `approve_request` | Approve a pending cover request (Academic Master+) | `approve_request` |
| `broadcast_announcement` | Announce to every class display at once | `broadcast_announcement` |
| `stop_bell` | Stop/silence the bell immediately | `silence_bell` |

Every write tool returns a **preview** first; the executor stores a TTL'd
`PendingAction` and asks the user to confirm; only `confirm_action` (or a natural
"yes/ndiyo/sawa") commits. RBAC and scheduling checks run in the wrapped
`timetable_ops` functions exactly as before.

---

## 3. Full school + time context the model can reach

The model can now answer/act on **everything related to the school** because a
tool exists for each:

- **Time/day/date & "now"** → `current_datetime`, `school_status`, `class_now`, `next_bell`, `period_at_time`
- **Timetables** → `lookup_timetable`, `class_week_timetable`, `teacher_timetable`, `search_timetable`
- **Teachers & staff** → `teacher_info`, `teacher_workload`, `user_profile`, `list_staff`, `lookup_person`
- **Subjects & assignments** → `subject_info`, `lookup_subject`, `class_subjects`, `unassigned_slots`
- **Rooms & availability** → `room_availability`, `available_teachers`, `check_availability`
- **Events & changes** → `list_changes`, `todays_overrides`, `pending_requests`, `get_history`
- **Wide & specific events / actions** → all write tools above + the existing `modify_period`, `school_event`, `notify_class`, etc.

---

## 4. Design rationale

- **Why granular now?** The original 17 were deliberately broad because a 3B
  routes few tools better. With a 70B online, **more, sharper tools** give
  clearer intent and let the model do more — so we add granular tools while
  keeping the broad ones (the 3B can still use them offline).
- **Why let the model draw tables?** The code-rendering backstop existed because
  a 3B hallucinates rows. A 70B does not — so online, presentation is handed back
  to the model (`enable_model_formatting()`); offline, the deterministic code
  renderer is restored (`disable_model_formatting()`).
- **What never changes:** schedule data comes only from tool calls; writes are
  always previewed + confirmed; RBAC, scheduling validation and the audit trail
  stay in code. *More model intelligence buys richer presentation and routing —
  never the security, data integrity, or audit trail.*

---

## 5. Installation (drop into SmartBell)

1. Copy this `smartbell_agent_upgrade/` package into
   `backend/app/services/` of the SmartBell repo.

2. Install the extra tools once at startup (e.g. in `app/main.py` lifespan, after
   the agent module is imported):

   ```python
   from app.services import smartbell_agent_upgrade as upgrade
   upgrade.install()           # 17 -> 42 tools (idempotent)
   ```

3. **(Online model) let the 70B present data itself**, and use the agentic
   prompt. Wire these to the connectivity-aware router so they follow the mode:

   ```python
   from app.services import smartbell_agent_upgrade as upgrade

   # when the router is ONLINE (Groq 70B):
   upgrade.install()
   upgrade.enable_model_formatting()

   # when the router falls back OFFLINE (local 3B):
   upgrade.disable_model_formatting()   # restore code-rendered tables
   ```

4. **(Optional) use the agentic system prompt for the online model.** In
   `app/services/agent.py`'s `run_agent`, swap the prompt builder when online:

   ```python
   # from app.services.context import build_system_prompt        # offline / 3B
   from app.services.smartbell_agent_upgrade import build_agentic_system_prompt
   system_prompt = build_agentic_system_prompt(db, user)         # online / 70B
   ```

   The agentic prompt embeds the live clock (safe for a hosted model — no
   prompt-prefix cache to protect) and instructs the model to draw its own
   tables and reason freely while still calling a tool for every fact.

> No other code changes are required: `_call_llm` reads `agent.TOOLS` and
> `execute_tool`/`run_agent` read `agent.TOOL_SPECS` at call time, so the
> re-projection performed by `install()` takes effect immediately.

---

## 6. Files

```
smartbell_agent_upgrade/
├── __init__.py            # public API: install, enable/disable_model_formatting, build_agentic_system_prompt
├── extended_tools.py      # 25 new tool defs + handlers (wrap timetable_ops) + install()
├── extended_context.py    # build_agentic_system_prompt (online model)
└── AGENT_UPGRADE.md        # this document
```

---

## 7. Safety checklist (unchanged guarantees)

- ✅ Every fact comes from a tool call — the model never invents schedule data.
- ✅ Every write previews first and commits only on explicit confirmation.
- ✅ RBAC + scheduling validation run in `timetable_ops`/`validation_service`.
- ✅ The audit trail (`schedule_overrides`) records every committed change.
- ✅ `enable_model_formatting()` is used **only** with the strong online model;
  the offline 3B keeps the deterministic code renderer.
