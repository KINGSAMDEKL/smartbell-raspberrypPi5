"""SmartBell Emergency Override — an interrupt-driven panic/stress button that
rings the CONTINUOUS emergency alarm independently of the LLM, with a local
audio fallback if the backend is unreachable.
"""
from .config import EmergencyConfig, load_config
from .service import EmergencyOverride, State

__all__ = ["EmergencyConfig", "load_config", "EmergencyOverride", "State"]
