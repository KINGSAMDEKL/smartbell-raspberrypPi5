"""Bell playback backends + the Player that maps patterns to sound and plays them.

Backends:
  * RealBackend     — plays files with aplay (WAV) / mpg123 (MP3) / ffplay; loops
                      a pattern until stopped; can synth a fallback tone via sox.
  * SimulateBackend — logs what it WOULD play (no audio device needed). Lets you
                      develop/test on any machine.

Playback runs on a worker thread so ``play()`` returns immediately; a new ring
stops any in-progress one. ``stop()`` halts a looping (emergency) pattern.
"""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from pathlib import Path

from .config import BellConfig, detect_players
from .library import PatternSpec, SoundLibrary

log = logging.getLogger("bell_player.player")


# ── Synth fallback tones (Hz, seconds) per pattern, used when a folder is empty
_SYNTH = {
    "SINGLE": (880, 3.0), "DOUBLE": (1047, 1.5), "LONG": (660, 5.0),
    "MELODY": (784, 1.0), "CONTINUOUS": (1000, 1.0),
}


class _Backend:
    def play_file(self, path: Path, stop: threading.Event) -> None: ...
    def synth(self, pattern: str, stop: threading.Event) -> None: ...


class SimulateBackend(_Backend):
    def play_file(self, path: Path, stop: threading.Event) -> None:
        log.info("🔔 [simulate] play file: %s", path.name)

    def synth(self, pattern: str, stop: threading.Event) -> None:
        hz, secs = _SYNTH.get(pattern, (880, 2.0))
        log.info("🔔 [simulate] synth tone: %s Hz for %.1fs (no file in folder)", hz, secs)


class RealBackend(_Backend):
    def __init__(self):
        self.bins = detect_players()

    def _cmd_for(self, path: Path) -> list[str] | None:
        ext = path.suffix.lower()
        if ext == ".wav" and self.bins.get("aplay"):
            return [self.bins["aplay"], "-q", str(path)]
        if ext == ".mp3" and self.bins.get("mpg123"):
            return [self.bins["mpg123"], "-q", str(path)]
        if self.bins.get("ffplay"):
            return [self.bins["ffplay"], "-nodisp", "-autoexit", "-loglevel", "quiet", str(path)]
        return None

    def play_file(self, path: Path, stop: threading.Event) -> None:
        cmd = self._cmd_for(path)
        if not cmd:
            log.warning("no player binary for %s — install alsa-utils/mpg123/ffmpeg", path.name)
            return
        try:
            proc = subprocess.Popen(cmd)
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to start player: %s", exc)
            return
        while proc.poll() is None:
            if stop.is_set():
                proc.terminate()
                break
            time.sleep(0.05)

    def synth(self, pattern: str, stop: threading.Event) -> None:
        sox = self.bins.get("sox")
        hz, secs = _SYNTH.get(pattern, (880, 2.0))
        if not sox:
            log.warning("no file for %s and 'sox' not installed — silent", pattern)
            return
        try:
            proc = subprocess.Popen([sox, "-n", "-q", "synth", str(secs), "sine", str(hz)])
            while proc.poll() is None:
                if stop.is_set():
                    proc.terminate()
                    break
                time.sleep(0.05)
        except Exception as exc:  # noqa: BLE001
            log.warning("synth failed: %s", exc)


def make_backend(mode: str) -> _Backend:
    if mode == "simulate":
        return SimulateBackend()
    if mode == "real":
        return RealBackend()
    # auto: real if any player binary exists, else simulate
    if any(detect_players().values()):
        return RealBackend()
    log.info("no audio player binaries found — running in simulate mode")
    return SimulateBackend()


class Player:
    def __init__(self, cfg: BellConfig, library: SoundLibrary):
        self.cfg = cfg
        self.lib = library
        self.backend = make_backend(cfg.mode)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def play(self, pattern: str) -> None:
        """Play the sound mapped to ``pattern`` (looping if the spec says so)."""
        file, spec = self.lib.resolve(pattern)
        if spec is None:
            log.warning("unknown bell pattern: %s", pattern)
            return
        self.stop()  # cancel anything in progress
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(pattern, file, spec, self._stop),
            name=f"bell-{pattern}", daemon=True,
        )
        self._thread.start()

    def _run(self, pattern: str, file: Path | None, spec: PatternSpec, stop: threading.Event) -> None:
        log.info("ring → %s (%s)%s", pattern, spec.use or spec.folder,
                 " [loop]" if spec.loop else "")
        first = True
        while first or (spec.loop and not stop.is_set()):
            first = False
            if file is not None:
                self.backend.play_file(file, stop)
            elif self.lib.fallback_synth:
                self.backend.synth(pattern, stop)
            else:
                break
            if spec.loop and not stop.is_set():
                time.sleep(0.2)

    def stop(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                self._stop.set()
                self._thread.join(timeout=2)
            self._thread = None
