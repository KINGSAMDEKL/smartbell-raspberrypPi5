"""SmartBell agent upgrade package.

An **additive** upgrade to SmartBell's agent that expands the tool catalogue
from 17 to 40+ tools, gives the model explicit live time/day/date access, and
(optionally) lets a strong online model present timetables/lists itself.

Drop this package into ``backend/app/services/`` of the SmartBell repo, then at
startup:

    from app.services import smartbell_agent_upgrade as upgrade
    upgrade.install()                 # 17 → 40+ tools (idempotent)

In the online/offline router, toggle presentation by mode:

    upgrade.enable_model_formatting()   # ONLINE: the 70B draws tables itself
    upgrade.disable_model_formatting()  # OFFLINE: restore code-rendered tables

Optionally swap the prompt builder for the online model:

    from app.services.smartbell_agent_upgrade import build_agentic_system_prompt

See AGENT_UPGRADE.md for the full tool catalogue and integration steps.
"""
from .extended_tools import (
    EXTRA_TOOL_DEFS,
    install,
    enable_model_formatting,
    disable_model_formatting,
)
from .extended_context import build_agentic_system_prompt

__all__ = [
    "EXTRA_TOOL_DEFS",
    "install",
    "enable_model_formatting",
    "disable_model_formatting",
    "build_agentic_system_prompt",
]
