#!/usr/bin/env bash
# Called by librespot --onevent whenever track/playback state changes.
python3 - <<'PY' >/dev/null 2>&1 || true
import json, os, urllib.request
keys = ("PLAYER_EVENT", "TRACK_ID", "NAME", "ARTISTS", "ALBUM", "COVERS", "DURATION_MS", "POSITION_MS", "VOLUME")
payload = {k: os.environ.get(k, "") for k in keys if os.environ.get(k) is not None}
req = urllib.request.Request(
    "http://127.0.0.1:8790/internal/event",
    data=json.dumps(payload).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
urllib.request.urlopen(req, timeout=2)
PY
