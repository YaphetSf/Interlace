#!/usr/bin/env bash
# From the Mac, after a push: scripts/deploy.sh
# Brings ~/Interlace on the media box to what GitHub's main holds, installs exactly what the lock says, and
# restarts the backend. The last step fails when the installed packages are not the lock's.
set -euo pipefail

ssh "${INTERLACE_HOST:-interlace}" 'set -e
cd ~/Interlace
git pull --ff-only
cd backend
~/.local/bin/uv sync --frozen --no-dev -q
mkdir -p ~/.config/systemd/user
install -m 0644 ../systemd/interlace.service ~/.config/systemd/user/interlace.service
systemctl --user daemon-reload
systemctl --user restart interlace
sleep 2
systemctl --user is-active interlace
~/.local/bin/uv sync --frozen --no-dev --check'
