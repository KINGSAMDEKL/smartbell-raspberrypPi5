"""Bell player configuration."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOUNDS = REPO_ROOT / "assets" / "sounds"


@dataclass
class BellConfig:
    base_url: str           # SmartBell backend (for the bell-monitor WebSocket)
    sounds_dir: Path
    mode: str               # "auto" | "real" | "simulate"
    volume: float           # 0.0–1.0 master multiplier (best-effort)

    @property
    def ws_url(self) -> str:
        base = self.base_url.rstrip("/")
        ws = base.replace("https://", "wss://").replace("http://", "ws://")
        return f"{ws}/ws/bell-monitor"


def load_config() -> BellConfig:
    return BellConfig(
        base_url=os.environ.get("BELL_BASE_URL", "http://localhost:8000"),
        sounds_dir=Path(os.environ.get("BELL_SOUNDS_DIR", str(DEFAULT_SOUNDS))),
        mode=os.environ.get("BELL_MODE", "auto").lower(),
        volume=float(os.environ.get("BELL_VOLUME", "1.0")),
    )


def detect_players() -> dict[str, str | None]:
    """Locate available audio player binaries (for the 'auto'/'real' backend)."""
    return {
        "aplay": shutil.which("aplay"),     # WAV (ALSA → MAX98357A)
        "mpg123": shutil.which("mpg123"),   # MP3
        "ffplay": shutil.which("ffplay"),   # WAV/MP3 fallback
        "sox": shutil.which("play"),        # sox 'play' for synth fallback
    }
