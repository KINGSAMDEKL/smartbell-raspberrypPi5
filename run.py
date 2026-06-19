#!/usr/bin/env python3
"""Entry point for the SmartBell SPI display client.

Usage:
    python run.py --backend simulate --once          # render one PNG frame
    python run.py --class "Form 2C" --backend ili9341 # drive the real panel
"""
import sys
from pathlib import Path

# Make ``src/`` importable without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from smartbell_display.app import run  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(run())
