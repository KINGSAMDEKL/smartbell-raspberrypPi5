"""Bell player entry point + CLI.

Live (on the Pi):       python -m bell_player
Test a pattern:         python -m bell_player --simulate --play SINGLE
List resolved sounds:   python -m bell_player --list
"""
from __future__ import annotations

import argparse
import logging
import sys
import time

from .config import load_config
from .library import SoundLibrary
from .player import Player


def _args(argv):
    p = argparse.ArgumentParser(prog="bell-player", description="SmartBell I2S bell player")
    p.add_argument("--base-url", default=None, help="SmartBell backend base URL")
    p.add_argument("--sounds", default=None, help="Path to the sounds directory")
    p.add_argument("--mode", choices=["auto", "real", "simulate"], default=None)
    p.add_argument("--simulate", action="store_true", help="Shortcut for --mode simulate")
    p.add_argument("--play", metavar="PATTERN", help="Play one pattern and exit (test)")
    p.add_argument("--list", action="store_true", help="List the file resolved for each pattern and exit")
    p.add_argument("--verbose", "-v", action="store_true")
    return p.parse_args(argv)


def run(argv=None) -> int:
    a = _args(argv if argv is not None else sys.argv[1:])
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    if a.base_url:
        cfg.base_url = a.base_url
    if a.sounds:
        from pathlib import Path
        cfg.sounds_dir = Path(a.sounds)
    if a.mode:
        cfg.mode = a.mode
    if a.simulate:
        cfg.mode = "simulate"

    lib = SoundLibrary(cfg.sounds_dir)
    player = Player(cfg, lib)

    if a.list:
        for pat in lib.specs:
            f, spec = lib.resolve(pat)
            print(f"{pat:11s} → {spec.folder:10s} {'loop ' if spec.loop else '     '} "
                  f"{f.name if f else '(no file — synth fallback)'}")
        return 0

    if a.play:
        player.play(a.play)
        spec = lib.spec(a.play)
        if spec and spec.loop:
            time.sleep(3)         # let a looping pattern ring briefly, then stop
            player.stop()
        else:
            time.sleep(6)         # allow a one-shot to finish
        return 0

    # Live mode: listen to the backend's bell-monitor WebSocket.
    from .listener import BellListener
    listener = BellListener(cfg, player)
    import signal

    def _sig(_s, _f):
        listener.stop()
        player.stop()
    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    logging.getLogger("bell_player").info(
        "bell player started (mode=%s, sounds=%s) → %s", cfg.mode, cfg.sounds_dir, cfg.ws_url)
    listener.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
