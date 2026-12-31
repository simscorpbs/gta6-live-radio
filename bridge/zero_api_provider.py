"""Playback metadata from Spotify Connect without Spotify Web API credentials."""

from collections import OrderedDict
import json
import re
import threading
import time
import urllib.parse
import urllib.request


TRACK_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")


def is_zero_api_active(has_web_api_creds, env_flag):
    return str(env_flag).strip().lower() in ("1", "true", "yes", "on") or not has_web_api_creds


def _track_id(value):
    value = str(value or "").strip()
    if value.startswith("spotify:track:"):
        value = value.split(":", 2)[2]
    elif value.startswith("https://open.spotify.com/track/"):
        value = urllib.parse.urlparse(value).path.split("/")[2]
    return value if TRACK_ID_RE.fullmatch(value) else ""


class ZeroApiProvider:
    def __init__(self):
        self.lock = threading.Lock()
        self.cover_cache = OrderedDict()
        self.state = {
            "playing": False, "track_id": "", "title": "", "artist": "",
            "album": "", "duration_ms": 0, "position_ms": 0,
            "updated_at": 0.0, "seq": 1,
        }

    def update_event(self, event):
        """Accept librespot --onevent fields or equivalent lower-case Soloist fields."""
        if not isinstance(event, dict):
            return self.current_state()
        data = {str(k).lower(): v for k, v in event.items()}
        kind = str(data.get("player_event") or data.get("event") or data.get("type") or "").lower()
        kind = kind.replace("-", "_")
        tid = _track_id(data.get("track_id") or data.get("track_uri") or data.get("uri"))
        title = str(data.get("name") or data.get("title") or "").strip()
        artist = data.get("artists") or data.get("artist") or ""
        if isinstance(artist, list):
            artist = ", ".join(str(a.get("name", "") if isinstance(a, dict) else a) for a in artist)
        artist = str(artist).replace("\n", ", ").strip()
        album = data.get("album") or ""
        if isinstance(album, dict):
            album = album.get("name", "")

        def millis(key):
            try:
                return max(0, int(data[key])) if data.get(key) not in (None, "") else None
            except (ValueError, TypeError):
                return None

        duration = millis("duration_ms")
        position = millis("position_ms")
        with self.lock:
            s = self.state
            changed_track = bool(tid and tid != s["track_id"])
            if changed_track:
                s.update(track_id=tid, title="", artist="", album="", duration_ms=0, position_ms=0)
            if title:
                s["title"] = title
            if artist:
                s["artist"] = artist
            if album:
                s["album"] = str(album)
            if duration is not None:
                s["duration_ms"] = duration
            if position is not None:
                s["position_ms"] = position
            elif changed_track:
                s["position_ms"] = 0
            if kind in ("playing", "started", "play", "resumed", "track_changed", "changed"):
                s["playing"] = True
            elif kind in ("paused", "pause", "stopped", "stop", "ended"):
                s["playing"] = False
            elif isinstance(data.get("playing"), bool):
                s["playing"] = data["playing"]
            if kind or tid or title or artist or album or duration is not None or position is not None:
                s["updated_at"] = time.time()
                s["seq"] += 1
            return dict(s)

    def current_state(self):
        with self.lock:
            return dict(self.state)

    def resolve_cover_url(self, track_id):
        tid = _track_id(track_id)
        if not tid:
            return ""
        with self.lock:
            if tid in self.cover_cache:
                self.cover_cache.move_to_end(tid)
                return self.cover_cache[tid]
        page = "https://open.spotify.com/track/" + tid
        url = "https://open.spotify.com/oembed?" + urllib.parse.urlencode({"url": page})
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "GTA6SpotifyRadio/1.0"})
            with urllib.request.urlopen(req, timeout=5) as response:
                cover = json.load(response).get("thumbnail_url") or ""
            parsed = urllib.parse.urlparse(cover)
            if parsed.scheme != "https" or not parsed.netloc:
                cover = ""
        except (OSError, ValueError, KeyError, TypeError):
            return ""
        with self.lock:
            self.cover_cache[tid] = cover
            self.cover_cache.move_to_end(tid)
            if len(self.cover_cache) > 256:
                self.cover_cache.popitem(last=False)
        return cover

    def update_soloist_log(self, line):
        """Read JSON or key/value playback records from Soloist stdout."""
        raw = line.strip()
        start = raw.find("{")
        event = None
        if start >= 0:
            try:
                event = json.loads(raw[start:])
            except (ValueError, TypeError):
                pass
        if event is None:
            m_sol = re.search(
                r'\b(playing|paused|stopped)\s+spotify:track:([A-Za-z0-9]{22})\s+"([^"]+)"\s+by\s+"([^"]+)"'
                r'(?:\s+\[(\d+):(\d+)\s*/\s*(\d+):(\d+)\])?',
                raw, flags=re.IGNORECASE,
            )
            if m_sol:
                event = {
                    "player_event": m_sol.group(1).lower(),
                    "track_id": m_sol.group(2),
                    "title": m_sol.group(3),
                    "artist": m_sol.group(4),
                }
                if m_sol.group(5) is not None:
                    event["position_ms"] = (int(m_sol.group(5)) * 60 + int(m_sol.group(6))) * 1000
                    event["duration_ms"] = (int(m_sol.group(7)) * 60 + int(m_sol.group(8))) * 1000
        if event is None:
            uri = re.search(r"spotify:track:([A-Za-z0-9]{22})", raw)
            # Split key/value fields without treating arbitrary diagnostic lines as events.
            fields = re.findall(
                r'\b(track_id|track_uri|title|artist|album|duration_ms|position_ms|player_event)=(?:"([^"]*)"|([^\s,]+))',
                raw, flags=re.IGNORECASE,
            )
            event = {key: quoted or plain for key, quoted, plain in fields}
            if uri:
                event.setdefault("track_id", uri.group(1))
            if not event:
                return None
            if "player_event" not in event:
                match = re.search(r"\b(playing|paused|stopped|track_changed)\b", raw, re.IGNORECASE)
                if match:
                    event["player_event"] = match.group(1)
        if not isinstance(event, dict):
            return None
        if isinstance(event.get("track"), dict):
            event = {**event, **event["track"]}
        if not any(k.lower() in ("track_id", "track_uri", "uri", "player_event", "title", "name", "playing") for k in event):
            return None
        return self.update_event(event)
