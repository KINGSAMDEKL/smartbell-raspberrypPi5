"""
Live probe campaign for the SmartBell assistant.

Sends representative utterances to whatever model ``OLLAMA_BASE_URL`` points at
(in the recommended setup that is the LLM router → Groq, or a local llama.cpp
server), using the ACTUAL tool catalogue and system prompt the app uses at
runtime (imported from ``app.services.agent`` and ``app.services.context``), so
the numbers reflect the shipping behaviour — including the parameterised slots
(subject / period / date / week), the ``list_changes`` events tool, and
class-scoped subject lookups.

Per utterance it records the tool the model picked and the arguments, checks the
tool matches the expectation, and (softly) checks key arguments were filled.

Run:  python probe_agent.py
      (set OLLAMA_BASE_URL to the LLM router, e.g. http://localhost:4000, with
       the router pointed at Groq — see docs/TESTING.md)
"""
from __future__ import annotations

import json
import time
from datetime import datetime

import httpx
from sqlalchemy import select

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.db_models import User
from app.services.agent import TOOLS
from app.services.context import build_system_prompt

BASE = f"{settings.OLLAMA_BASE_URL.rstrip('/')}/v1/chat/completions"
MODEL = settings.LLM_MODEL
TEMP = getattr(settings, "LLM_TEMPERATURE", 0.3)


def _system_prompt() -> str:
    db = SessionLocal()
    try:
        user = db.scalar(select(User).where(User.username == "admin")) or db.scalar(select(User))
        return build_system_prompt(db, user)
    finally:
        db.close()


# (text, expected_tool, category, soft-expected-args)
CASES = [
    # ── core queries ──
    ("What is the timetable for Form 2C today?", "lookup_timetable", "query", {}),
    ("Show me Form 1A schedule for Wednesday", "lookup_timetable", "query", {"day": "wed"}),
    ("Give me the full week timetable for Form 3B", "lookup_timetable", "query", {"scope": "week"}),
    ("Who teaches Physics?", "lookup_subject", "query", {}),
    ("What is Dr Grace's email?", "lookup_person", "query", {}),
    ("What period is it right now?", "school_status", "query", {}),
    ("When is break time?", "bell_schedule", "query", {}),
    ("List all the teachers", "list_staff", "query", {}),
    ("What classes does the school have?", "search_info", "query", {}),
    ("Which teachers are free during period 4?", "check_availability", "query", {"period": 4}),
    # ── NEW parameterised slots ──
    ("Is there Mathematics for Form 1A on Monday?", "lookup_timetable", "query", {"subject": "*", "day": "mon"}),
    ("What is in period 3 for Form 2C today?", "lookup_timetable", "query", {"period": 3}),
    ("What does Form 3B have next week on Tuesday?", "lookup_timetable", "query", {"week": "next", "day": "tue"}),
    ("Show the Form 1A timetable for 2026-06-22", "lookup_timetable", "query", {"date": "*"}),
    ("When is break next week?", "bell_schedule", "query", {"week": "next"}),
    # ── NEW events / class-subject / subject-in-class ──
    ("What changed this week?", "list_changes", "query", {}),
    ("Are there any changes for Form 2C next week?", "list_changes", "query", {"week": "next"}),
    ("What subjects does Form 1A take?", "search_info", "query", {"class_name": "*"}),
    ("Who teaches Mathematics in Form 3A?", "lookup_subject", "query", {"class_name": "*"}),
    # ── writes (executor enforces two-phase; we check the right tool is chosen) ──
    ("Postpone period 3 in Form 2C by 10 minutes", "modify_period", "write", {"action": "postpone"}),
    ("Cancel period 5 for Form 1B today", "modify_period", "write", {"action": "cancel"}),
    ("Swap period 2 and period 4 for Form 3A", "modify_period", "write", {"action": "swap"}),
    ("Extend period 2 for Form 1A by 10 minutes", "modify_period", "write", {"action": "extend"}),
    ("Shorten period 3 for Form 2C by 5 minutes", "modify_period", "write", {"action": "shorten"}),
    ("Make period 4 self study for Form 1B today", "modify_period", "write", {"action": "self_study"}),
    ("Tell Form 2C I am running 5 minutes late", "notify_class", "write", {"type": "late"}),
    ("Announce to all classes: sports day on Friday", "notify_class", "write", {"class_name": "all"}),
    ("Ring the bell now", "ring_bell", "write", {}),
    ("I need a substitute for my period 3 today", "manage_request", "write", {"action": "request"}),
    ("Assign Mr Mussa to teach Chemistry in Form 2B", "assign_teacher", "write", {}),
    ("Shorten the short break to 10 minutes", "school_event", "write", {"event_type": "modify_bell"}),
    ("Cancel assembly today", "school_event", "write", {"event_type": "cancel_assembly"}),
    ("Declare tomorrow a holiday", "school_event", "write", {"event_type": "holiday"}),
]


def probe(system: str, text: str) -> dict:
    clock = datetime.now().strftime("Current date & time: %a, %d %b %Y %H:%M")
    payload = {
        "model": MODEL, "temperature": TEMP, "stream": False,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": f"[{clock}]\n{text}"},
        ],
        "tools": TOOLS,
    }
    t0 = time.time()
    r = httpx.post(BASE, json=payload, timeout=300)
    dt = time.time() - t0
    r.raise_for_status()
    msg = r.json()["choices"][0]["message"]
    tcs = msg.get("tool_calls") or []
    if tcs:
        fn = tcs[0]["function"]
        try:
            args = json.loads(fn.get("arguments", "{}"))
        except Exception:
            args = {"_raw": fn.get("arguments")}
        return {"tool": fn["name"], "args": args, "content": "", "secs": dt}
    return {"tool": None, "args": {}, "content": (msg.get("content") or "").strip(), "secs": dt}


def _args_ok(soft: dict, got: dict) -> bool:
    """Soft check: each expected key is present; '*' means 'any non-empty value'."""
    for k, v in soft.items():
        if k not in got or got.get(k) in (None, ""):
            return False
        if v != "*" and str(got.get(k)).lower() != str(v).lower():
            return False
    return True


def main():
    system = _system_prompt()
    print(f"Probe start {datetime.now().isoformat()}  model={MODEL}\n")
    results = []
    correct = 0
    args_ok_count = 0
    args_checked = 0
    for text, expected, cat, soft in CASES:
        try:
            res = probe(system, text)
        except Exception as e:
            print(f"[ERR] {text!r}: {e}")
            results.append({"text": text, "expected": expected, "cat": cat, "error": str(e)})
            continue
        got = res["tool"]
        ok = (got == expected)
        correct += ok
        a_ok = None
        if ok and soft:
            args_checked += 1
            a_ok = _args_ok(soft, res["args"])
            args_ok_count += a_ok
        flag = "OK " if ok else "XX "
        line = f"{flag}[{cat:5}] {text!r}\n      expected={expected} got={got} args={res['args']} ({res['secs']:.1f}s)"
        if a_ok is False:
            line += f"\n      (args mismatch: wanted {soft})"
        if got is None and res["content"]:
            line += f"\n      reply: {res['content'][:160]}"
        print(line)
        results.append({"text": text, "expected": expected, "cat": cat,
                        "got": got, "args": res["args"], "args_ok": a_ok,
                        "content": res["content"], "secs": res["secs"]})

    n = len([r for r in results if "error" not in r])
    q = [r for r in results if r.get("cat") == "query" and "error" not in r]
    w = [r for r in results if r.get("cat") == "write" and "error" not in r]
    qok = sum(1 for r in q if r["got"] == r["expected"])
    wok = sum(1 for r in w if r["got"] == r["expected"])
    print("\n" + "=" * 60)
    print(f"Tool-match accuracy (all):  {correct}/{n}")
    print(f"  Query tool-match:         {qok}/{len(q)}")
    print(f"  Write tool-match:         {wok}/{len(w)}")
    print(f"  Slot-fill (when correct): {args_ok_count}/{args_checked}")
    with open("probe_results.json", "w") as f:
        json.dump(results, f, indent=2, default=str)
    print("\nFull results written to probe_results.json")


if __name__ == "__main__":
    main()
