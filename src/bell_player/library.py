"""Sound library: map a ring PATTERN to a concrete audio file via sounds.json."""
from __future__ import annotations

import json
import logging
import random
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("bell_player.library")

_AUDIO_EXTS = (".wav", ".mp3", ".ogg", ".flac")


@dataclass
class PatternSpec:
    pattern: str
    folder: str
    volume: float
    loop: bool
    use: str


class SoundLibrary:
    def __init__(self, sounds_dir: Path):
        self.dir = Path(sounds_dir)
        self.specs: dict[str, PatternSpec] = {}
        self.fallback_synth = True
        self._load()

    def _load(self) -> None:
        manifest = self.dir / "sounds.json"
        if not manifest.exists():
            log.warning("sounds.json not found at %s — using defaults", manifest)
            self._defaults()
            return
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to parse sounds.json (%s) — using defaults", exc)
            self._defaults()
            return
        self.fallback_synth = bool(data.get("fallback_synth", True))
        for pat, m in (data.get("patterns") or {}).items():
            self.specs[pat.upper()] = PatternSpec(
                pattern=pat.upper(),
                folder=m.get("folder", pat.lower()),
                volume=float(m.get("volume", 1.0)),
                loop=bool(m.get("loop", False)),
                use=m.get("use", ""),
            )

    def _defaults(self) -> None:
        defaults = {
            "SINGLE": ("period", False), "DOUBLE": ("break", False),
            "LONG": ("lunch", False), "MELODY": ("assembly", False),
            "CONTINUOUS": ("emergency", True),
        }
        for pat, (folder, loop) in defaults.items():
            self.specs[pat] = PatternSpec(pat, folder, 1.0, loop, "")

    def spec(self, pattern: str) -> PatternSpec | None:
        return self.specs.get((pattern or "").upper())

    def resolve(self, pattern: str) -> tuple[Path | None, PatternSpec | None]:
        """Return (audio_file_or_None, spec_or_None) for a pattern.

        Picks a random audio file from the pattern's folder; None if the folder
        is empty/missing (caller may then fall back to a synth tone).
        """
        spec = self.spec(pattern)
        if spec is None:
            return None, None
        folder = self.dir / spec.folder
        if not folder.is_dir():
            return None, spec
        files = [p for p in sorted(folder.iterdir())
                 if p.is_file() and p.suffix.lower() in _AUDIO_EXTS]
        if not files:
            return None, spec
        return random.choice(files), spec
