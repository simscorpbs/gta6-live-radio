#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET=/opt/gta6-live-radio
if [[ $EUID -ne 0 ]]; then echo 'Run with sudo.' >&2; exit 1; fi
python3 - <<'PY'
import sys
if sys.version_info < (3, 10):
    raise SystemExit('Python 3.10 or newer is required.')
PY
for command in ffmpeg pulseaudio pactl; do
  if ! command -v "$command" >/dev/null; then echo "Install $command first." >&2; exit 1; fi
done
if ! python3 -c 'import venv' >/dev/null 2>&1; then echo 'Install python3-venv first.' >&2; exit 1; fi
if ! id gta6audio >/dev/null 2>&1; then useradd --system --user-group gta6audio; fi
mkdir -p "$TARGET/bridge" "$TARGET/data" "$TARGET/bin"
cp -a "$ROOT/bridge/." "$TARGET/bridge/"
cp "$ROOT/requirements.txt" "$TARGET/requirements.txt"
if [[ ! -e "$TARGET/data/.env" ]]; then cp "$ROOT/.env.example" "$TARGET/data/.env"; fi
python3 -m venv "$TARGET/.venv"
"$TARGET/.venv/bin/pip" install -r "$TARGET/requirements.txt"
"$TARGET/.venv/bin/python" -c 'from PIL import Image; print("Pillow OK")'
if command -v systemctl >/dev/null; then
  install -m 644 "$ROOT/systemd/gta6-live-radio.service" /etc/systemd/system/gta6-live-radio.service
  systemctl daemon-reload
  systemctl enable --now gta6-live-radio.service
fi
cat <<'NEXT'
Installed at /opt/gta6-live-radio.
Zero-API Spotify Connect: place your authorized Soloist binary at /opt/gta6-live-radio/bin/soloist, leave ZERO_API_MODE=1 in data/.env, restart the service, then connect from Spotify.
Full Web API: set ZERO_API_MODE=0 and fill SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, and SPOTIFY_REDIRECT_URI in data/.env; register the same redirect URI with Spotify, then restart.
Edit all eight FM slots in data/stations.json (created on first start). PS5 PCM is on port 8790.
NEXT
