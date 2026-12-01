#!/usr/bin/env bash
# Installs the Meta Runs bot as a systemd service on Debian/Ubuntu-style Linux.
# Run from the bot folder:  bash install.sh
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DIR="$(pwd)"
RUN_AS="${SUDO_USER:-$(whoami)}"

echo "==> Bot folder: $DIR (runs as user: $RUN_AS)"

if command -v apt-get >/dev/null; then
  echo "==> Installing python3, venv and ffmpeg"
  sudo apt-get update -qq
  sudo apt-get install -y python3 python3-venv python3-pip ffmpeg
else
  echo "!! apt-get not found: install python3 (3.10+), python3-venv and ffmpeg with your package manager."
fi

python3 - <<'PY'
import sys
if sys.version_info < (3, 10):
    sys.exit(f"Python 3.10 or newer is needed, this is {sys.version.split()[0]}")
PY

echo "==> Creating the virtual environment and installing packages"
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

if [ ! -f .env ]; then
  cp .env.example .env
  echo "!! .env was missing: created it from .env.example. Fill it in, then run: sudo systemctl restart meta-bot"
else
  # A .env copied from Windows may have a BOM and CRLF line endings; both break the first variable.
  sed -i '1s/^\xEF\xBB\xBF//; s/\r$//' .env
fi
mkdir -p tmp
sudo chown -R "$RUN_AS": "$DIR"

echo "==> Installing the systemd service"
sed -e "s#__DIR__#$DIR#g" -e "s#__USER__#$RUN_AS#g" meta-bot.service | sudo tee /etc/systemd/system/meta-bot.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now meta-bot
sleep 3
sudo systemctl --no-pager --lines=15 status meta-bot || true
echo
echo "Done. Logs: journalctl -u meta-bot -f    Restart: sudo systemctl restart meta-bot"
