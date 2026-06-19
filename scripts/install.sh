#!/usr/bin/env bash
#
# One-shot installer for the SmartBell SPI display client on a Raspberry Pi 5
# (Raspberry Pi OS Bookworm). Run from the repository root:
#
#     bash scripts/install.sh
#
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

echo "==> SmartBell SPI display installer"
echo "    repo: $REPO_DIR"

# 1. Enable the SPI interface (needed for the ILI9341 panel).
echo "==> Enabling SPI (raspi-config nonint)"
if command -v raspi-config >/dev/null 2>&1; then
  sudo raspi-config nonint do_spi 0 || true
else
  echo "    raspi-config not found — ensure 'dtparam=spi=on' is in /boot/firmware/config.txt"
fi

# 2. System packages for Pillow + lgpio build.
echo "==> Installing system packages"
sudo apt-get update
sudo apt-get install -y python3-venv python3-dev python3-pip \
  libjpeg-dev zlib1g-dev libfreetype6-dev liblgpio-dev || true

# 3. Python virtual environment + dependencies.
echo "==> Creating virtualenv (.venv)"
python3 -m venv .venv
# shellcheck disable=SC1091
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt -r requirements-pi.txt

# 4. Seed the config file if missing.
if [ ! -f .env ]; then
  echo "==> Creating .env from .env.example (EDIT IT to set SBD_CLASS!)"
  cp .env.example .env
fi

echo ""
echo "==> Done. Next steps:"
echo "    1. Edit .env  → set SBD_CLASS (e.g. 'Form 1A') and SBD_BASE_URL"
echo "    2. Test:      .venv/bin/python run.py --backend simulate --once"
echo "    3. Live:      .venv/bin/python run.py"
echo "    4. Autostart: sudo cp systemd/smartbell-display.service /etc/systemd/system/"
echo "                  sudo systemctl enable --now smartbell-display"
