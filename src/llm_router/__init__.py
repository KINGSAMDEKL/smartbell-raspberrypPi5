"""SmartBell connectivity-aware LLM router.

A small OpenAI-compatible proxy that routes the SmartBell backend's LLM calls to
a cloud model (Groq) when the internet is up, and to a local model (llama.cpp)
when it is down — selected automatically by a hysteresis-based connectivity
monitor.
"""
from .config import RouterConfig, load_config
from .monitor import ConnectivityMonitor, ONLINE, OFFLINE
from .router import create_app, target_base_and_model

__all__ = [
    "RouterConfig", "load_config",
    "ConnectivityMonitor", "ONLINE", "OFFLINE",
    "create_app", "target_base_and_model",
]
