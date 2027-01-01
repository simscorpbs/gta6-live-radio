#!/usr/bin/env python3
"""
GTA VI Spotify Radio Bridge (PS5 Pro / OpenLeonida Web Remote)
Runs 24/7 on vps-escritorio alongside librespot + ffmpeg (44.1 kHz -> 48 kHz S16LE stereo).
Serves:
  - Port 8790: PS5 raw 48kHz PCM stream (/ps5/pcm), compact metadata (/ps5/meta),
               radio events (/ps5/event), and Spotify Web API proxy (/api/*).
  - Port 8791 (127.0.0.1): Spotify OAuth2 redirect callback (/callback).
"""

import array
import base64
from collections import OrderedDict
import json
import math
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from phone_ui import SpotifyPhoneUI
from health_monitor import LruBytesCache, RadioHealthMonitor
from slots_store import SlotsStore, validate_url, MAX_IMAGE
from zero_api_provider import ZeroApiProvider, is_zero_api_active
try:
    from audio_norm import PcmNormalizer
except ImportError:
    PcmNormalizer = None
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from br_radios import BY_ID as BR_BY_ID, STATIONS as BR_STATIONS, LOGO_DIR as BR_LOGO_DIR, FMState, FMPrewarmer

ENV_PATH = Path("/opt/gta6-spotify-radio/.env")
STATE_DIR = Path("/var/lib/gta6-spotify")
OAUTH_PATH = STATE_DIR / "oauth.json"
PINNED_PATH = STATE_DIR / "pinned.json"
CACHE_DIR = STATE_DIR / "cache"
LIBRESPOT_BIN = Path("/opt/gta6-spotify-radio/librespot")
SOLOIST_BIN = Path("/opt/gta6-spotify-radio/soloist/soloist")
SOLOIST_DATA = STATE_DIR / "soloist-data"
SOLOIST_CACHE = STATE_DIR / "soloist-cache"
SOLOIST_KEY_FILE = STATE_DIR / "soloist-api-key.txt"
BC7_ICON_BIN = Path("/opt/gta6-spotify-radio/bc7_icon")
ON_EVENT_SH = Path("/opt/gta6-spotify-radio/on_event.sh")
BRIDGE_START_TIME = time.monotonic()
COVER_CACHE = LruBytesCache()
CURATED_CATALOG_PATH = Path(__file__).resolve().parent / "curated_catalog.json"
_CATALOG_LOCK = threading.Lock()
_CATALOG_CACHE = {"mtime_ns": None, "stations": ()}


def radio_catalog(genre="", country="", q=""):
    """Return the curated stations, reloading only when the catalog changes."""
    with _CATALOG_LOCK:
        mtime_ns = CURATED_CATALOG_PATH.stat().st_mtime_ns
        if mtime_ns != _CATALOG_CACHE["mtime_ns"]:
            data = json.loads(CURATED_CATALOG_PATH.read_text(encoding="utf-8"))
            stations = data["stations"]
            if not isinstance(stations, list):
                raise ValueError("Catalog stations must be a list")
            _CATALOG_CACHE.update(mtime_ns=mtime_ns, stations=tuple(stations))
        all_stations = _CATALOG_CACHE["stations"]
    genres = list(dict.fromkeys(station["genre"] for station in all_stations))
    genre, country, q = genre.strip().casefold(), country.strip().casefold(), q.strip().casefold()
    stations = [station for station in all_stations
                if (not genre or station["genre"].casefold() == genre)
                and (not country or station["country"].casefold() == country)
                and (not q or q in " ".join([station["name"], station["freq"],
                                             station["genre"], *station["tags"]]).casefold())]
    return {"ok": True, "genres": genres, "count": len(stations), "stations": stations}

SCOPES = " ".join([
    "streaming",
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
    "playlist-read-private",
    "playlist-read-collaborative",
    "user-library-read",
    "user-read-recently-played",
    "user-top-read",
])


def load_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


CFG = load_env(ENV_PATH)
CLIENT_ID = CFG.get("SPOTIFY_CLIENT_ID", "")
CLIENT_SECRET = CFG.get("SPOTIFY_CLIENT_SECRET", "")
REDIRECT_URI = CFG.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8791/callback")
STREAM_TOKEN = CFG.get("PS5_STREAM_TOKEN", "")
DEVICE_NAME = CFG.get("DEVICE_NAME", "GTA VI Radio")
BRIDGE_PORT = int(CFG.get("BRIDGE_PORT", "8790"))
CALLBACK_PORT = int(CFG.get("CALLBACK_PORT", "8791"))
ZERO_API_FLAG = os.environ.get("ZERO_API_MODE", CFG.get("ZERO_API_MODE", ""))
ZERO_API_HINT = "Conecte pelo aplicativo Spotify ao dispositivo GTA VI Radio para ouvir e ver a faixa atual. Playlists exigem acesso à API do Spotify."


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


class SpotifyOAuth:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.access_token = ""
        self.refresh_token = ""
        self.expires_at = 0.0
        self.load()

    def load(self) -> None:
        if OAUTH_PATH.exists():
            try:
                d = json.loads(OAUTH_PATH.read_text())
                self.access_token = d.get("access_token", "")
                self.refresh_token = d.get("refresh_token", "")
                self.expires_at = float(d.get("expires_at", 0.0))
                log("Loaded saved Spotify OAuth tokens.")
            except Exception as e:
                log(f"Failed loading oauth.json: {e}")

    def save(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = OAUTH_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
        }, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(OAUTH_PATH)

    def is_authed(self) -> bool:
        with self.lock:
            return bool(self.refresh_token or (self.access_token and time.time() < self.expires_at))

    def auth_url(self) -> str:
        params = urllib.parse.urlencode({
            "client_id": CLIENT_ID,
            "response_type": "code",
            "redirect_uri": REDIRECT_URI,
            "scope": SCOPES,
            "show_dialog": "true",
        })
        return f"https://accounts.spotify.com/authorize?{params}"

    def _token_request(self, form: dict) -> dict:
        body = urllib.parse.urlencode(form).encode()
        auth_b64 = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        req = urllib.request.Request(
            "https://accounts.spotify.com/api/token",
            data=body,
            headers={
                "Authorization": f"Basic {auth_b64}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode())

    def exchange_code(self, code_or_url: str) -> dict:
        code = code_or_url.strip()
        if "code=" in code:
            parsed = urllib.parse.urlparse(code)
            qs = urllib.parse.parse_qs(parsed.query)
            if "code" in qs and qs["code"]:
                code = qs["code"][0]
        data = self._token_request({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
        })
        with self.lock:
            self.access_token = data["access_token"]
            if data.get("refresh_token"):
                self.refresh_token = data["refresh_token"]
            self.expires_at = time.time() + int(data.get("expires_in", 3600)) - 60
            self.save()
        log("Spotify OAuth code exchanged successfully.")
        return {"ok": True}

    def get_access_token(self) -> str:
        with self.lock:
            if self.access_token and time.time() < self.expires_at:
                return self.access_token
            if not self.refresh_token:
                return ""
            rt = self.refresh_token
        try:
            data = self._token_request({
                "grant_type": "refresh_token",
                "refresh_token": rt,
            })
            with self.lock:
                self.access_token = data["access_token"]
                if data.get("refresh_token"):
                    self.refresh_token = data["refresh_token"]
                self.expires_at = time.time() + int(data.get("expires_in", 3600)) - 60
                self.save()
                return self.access_token
        except Exception as e:
            log(f"Token refresh failed: {e}")
            return ""

    def api(self, method: str, path: str, body=None):
        tok = self.get_access_token()
        if not tok:
            return None, 401, "not_authenticated"
        url = path if path.startswith("https://") else f"https://api.spotify.com/v1{path}"
        raw = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {tok}"}
        if raw is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=raw, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                txt = r.read().decode("utf-8", errors="replace")
                if not txt.strip():
                    return {}, r.status, None
                return json.loads(txt), r.status, None
        except urllib.error.HTTPError as e:
            err_txt = e.read().decode("utf-8", errors="replace")
            return None, e.code, err_txt[:300]
        except Exception as e:
            return None, 500, str(e)


class BeatTracker:
    """Lightweight real-time BPM + dance energy estimator on 48 kHz stereo S16LE 10ms chunks (100 Hz envelope)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.env = [0.0] * 600  # 6 seconds @ 100 Hz
        self.flux = [0.0] * 600
        self.idx = 0
        self.filled = 0
        self.prev_e = 0.0
        self.avg_e = 0.01
        self.lp = 0.0
        self.ticks = 0
        self.bpm = 120.0
        self.energy = 0  # 0=silent, 1=groove, 2=high energy

    def reset(self) -> None:
        with self.lock:
            self.env = [0.0] * 600
            self.flux = [0.0] * 600
            self.idx = 0
            self.filled = 0
            self.prev_e = 0.0
            self.ticks = 0
            self.energy = 0

    def feed_10ms(self, pcm_bytes: bytes) -> None:
        # Downsample 480 stereo frames by 4x (120 mono samples) for low CPU (<1%)
        samples = array.array("h")
        samples.frombytes(pcm_bytes[: (len(pcm_bytes) // 4) * 4])
        n = len(samples)
        if n < 8:
            return
        lp = self.lp
        acc = 0.0
        cnt = 0
        # 1-pole lowpass around ~250 Hz to emphasize kick/bass beat + overall groove
        alpha = 0.12
        for i in range(0, n, 8):
            mono = (samples[i] + samples[i + 1]) * (0.5 / 32768.0)
            lp += alpha * (mono - lp)
            # Blend sub/kick (lp) + snare/mid transient (mono - lp)
            acc += (lp * lp) * 2.2 + (mono - lp) * (mono - lp) * 0.6
            cnt += 1
        self.lp = lp
        e = math.sqrt(acc / max(1, cnt))
        fl = max(0.0, e - self.prev_e)
        self.prev_e = e

        self.env[self.idx] = e
        self.flux[self.idx] = fl
        self.idx = (self.idx + 1) % 600
        if self.filled < 600:
            self.filled += 1
        self.avg_e = self.avg_e * 0.992 + e * 0.008
        self.ticks += 1

        if e < 0.003:
            if self.ticks % 25 == 0:
                with self.lock:
                    self.energy = 0
            return

        # Recompute BPM every 0.5s once we have >= 3.5s of audio
        if self.ticks % 50 == 0 and self.filled >= 350:
            self._estimate()

    def _estimate(self) -> None:
        # Build chronological flux slice (last N frames @ 100 Hz)
        n = min(self.filled, 500)
        buf = [self.flux[(self.idx - n + i) % 600] for i in range(n)]
        mean = sum(buf) / n
        if mean < 1e-5:
            with self.lock:
                self.energy = 0
            return
        centered = [x - mean for x in buf]

        # Autocorrelation over 68..176 BPM -> lags 34..88 @ 100 Hz
        best_score = -1.0
        best_lag = 50
        for lag in range(34, 89):
            s = 0.0
            limit = n - lag
            for i in range(limit):
                s += centered[i] * centered[i + lag]
            # Mild harmonic reinforcement at 2*lag (bar) and prior centered near 122 BPM
            if lag * 2 < n:
                s2 = 0.0
                lim2 = n - lag * 2
                for i in range(lim2):
                    s2 += centered[i] * centered[i + lag * 2]
                s += 0.35 * max(0.0, s2)
            cand_bpm = 6000.0 / lag
            prior = math.exp(-0.5 * ((math.log2(cand_bpm / 122.0)) / 0.65) ** 2)
            score = s * prior
            if score > best_score:
                best_score = score
                best_lag = lag

        est_bpm = 6000.0 / best_lag
        # Recent 1s energy vs rolling average -> level 1 (groove) or 2 (high energy)
        recent_e = sum(self.env[(self.idx - 100 + i) % 600] for i in range(100)) / 100.0
        lvl = 2 if (recent_e > max(0.045, self.avg_e * 1.05)) else 1
        with self.lock:
            # Smooth tempo changes gently so car dance never glitches
            if abs(est_bpm - self.bpm) < 18.0:
                self.bpm = self.bpm * 0.72 + est_bpm * 0.28
            else:
                self.bpm = self.bpm * 0.88 + est_bpm * 0.12
            self.energy = lvl

    def snapshot(self) -> tuple[float, int]:
        with self.lock:
            return round(self.bpm, 1), self.energy


class CoverEncoder:
    """Downloads album cover JPEG and encodes 256x256 PS5 swizzled BC7 (65,536 bytes)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last_url = ""
        self.bc7_bytes = b""
        self.seq = 0

    def update_url(self, url: str) -> None:
        if not url:
            return
        with self.lock:
            if url == self.last_url:
                return
            self.last_url = url
            cached = COVER_CACHE.get((url, "bc7"))
            self.bc7_bytes = cached if cached is not None else b""
            if cached is not None:
                self.seq += 1
                return
        threading.Thread(target=self._encode_worker, args=(url,), daemon=True).start()

    def clear(self) -> None:
        with self.lock:
            self.last_url = ""
            self.bc7_bytes = b""

    def _encode_worker(self, url: str) -> None:
        cached = COVER_CACHE.get((url, "bc7"))
        if cached is not None:
            with self.lock:
                if url == self.last_url:
                    self.bc7_bytes = cached
                    self.seq += 1
            return
        if not BC7_ICON_BIN.exists():
            return
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "GTA6SpotifyRadio/1.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                img_data = r.read()
            ff = subprocess.run(
                [
                    "ffmpeg", "-loglevel", "error", "-i", "pipe:0",
                    "-vf", "scale=256:256:force_original_aspect_ratio=increase,crop=256:256",
                    "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1",
                ],
                input=img_data,
                capture_output=True,
                timeout=10,
            )
            if ff.returncode != 0 or len(ff.stdout) != 256 * 256 * 4:
                log(f"cover ffmpeg failed: rc={ff.returncode} len={len(ff.stdout)}")
                return
            enc = subprocess.run([str(BC7_ICON_BIN)], input=ff.stdout, capture_output=True, timeout=10)
            if enc.returncode != 0 or len(enc.stdout) != 65536:
                log(f"cover bc7_icon failed: rc={enc.returncode} len={len(enc.stdout)}")
                return
            COVER_CACHE.put((url, "bc7"), enc.stdout)
            with self.lock:
                if url == self.last_url:
                    self.bc7_bytes = enc.stdout
                    self.seq += 1
                    log(f"Encoded PS5 BC7 album cover (64 KB, seq={self.seq})")
        except Exception as e:
            log(f"cover encode error: {e}")

    def get(self) -> tuple[bytes, int]:
        with self.lock:
            return self.bc7_bytes, self.seq


class AudioEngine:
    """Manages official Spotify Soloist -> PulseAudio virtual sink -> parec (48 kHz S16LE stereo)
    and fans out raw PCM chunks directly to connected PS5 TCP clients."""

    def __init__(self, oauth: SpotifyOAuth, beat: BeatTracker) -> None:
        self.oauth = oauth
        self.beat = beat
        self.lock = threading.Lock()
        self.subs: list[queue.Queue] = []
        self.librespot_proc = None
        self.ffmpeg_proc = None
        self.pa_proc = None
        self.running = False
        self.pcm_active_until = 0.0
        self.last_restart = 0.0
        self.thread = threading.Thread(target=self._supervise_loop, daemon=True)

    def start(self) -> None:
        self.running = True
        self.thread.start()

    def restart(self) -> None:
        with self.lock:
            self._kill_procs()

    def _kill_procs(self) -> None:
        for p in (self.ffmpeg_proc, self.librespot_proc):
            if p is not None and p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=2)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
        self.ffmpeg_proc = None
        self.librespot_proc = None

    def has_credentials(self) -> bool:
        return SOLOIST_KEY_FILE.exists() or (SOLOIST_DATA / "api-key").exists()

    def is_running(self) -> bool:
        with self.lock:
            return self.librespot_proc is not None and self.librespot_proc.poll() is None

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=45)  # ~450ms @ 10ms/chunk
        with self.lock:
            self.subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subs:
                self.subs.remove(q)

    def subscriber_count(self) -> int:
        with self.lock:
            return len(self.subs)

    def _ensure_pulse_sink(self) -> dict:
        pa_dir = Path("/run/gta6-pulse")
        pa_dir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["PULSE_SERVER"] = "unix:/run/gta6-pulse/native"
        env["PULSE_SINK"] = "gta6_radio"
        chk = subprocess.run(["pactl", "info"], env=env, capture_output=True)
        if chk.returncode != 0:
            log("Starting private headless PulseAudio daemon (48 kHz null-sink)...")
            subprocess.run(["chown", "-R", "gta6audio:gta6audio", str(pa_dir)], capture_output=True)
            subprocess.run(
                [
                    "su", "-s", "/bin/bash", "gta6audio", "-c",
                    'export XDG_RUNTIME_DIR=/run/gta6-pulse; '
                    'pulseaudio --kill 2>/dev/null || true; '
                    'pulseaudio -D --exit-idle-time=-1 -n '
                    '--load="module-native-protocol-unix socket=/run/gta6-pulse/native auth-anonymous=1" '
                    '--load="module-null-sink sink_name=gta6_radio rate=48000 channels=2 format=s16le"',
                ],
                capture_output=True,
            )
            for _ in range(25):
                if subprocess.run(["pactl", "info"], env=env, capture_output=True).returncode == 0:
                    break
                time.sleep(0.2)
        subprocess.run(["pactl", "set-default-sink", "gta6_radio"], env=env, capture_output=True)
        subprocess.run(["pactl", "set-sink-volume", "gta6_radio", "100%"], env=env, capture_output=True)
        subprocess.run(["pactl", "set-sink-mute", "gta6_radio", "0"], env=env, capture_output=True)
        return env

    def _supervise_loop(self) -> None:
        while self.running:
            if not SOLOIST_BIN.exists():
                time.sleep(3)
                continue
            if not self.has_credentials():
                time.sleep(3)
                continue
            try:
                self._run_pipeline_once()
            except Exception as e:
                log(f"AudioEngine error: {e}")
            time.sleep(2)

    def _run_pipeline_once(self) -> None:
        SOLOIST_DATA.mkdir(parents=True, exist_ok=True)
        SOLOIST_CACHE.mkdir(parents=True, exist_ok=True)
        env = self._ensure_pulse_sink()
        env["PULSE_SINK"] = "gta6_radio"

        cmd = [
            str(SOLOIST_BIN),
            "-n", DEVICE_NAME,
            "-D", str(SOLOIST_DATA),
            "-C", str(SOLOIST_CACHE),
            "-z", "512",
            "-i", "100",
            "--volume-normalization", "normal",
            "-w", "127.0.0.1:8792",
        ]
        if SOLOIST_KEY_FILE.exists():
            key = SOLOIST_KEY_FILE.read_text().strip()
            if key:
                cmd += ["-k", key]

        log("Starting official Spotify Soloist + 48 kHz PulseAudio capture...")
        lsp = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        rec = subprocess.Popen(
            [
                "parec",
                "--format=s16le",
                "--rate=48000",
                "--channels=2",
                "--latency-msec=30",
                "-d", "gta6_radio.monitor",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )

        with self.lock:
            self.librespot_proc = lsp
            self.ffmpeg_proc = rec

        def drain_err(pipe, prefix):
            for raw in iter(pipe.readline, b""):
                txt = raw.decode("utf-8", errors="replace").strip()
                if txt:
                    log(f"[{prefix}] {txt}")
                    if prefix == "soloist":
                        state = ZERO_API.update_soloist_log(txt)
                        if state and state.get("track_id"):
                            STATE.apply_zero_event(state)

        threading.Thread(target=drain_err, args=(lsp.stdout, "soloist"), daemon=True).start()
        threading.Thread(target=drain_err, args=(rec.stderr, "parec"), daemon=True).start()

        # 48000 Hz * 2 ch * 2 bytes = 192000 B/s -> 1920 B = 10ms chunk
        CHUNK = 1920
        assert rec.stdout is not None
        while self.running and lsp.poll() is None:
            data = rec.stdout.read(CHUNK)
            if not data:
                break
            # Detect real non-silent PCM so pcm_flowing reflects true audio + track real-time BPM!
            if any(b != 0 for b in data[::64]):
                self.pcm_active_until = time.time() + 1.0
                self.beat.feed_10ms(data)
            else:
                self.beat.feed_10ms(data)
            with self.lock:
                subs = list(self.subs)
            for q in subs:
                try:
                    q.put_nowait(data)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(data)
                    except Exception:
                        pass

        with self.lock:
            self._kill_procs()
        log("Soloist/parec pipeline exited; will restart.")


class RadioState:
    def __init__(self, oauth: SpotifyOAuth, audio: AudioEngine, beat: BeatTracker, cover_enc: CoverEncoder) -> None:
        self.oauth = oauth
        self.audio = audio
        self.beat = beat
        self.cover_enc = cover_enc
        self.lock = threading.Lock()
        self.playing = False
        self.title = ""
        self.artist = ""
        self.album = ""
        self.cover = ""
        self.track_uri = ""
        self.duration_ms = 0
        self.progress_ms = 0
        self.shuffle = False
        self.volume = 100
        self.device_id = ""
        self.device_active = False
        self.continuous = False
        self.ps5_tuned = False
        self.auto_paused = False
        self.seq = 1
        self.last_poll = 0.0
        self.last_devices_poll = 0.0
        self.rate_limit_until = 0.0
        self.playlists_cache = []
        self.playlists_ts = 0.0
        threading.Thread(target=self._poll_loop, daemon=True).start()

    def _bump_seq(self) -> None:
        self.seq += 1

    def poll_now(self) -> None:
        if zero_api_mode():
            return
        if not self.oauth.is_authed():
            return
        now = time.time()
        if now < self.rate_limit_until:
            return
        # 1) Find our GTA VI Radio device ID (at most once every 120s, or when unknown)
        if not self.device_id or (now - self.last_devices_poll) >= 120.0:
            devs, st, _ = self.oauth.api("GET", "/me/player/devices")
            self.last_devices_poll = now
            if st == 429:
                self.rate_limit_until = now + 180.0
                log("Spotify Web API 429 rate-limited; backing off 180s (using Soloist+oEmbed metadata)")
                return
            if st == 200 and devs:
                found_id = ""
                found_active = False
                for d in devs.get("devices", []):
                    if d.get("name", "").lower() == DEVICE_NAME.lower():
                        found_id = d.get("id", "")
                        found_active = bool(d.get("is_active"))
                        break
                with self.lock:
                    if found_id:
                        self.device_id = found_id
                    self.device_active = found_active

        # 2) Current playback state
        pb, st2, _ = self.oauth.api("GET", "/me/player")
        if st2 == 429:
            self.rate_limit_until = time.time() + 180.0
            log("Spotify Web API 429 on /me/player; backing off 180s (using Soloist+oEmbed metadata)")
            return
        if st2 == 200 and pb:
            item = pb.get("item") or {}
            title = item.get("name", "")
            artists = ", ".join(a.get("name", "") for a in item.get("artists", []) if a.get("name"))
            album_obj = item.get("album") or {}
            album = album_obj.get("name", "")
            imgs = album_obj.get("images") or []
            cover = imgs[0].get("url", "") if imgs else ""
            is_playing = bool(pb.get("is_playing"))
            dev = pb.get("device") or {}
            dev_name = dev.get("name", "")
            with self.lock:
                changed = (title != self.title or artists != self.artist or is_playing != self.playing)
                self.playing = is_playing
                self.title = title
                self.artist = artists
                self.album = album
                self.cover = cover
                self.track_uri = item.get("uri", "")
                self.duration_ms = int(item.get("duration_ms") or 0)
                self.progress_ms = int(pb.get("progress_ms") or 0)
                self.shuffle = bool(pb.get("shuffle_state"))
                if dev.get("volume_percent") is not None:
                    self.volume = int(dev["volume_percent"])
                if dev_name.lower() == DEVICE_NAME.lower() and dev.get("id"):
                    self.device_id = dev["id"]
                    self.device_active = True
                if changed:
                    self._bump_seq()
            if cover:
                self.cover_enc.update_url(cover)
        elif st2 == 204:
            with self.lock:
                if self.playing:
                    self.playing = False
                    self._bump_seq()
        self.last_poll = time.time()

    def _poll_loop(self) -> None:
        while True:
            try:
                if not zero_api_mode() and self.oauth.is_authed():
                    self.poll_now()
            except Exception as e:
                log(f"Poll error: {e}")
            with self.lock:
                fast = self.ps5_tuned or self.audio.subscriber_count() > 0
            # Soloist stdout + oEmbed already deliver instant track/artist/cover; keep Web API poll gentle to avoid 429!
            time.sleep(30.0 if fast else 60.0)

    def ensure_device(self, play_on_transfer: bool = False) -> str:
        with self.lock:
            did = self.device_id
            active = self.device_active
        if not did:
            self.poll_now()
            with self.lock:
                did = self.device_id
                active = self.device_active
        if did and not active:
            self.oauth.api("PUT", "/me/player", {"device_ids": [did], "play": play_on_transfer})
            time.sleep(0.25)
            with self.lock:
                self.device_active = True
        return did

    def handle_librespot_event(self, ev: dict) -> None:
        if zero_api_mode():
            self.apply_zero_event(ZERO_API.update_event(ev))
            return
        kind = ev.get("PLAYER_EVENT", "")
        name = ev.get("NAME", "")
        artists = ev.get("ARTISTS", "").replace("\n", ", ")
        album = ev.get("ALBUM", "")
        covers = ev.get("COVERS", "").splitlines()
        cover = covers[0] if covers else ""
        dur = int(ev.get("DURATION_MS") or 0)
        pos = int(ev.get("POSITION_MS") or 0)
        log(f"librespot event: {kind} | {artists} - {name}")
        with self.lock:
            if name:
                self.title = name
            if artists:
                self.artist = artists
            if album:
                self.album = album
            if cover:
                self.cover = cover
            if dur:
                self.duration_ms = dur
            if pos:
                self.progress_ms = pos
            if kind in ("playing", "started"):
                self.playing = True
                self.device_active = True
            elif kind in ("paused", "stopped"):
                self.playing = False
            self._bump_seq()
        if kind in ("session_connected", "track_changed", "playing"):
            threading.Thread(target=self.poll_now, daemon=True).start()

    def apply_zero_event(self, state: dict) -> None:
        track_uri = "spotify:track:" + state["track_id"] if state["track_id"] else ""
        with self.lock:
            old_uri = self.track_uri
            self.playing = state["playing"]
            self.title = state["title"]
            self.artist = state["artist"]
            self.album = state["album"]
            self.track_uri = track_uri
            self.duration_ms = state["duration_ms"]
            self.progress_ms = state["position_ms"]
            self.device_active = state["playing"]
            self._bump_seq()
            if old_uri != track_uri:
                self.cover = ""
        if old_uri != track_uri:
            self.cover_enc.clear()
            if state["track_id"]:
                threading.Thread(target=self._resolve_zero_cover, args=(state["track_id"],), daemon=True).start()

    def _resolve_zero_cover(self, track_id: str) -> None:
        cover = ZERO_API.resolve_cover_url(track_id)
        if not cover:
            return
        with self.lock:
            if self.track_uri != "spotify:track:" + track_id:
                return
            self.cover = cover
            self._bump_seq()
        self.cover_enc.update_url(cover)

    def handle_ps5_event(self, ev: str) -> dict:
        log(f"PS5 event: {ev}")
        if ev == "tuned_on":
            with self.lock:
                self.ps5_tuned = True
                should_resume = self.auto_paused or not self.playing
                self.auto_paused = False
            if self.oauth.is_authed() and should_resume:
                did = self.ensure_device(play_on_transfer=True)
                q = f"?device_id={did}" if did else ""
                self.oauth.api("PUT", f"/me/player/play{q}")
                threading.Thread(target=self.poll_now, daemon=True).start()
            return {"ok": True}
        if ev == "tuned_off":
            with self.lock:
                self.ps5_tuned = False
                cont = self.continuous
                was_playing = self.playing
            if self.oauth.is_authed() and not cont and was_playing:
                self.oauth.api("PUT", "/me/player/pause")
                with self.lock:
                    self.auto_paused = True
                    self.playing = False
                    self._bump_seq()
            return {"ok": True}
        if ev == "toggle":
            return self.control("toggle")
        if ev == "next":
            return self.control("next")
        if ev == "prev":
            return self.control("prev")
        return {"ok": False, "error": "unknown_event"}

    def play_media(self, payload: dict) -> dict:
        did = self.ensure_device(play_on_transfer=False)
        q = f"?device_id={did}" if did else ""
        body = {}
        if payload.get("context_uri"):
            body["context_uri"] = payload["context_uri"]
            if payload.get("offset_uri"):
                body["offset"] = {"uri": payload["offset_uri"]}
            elif payload.get("offset_pos") is not None:
                body["offset"] = {"position": int(payload["offset_pos"])}
        elif payload.get("uris"):
            body["uris"] = payload["uris"]
        _, st, err = self.oauth.api("PUT", f"/me/player/play{q}", body if body else None)
        if st in (200, 202, 204):
            with self.lock:
                self.playing = True
                self.auto_paused = False
                self._bump_seq()
            threading.Thread(target=self.poll_now, daemon=True).start()
            return {"ok": True}
        return {"ok": False, "status": st, "error": err or "play_failed"}

    def control(self, action: str, value=None) -> dict:
        if action == "continuous":
            with self.lock:
                self.continuous = bool(value)
            return {"ok": True, "continuous": self.continuous}
        did = self.ensure_device(play_on_transfer=False)
        q = f"?device_id={did}" if did else ""
        if action == "toggle":
            with self.lock:
                action = "pause" if self.playing else "play"
        if action == "play":
            _, st, err = self.oauth.api("PUT", f"/me/player/play{q}")
            if st in (200, 202, 204):
                with self.lock:
                    self.playing = True
                    self.auto_paused = False
                    self._bump_seq()
        elif action == "pause":
            _, st, err = self.oauth.api("PUT", f"/me/player/pause{q}")
            if st in (200, 202, 204):
                with self.lock:
                    self.playing = False
                    self._bump_seq()
        elif action == "next":
            _, st, err = self.oauth.api("POST", f"/me/player/next{q}")
        elif action == "prev":
            _, st, err = self.oauth.api("POST", f"/me/player/previous{q}")
        elif action == "shuffle":
            nv = (not self.shuffle) if value is None else bool(value)
            _, st, err = self.oauth.api("PUT", f"/me/player/shuffle?state={'true' if nv else 'false'}" + (f"&device_id={did}" if did else ""))
            if st in (200, 202, 204):
                with self.lock:
                    self.shuffle = nv
        elif action == "volume":
            vol = max(0, min(100, int(value if value is not None else 100)))
            _, st, err = self.oauth.api("PUT", f"/me/player/volume?volume_percent={vol}" + (f"&device_id={did}" if did else ""))
            if st in (200, 202, 204):
                with self.lock:
                    self.volume = vol
        elif action == "transfer":
            if did:
                _, st, err = self.oauth.api("PUT", "/me/player", {"device_ids": [did], "play": True})
            else:
                return {"ok": False, "error": "device_not_ready"}
        else:
            return {"ok": False, "error": "unknown_action"}
        threading.Thread(target=self.poll_now, daemon=True).start()
        return {"ok": st in (200, 202, 204), "status": st, "error": err}

    def status_dict(self) -> dict:
        bpm, energy = self.beat.snapshot()
        bc7, cseq = self.cover_enc.get()
        with self.lock:
            result = {
                "authed": self.oauth.is_authed(),
                "librespot_running": self.audio.is_running(),
                "librespot_cached": self.audio.has_credentials(),
                "device_name": DEVICE_NAME,
                "device_id": self.device_id,
                "device_active": self.device_active,
                "playing": self.playing,
                "title": self.title,
                "artist": self.artist,
                "album": self.album,
                "cover": self.cover,
                "cover_ready": len(bc7) == 65536,
                "cover_seq": cseq,
                "bpm": bpm,
                "energy": energy if self.playing else 0,
                "track_uri": self.track_uri,
                "duration_ms": self.duration_ms,
                "progress_ms": self.progress_ms,
                "shuffle": self.shuffle,
                "volume": self.volume,
                "continuous": self.continuous,
                "ps5_tuned": self.ps5_tuned,
                "ps5_connected": self.audio.subscriber_count() > 0,
                "pcm_flowing": time.time() < self.audio.pcm_active_until,
                "seq": self.seq,
            }
        mode = "zero_api" if zero_api_mode() else "web_api"
        result["spotify_mode"] = mode
        if mode == "zero_api":
            result["zero_api_hint"] = ZERO_API_HINT
            result["authed"] = False
        return result

    def compact_meta_line(self) -> str:
        bpm, energy = self.beat.snapshot()
        _, cseq = self.cover_enc.get()
        with self.lock:
            clean = lambda s: (s or "").replace("|", "/").replace("\r", " ").replace("\n", " ")[:60]
            bpm10 = int(round(bpm * 10.0))
            eng = energy if self.playing else 0
            return f"{1 if self.playing else 0}|{self.seq}|{clean(self.title)}|{clean(self.artist)}|{bpm10}|{eng}|{cseq}\n"

    def load_pinned(self) -> list:
        if not PINNED_PATH.exists():
            return []
        try:
            d = json.loads(PINNED_PATH.read_text())
            return d if isinstance(d, list) else []
        except Exception:
            return []

    def save_pinned(self, items: list) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        PINNED_PATH.write_text(json.dumps(items, ensure_ascii=False, indent=2))
        self.playlists_ts = 0.0

    def parse_spotify_link(self, raw: str):
        s = (raw or "").strip()
        # Handle google redirect wrapper if pasted
        if "url=https://" in s:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(s).query)
            if qs.get("url"):
                s = qs["url"][0]
        if s.startswith("spotify:"):
            parts = s.split(":")
            if len(parts) >= 3:
                return parts[1], parts[2], f"https://open.spotify.com/{parts[1]}/{parts[2]}"
        u = urllib.parse.urlparse(s)
        parts = [p for p in u.path.split("/") if p]
        for i, seg in enumerate(parts):
            if seg in ("playlist", "album", "track", "artist") and i + 1 < len(parts):
                kind = seg
                sid = parts[i + 1].split("?")[0]
                return kind, sid, f"https://open.spotify.com/{kind}/{sid}"
        return None, None, None

    def pin_link(self, raw: str) -> dict:
        kind, sid, web_url = self.parse_spotify_link(raw)
        if not kind or not sid:
            return {"ok": False, "error": "invalid_spotify_link"}
        uri = f"spotify:{kind}:{sid}"
        name = f"Spotify {kind} {sid[:8]}"
        image = ""
        try:
            oe_url = "https://open.spotify.com/oembed?url=" + urllib.parse.quote(web_url, safe="")
            with urllib.request.urlopen(oe_url, timeout=8) as r:
                oe = json.loads(r.read().decode())
                name = oe.get("title") or name
                image = oe.get("thumbnail_url") or ""
        except Exception as e:
            log(f"oEmbed lookup warning: {e}")
        entry = {
            "id": f"pin:{kind}:{sid}",
            "name": name,
            "uri": uri,
            "image": image,
            "tracks": 0,
            "owner": "Fixada (Spotify)",
            "pinned": True,
        }
        pinned = [x for x in self.load_pinned() if x.get("uri") != uri]
        pinned.insert(0, entry)
        self.save_pinned(pinned)
        return {"ok": True, "item": entry}

    def playlists(self) -> list:
        if time.time() - self.playlists_ts < 30 and self.playlists_cache:
            return self.playlists_cache
        out = [{
            "id": "liked",
            "name": "Músicas Curtidas",
            "uri": "liked",
            "image": "",
            "tracks": 0,
            "owner": "Sua Biblioteca",
        }]
        seen_uris = {"liked"}
        for p in self.load_pinned():
            if p.get("uri") and p["uri"] not in seen_uris:
                out.append(p)
                seen_uris.add(p["uri"])
        # Count liked songs
        lk, st_lk, _ = self.oauth.api("GET", "/me/tracks?limit=1")
        if st_lk == 200 and lk:
            out[0]["tracks"] = int(lk.get("total") or 0)
        url = "/me/playlists?limit=50"
        pages = 0
        while url and pages < 20:
            pl, st, _ = self.oauth.api("GET", url)
            if st != 200 or not pl:
                break
            for item in pl.get("items", []):
                if not item:
                    continue
                uri = item.get("uri", "")
                if uri in seen_uris:
                    continue
                seen_uris.add(uri)
                imgs = item.get("images") or []
                out.append({
                    "id": item.get("id", ""),
                    "name": item.get("name", ""),
                    "uri": uri,
                    "image": imgs[0].get("url", "") if imgs else "",
                    "tracks": int((item.get("tracks") or {}).get("total") or 0),
                    "owner": (item.get("owner") or {}).get("display_name", ""),
                })
            url = pl.get("next") or ""
            pages += 1
        self.playlists_cache = out
        self.playlists_ts = time.time()
        return out

    def playlist_tracks(self, pid: str) -> list:
        out = []
        if pid == "liked":
            data, st, _ = self.oauth.api("GET", "/me/tracks?limit=50")
        else:
            safe_id = urllib.parse.quote(pid, safe="")
            data, st, _ = self.oauth.api("GET", f"/playlists/{safe_id}/tracks?limit=50")
        if st == 200 and data:
            for row in data.get("items", []):
                t = (row or {}).get("track")
                if not t or not t.get("uri"):
                    continue
                imgs = (t.get("album") or {}).get("images") or []
                out.append({
                    "uri": t.get("uri", ""),
                    "title": t.get("name", ""),
                    "artist": ", ".join(a.get("name", "") for a in t.get("artists", []) if a.get("name")),
                    "album": (t.get("album") or {}).get("name", ""),
                    "cover": imgs[-1].get("url", "") if imgs else "",
                    "duration_ms": int(t.get("duration_ms") or 0),
                })
        return out

    def recent_tracks(self) -> list:
        data, st, _ = self.oauth.api("GET", "/me/player/recently-played?limit=25")
        out = []
        seen = set()
        if st == 200 and data:
            for row in data.get("items", []):
                t = (row or {}).get("track")
                if not t or not t.get("uri") or t["uri"] in seen:
                    continue
                seen.add(t["uri"])
                imgs = (t.get("album") or {}).get("images") or []
                out.append({
                    "uri": t.get("uri", ""),
                    "title": t.get("name", ""),
                    "artist": ", ".join(a.get("name", "") for a in t.get("artists", []) if a.get("name")),
                    "album": (t.get("album") or {}).get("name", ""),
                    "cover": imgs[-1].get("url", "") if imgs else "",
                    "duration_ms": int(t.get("duration_ms") or 0),
                })
        return out

    def search(self, query: str) -> dict:
        q = urllib.parse.quote(query.strip())
        if not q:
            return {"tracks": [], "playlists": []}
        data, st, _ = self.oauth.api("GET", f"/search?q={q}&type=track,playlist&limit=15")
        tracks, playlists = [], []
        if st == 200 and data:
            for t in (data.get("tracks") or {}).get("items", []):
                if not t:
                    continue
                imgs = (t.get("album") or {}).get("images") or []
                tracks.append({
                    "uri": t.get("uri", ""),
                    "title": t.get("name", ""),
                    "artist": ", ".join(a.get("name", "") for a in t.get("artists", []) if a.get("name")),
                    "album": (t.get("album") or {}).get("name", ""),
                    "cover": imgs[-1].get("url", "") if imgs else "",
                    "duration_ms": int(t.get("duration_ms") or 0),
                })
            for p in (data.get("playlists") or {}).get("items", []):
                if not p:
                    continue
                imgs = p.get("images") or []
                playlists.append({
                    "id": p.get("id", ""),
                    "name": p.get("name", ""),
                    "uri": p.get("uri", ""),
                    "image": imgs[0].get("url", "") if imgs else "",
                    "tracks": int((p.get("tracks") or {}).get("total") or 0),
                    "owner": (p.get("owner") or {}).get("display_name", ""),
                })
        return {"tracks": tracks, "playlists": playlists}


OAUTH = SpotifyOAuth()
ZERO_API = ZeroApiProvider()


def zero_api_mode() -> bool:
    return is_zero_api_active(bool(CLIENT_ID and CLIENT_SECRET and OAUTH.refresh_token), ZERO_API_FLAG)
BEAT = BeatTracker()
COVER_ENC = CoverEncoder()
AUDIO = AudioEngine(OAUTH, BEAT)
STATE = RadioState(OAUTH, AUDIO, BEAT, COVER_ENC)
FM = FMState(BeatTracker, log)
PREWARMER = FMPrewarmer()
PHONE_UI = SpotifyPhoneUI(STATE)
SLOTS = SlotsStore()
HEALTH_MONITOR = RadioHealthMonitor(lambda: SLOTS.snapshot()["slots"])

def normalization_target():
    data = SLOTS.snapshot()
    value = data['settings'].get('normalize_target_db', -16.0)
    return -16.0 if data['version'] == 1 and value == -14.0 else value

def sync_stations():
    from br_radios import STATIONS, BY_ID
    stations = [s for s in SLOTS.snapshot()["slots"] if s["enabled"]]
    STATIONS[:] = stations
    BY_ID.clear()
    BY_ID.update({s["id"]: s for s in stations})
    for s in stations:
        FM.states.setdefault(s["id"], {"beat": BeatTracker(), "title": "", "artist": "", "playing": False, "seq": 1, "clients": 0})
    try:
        from br_radios import reload_stations
    except ImportError:
        pass
    else:
        reload_stations(stations)
    PREWARMER.target_db = normalization_target()
    PREWARMER.reload_stations(stations)

sync_stations()

_SEARCH_CACHE = OrderedDict()
_SEARCH_LOCK = threading.Lock()


def radio_search(query, country='', tag='', limit=25):
    query = str(query).strip()[:100]
    country = str(country).strip()[:2].upper()
    tag = str(tag).strip()[:50]
    limit = max(1, min(100, int(limit)))
    key = (query, country, tag, limit)
    now = time.monotonic()
    with _SEARCH_LOCK:
        cached = _SEARCH_CACHE.get(key)
        if cached and now - cached[0] < 300:
            _SEARCH_CACHE.move_to_end(key)
            return cached[1]
    q_params = {'limit': limit, 'hidebroken': 'true', 'order': 'clickcount', 'reverse': 'true'}
    if query:
        q_params['name'] = query
    if country:
        q_params['countrycode'] = country
    if tag:
        q_params['tag'] = tag
    params = urllib.parse.urlencode(q_params)
    last_error = None
    for server in ('de1', 'fi1'):
        url = f'https://{server}.api.radio-browser.info/json/stations/search?{params}'
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'GTA6LiveRadio/2.0'})
            with urllib.request.urlopen(req, timeout=6) as response:
                stations = json.load(response)
            results = []
            for station in stations:
                if station.get('lastcheckok') not in (1, '1', True):
                    continue
                try:
                    stream_url = validate_url(station.get('url_resolved', ''))
                except ValueError:
                    continue
                results.append({
                    'name': station.get('name') or '', 'url': stream_url,
                    'country': station.get('country') or '',
                    'countrycode': station.get('countrycode') or '',
                    'tags': station.get('tags') or '', 'bitrate': station.get('bitrate') or 0,
                    'codec': station.get('codec') or '', 'favicon': station.get('favicon') or '',
                    'votes': station.get('votes') or 0,
                })
            result = {'ok': True, 'results': results[:limit]}
            with _SEARCH_LOCK:
                _SEARCH_CACHE[key] = (now, result)
                _SEARCH_CACHE.move_to_end(key)
                while len(_SEARCH_CACHE) > 64:
                    _SEARCH_CACHE.popitem(last=False)
            return result
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            last_error = exc
    raise ValueError(f'Radio search unavailable: {last_error}')


def fetch_favicon(url):
    url = validate_url(url)
    class SafeRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, msg, headers, newurl):
            validate_url(newurl)
            return super().redirect_request(request, fp, code, msg, headers, newurl)
    req = urllib.request.Request(url, headers={'User-Agent': 'GTA6LiveRadio/2.0'})
    with urllib.request.build_opener(SafeRedirect()).open(req, timeout=6) as response:
        data = response.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise ValueError('Favicon exceeds 2 MB.')
    return data


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # Keep logs clean

    def _check_token(self, qs: dict) -> bool:
        if not STREAM_TOKEN:
            return True
        if self.client_address[0] == "127.0.0.1":
            return True
        hdr = self.headers.get("X-Spotify-Token", "")
        qtok = (qs.get("token") or [""])[0]
        return hdr == STREAM_TOKEN or qtok == STREAM_TOKEN

    def _send_json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _send_text(self, txt: str, status=200):
        raw = txt.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, raw: bytes, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict:
        clen = int(self.headers.get("Content-Length") or "0")
        if clen <= 0 or clen > 262144:
            return {}
        raw = self.rfile.read(clen).decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if not self._check_token(qs):
            self._send_json({"error": "unauthorized"}, 401)
            return

        p = parsed.path
        if p in ('/ps5/pcm', '/ps5/meta', '/api/radio/stations'):
            PREWARMER.touch_activity()
        if p == "/ps5/stations_ver":
            data = SLOTS.snapshot()
            default = data["settings"]["default_car_station"]
            index = next((s["slot"] for s in data["slots"] if s["id"] == default and s["enabled"]), 0)
            self._send_text(f"{data['version']}|{index}\n")
            return

        if p == "/ps5/stations":
            self._send_text("".join(f"{s['id'] if s['enabled'] else 'off'}|{s['name'] if s['enabled'] else 'off'}|{s['freq'] if s['enabled'] else ''}|{s['genre'] if s['enabled'] else ''}|{s['brand_color']}\n" for s in SLOTS.snapshot()["slots"]))
            return

        if p == "/ps5/station_icon":
            station_id = (qs.get("id") or [""])[0]
            if station_id not in BR_BY_ID:
                self._send_json({"error": "unknown_station"}, 404)
                return
            fmt = (qs.get("fmt") or ["bc7"])[0]
            if fmt not in ("bc1", "bc7"):
                self._send_json({"error": "unsupported_icon_format"}, 400)
                return
            expected_size = 32768 if fmt == "bc1" else 65536
            path = BR_LOGO_DIR / f"{station_id}.{fmt}"
            if not path.is_file() or path.stat().st_size != expected_size:
                self._send_json({"error": "icon_unavailable"}, 404)
                return
            self._send_bytes(path.read_bytes(), "application/octet-stream")
            return

        if p == "/ps5/pcm":
            station_id = (qs.get("station") or ["spotify"])[0] or "spotify"
            if station_id != "spotify" and station_id not in BR_BY_ID:
                self._send_json({"error": "unknown_station"}, 404)
                return
            generation = FM.begin_stream(station_id)
            log(f"PS5 PCM stream connected from {self.client_address[0]}: {station_id}")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if station_id != "spotify":
                try:
                    for chunk in PREWARMER.read_stream(station_id, lambda: FM.is_current(generation)):
                        FM.states[station_id]['beat'].feed_10ms(chunk)
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    FM.end_stream(station_id)
                    log(f"PS5 FM PCM stream disconnected: {station_id}")
                return
            q = AUDIO.subscribe()
            normalizer = None
            if PcmNormalizer and SLOTS.snapshot()["settings"].get("normalize_enabled"):
                normalizer = PcmNormalizer(target_db=normalization_target())
            silence = b"\x00" * 1920
            try:
                while FM.is_current(generation):
                    try:
                        chunk = q.get(timeout=0.05)
                    except queue.Empty:
                        # Send quiet keepalive silence only when paused so socket stays alive cleanly
                        chunk = silence
                    if normalizer and chunk is not silence:
                        chunk = normalizer.process(chunk)
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                AUDIO.unsubscribe(q)
                log("PS5 PCM stream disconnected.")
            return

        if p == "/ps5/meta":
            station_id = (qs.get("station") or ["spotify"])[0] or "spotify"
            if station_id != "spotify" and station_id not in BR_BY_ID:
                self._send_json({"error": "unknown_station"}, 404)
                return
            self._send_text(STATE.compact_meta_line() if station_id == "spotify" else FM.compact_meta_line(station_id))
            return

        if p == "/ps5/phone/frame.bc7":
            try:
                w = int((qs.get("w") or ["512"])[0])
                h = int((qs.get("h") or ["1024"])[0])
                w = max(64, min(1024, (w // 64) * 64))
                h = max(64, min(1024, (h // 64) * 64))
                bc7, fseq = PHONE_UI.get_bc7(w, h)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(bc7)))
                self.send_header("X-Frame-Seq", str(fseq))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(bc7)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        if p == "/ps5/phone/status":
            st = STATE.status_dict()
            def clean(s): return str(s or "").replace("|", " ").replace("\n", " ").replace("\r", " ").strip()
            line = "|".join([
                "1" if st.get("playing") else "0",
                "1" if st.get("shuffle") else "0",
                str(int(st.get("volume") if st.get("volume") is not None else 100)),
                str(int(st.get("progress_ms") or 0)),
                str(int(st.get("duration_ms") or 0)),
                str(int(round((st.get("bpm") or 0) * 10))),
                str(int(st.get("energy") or 0)),
                "1" if st.get("ps5_tuned") else "0",
                str(int(COVER_ENC.get()[1])),
                clean(st.get("title")),
                clean(st.get("artist")),
                clean(st.get("album")),
                st["spotify_mode"],
                clean(st.get("zero_api_hint")),
            ]) + "\n"
            self._send_text(line)
            return

        if p == "/ps5/phone/playlists":
            if zero_api_mode():
                self._send_text("\n")
                return
            def clean(s): return str(s or "").replace("|", " ").replace("\n", " ").replace("\r", " ").strip()
            lines = []
            for pl in (STATE.playlists() or []):
                lines.append("|".join([
                    clean(pl.get("id")),
                    clean(pl.get("uri")),
                    str(int(pl.get("tracks") or 0)),
                    "1" if pl.get("pinned") else "0",
                    clean(pl.get("name")),
                ]))
            self._send_text("\n".join(lines) + "\n")
            return

        if p == "/ps5/phone/tracks":
            def clean(s): return str(s or "").replace("|", " ").replace("\n", " ").replace("\r", " ").strip()
            pid = (qs.get("id") or ["recent"])[0]
            items = STATE.recent_tracks() if pid == "recent" else STATE.playlist_tracks(pid)
            lines = []
            for tr in (items or [])[:60]:
                lines.append("|".join([
                    clean(tr.get("uri")),
                    str(int(tr.get("duration_ms") or 0)),
                    clean(tr.get("title")),
                    clean(tr.get("artist")),
                ]))
            self._send_text("\n".join(lines) + "\n")
            return

        if p == "/ps5/cover.rgba":
            st = STATE.status_dict()
            cover_url = st.get("cover")
            raw = COVER_CACHE.get((cover_url, "rgba128")) if cover_url else None
            if raw is None:
                im = PHONE_UI._get_cover_img(cover_url)
                if im is None:
                    self._send_json({"error": "no_cover"}, 404)
                    return
                from PIL import Image
                raw = im.resize((128, 128), Image.Resampling.BILINEAR).convert("RGBA").tobytes()
                COVER_CACHE.put((cover_url, "rgba128"), raw)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
            return

        if p == "/ps5/cover.bc7":
            bc7, cseq = COVER_ENC.get()
            if len(bc7) != 65536:
                self._send_json({"error": "no_cover"}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(bc7)))
            self.send_header("X-Cover-Seq", str(cseq))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(bc7)
            return

        if p == "/api/status":
            self._send_json(STATE.status_dict())
            return

        if p == "/api/radio/health":
            config = SLOTS.snapshot()
            self._send_json({
                "ok": True,
                "uptime_s": round(time.monotonic() - BRIDGE_START_TIME, 1),
                "spotify_mode": "zero_api" if zero_api_mode() else "web_api",
                "normalize_enabled": config["settings"].get("normalize_enabled", False),
                "prewarm": PREWARMER.status(),
                "active_station": FM.selected,
                "config_version": config["version"],
                "slots": HEALTH_MONITOR.snapshot(config["slots"])["slots"],
            })
            return

        if p == "/api/radio/presets":
            presets_path = Path(__file__).resolve().parent / "presets_catalog.json"
            try:
                cat = json.loads(presets_path.read_text(encoding="utf-8"))
                self._send_json({"ok": True, "schema_version": cat.get("schema_version", 1), "presets": cat.get("presets", [])})
            except Exception as exc:
                self._send_json({"ok": False, "presets": [], "error": str(exc)}, 500)
            return

        if p == "/api/radio/catalog":
            try:
                self._send_json(radio_catalog((qs.get("genre") or [""])[0],
                                              (qs.get("country") or [""])[0],
                                              (qs.get("q") or [""])[0]))
            except (OSError, ValueError, KeyError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)
            return

        if p == "/api/radio/config":
            data = SLOTS.snapshot()
            for slot in data["slots"]:
                slot["active"] = FM.selected == slot["id"]
                slot["stream_url"] = (slot.get("stream_urls") or [""])[0]
                slot["fallback_url"] = (slot.get("stream_urls") or ["", ""])[1] if len(slot.get("stream_urls") or []) > 1 else ""
                slot["logo_url"] = f"/api/radio/logo/{slot['id']}.png?v={data['version']}"
            data["active_station"] = FM.selected
            self._send_json(data)
            return

        if p == "/api/radio/stations":
            spotify = STATE.status_dict()
            selected = FM.selected
            items = [{
                "id": "spotify", "name": "Spotify", "freq": "", "city": "",
                "genre": "Sua música", "color": "#1DB954", "active": selected == "spotify",
                "now_title": spotify.get("title") or "", "now_artist": spotify.get("artist") or "",
                "icon_url": "",
            }]
            for station in BR_STATIONS:
                meta = FM.metadata(station["id"])
                items.append({
                    "id": station["id"], "name": station["name"], "freq": station["freq"],
                    "city": station["city"], "genre": station["genre"],
                    "color": station["brand_color"], "active": selected == station["id"],
                    "now_title": meta["title"], "now_artist": meta["artist"],
                    "icon_url": f"/api/radio/logo/{station['id']}.png",
                })
            self._send_json(items)
            return

        if p == "/api/radio/search":
            try:
                self._send_json(radio_search((qs.get('q') or [''])[0],
                                             (qs.get('country') or [''])[0],
                                             (qs.get('tag') or [''])[0],
                                             (qs.get('limit') or ['25'])[0]))
            except (ValueError, OSError) as exc:
                self._send_json({'ok': False, 'error': str(exc)}, 400)
            return

        if p.startswith("/api/radio/logo/") and p.endswith(".png"):
            station_id = p[len("/api/radio/logo/"):-4]
            if station_id not in BR_BY_ID:
                self._send_json({"error": "unknown_station"}, 404)
                return
            path = BR_LOGO_DIR / f"{station_id}.png"
            if not path.is_file():
                self._send_json({"error": "logo_unavailable"}, 404)
                return
            self._send_bytes(path.read_bytes(), "image/png")
            return

        if p == "/api/auth/url":
            self._send_json({"url": OAUTH.auth_url(), "redirect_uri": REDIRECT_URI})
            return

        if p == "/api/playlists":
            if zero_api_mode():
                self._send_json({"items": [], "spotify_mode": "zero_api", "info": ZERO_API_HINT})
            else:
                self._send_json({"items": STATE.playlists()})
            return

        if p == "/api/playlist_tracks":
            pid = (qs.get("id") or ["liked"])[0]
            self._send_json({"items": STATE.playlist_tracks(pid)})
            return

        if p == "/api/recent":
            self._send_json({"items": STATE.recent_tracks()})
            return

        if p == "/api/search":
            qstr = (qs.get("q") or [""])[0]
            self._send_json(STATE.search(qstr))
            return

        self._send_json({"error": "not_found"}, 404)

    def do_PUT(self):
        parsed = urllib.parse.urlparse(self.path)
        if not self._check_token(urllib.parse.parse_qs(parsed.query)):
            self._send_json({"error": "unauthorized"}, 401)
            return
        try:
            if parsed.path == "/api/radio/settings":
                settings, version = SLOTS.update_settings(self._read_json_body())
                PREWARMER.target_db = normalization_target()
                PREWARMER.stop_all()
                self._send_json({"settings": settings, "version": version})
                return
            if parsed.path.startswith("/api/radio/slots/"):
                number = parsed.path.rsplit("/", 1)[-1]
                body = self._read_json_body()
                favicon_url = body.pop('favicon_url', None)
                if favicon_url is not None:
                    image_bytes = fetch_favicon(favicon_url)
                slot, version = SLOTS.update_slot(number, body)
                if favicon_url is not None:
                    version = SLOTS.process_logo(number, image_bytes)
                sync_stations()
                self._send_json({"slot": slot, "version": version})
                return
        except (ValueError, OSError, urllib.error.URLError) as e:
            self._send_json({"error": str(e)}, 400)
            return
        self._send_json({"error": "not_found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        p = parsed.path

        if p == "/internal/event":
            if self.client_address[0] != "127.0.0.1":
                self._send_json({"error": "forbidden"}, 403)
                return
            event = self._read_json_body()
            if not isinstance(event, dict):
                self._send_json({"error": "invalid_event"}, 400)
                return
            STATE.handle_librespot_event(event)
            self._send_json({"ok": True})
            return

        if not self._check_token(qs):
            self._send_json({"error": "unauthorized"}, 401)
            return

        if p == "/ps5/phone/input":
            btn = (qs.get("btn") or [""])[0]
            seq, act = PHONE_UI.handle_input(btn)
            self._send_text(f"{seq}|{act}\n")
            return

        if p == "/ps5/phone/cmd":
            act = (qs.get("act") or [""])[0]
            val = (qs.get("val") or [""])[0]
            uri = (qs.get("uri") or [""])[0]
            ctx = (qs.get("ctx") or [""])[0]
            if act in ("prev", "toggle", "next", "shuffle"):
                STATE.control(act)
            elif act == "volume" and val.isdigit():
                STATE.control("volume", int(val))
            elif act == "play":
                if uri == "liked":
                    tracks = STATE.playlist_tracks("liked") or []
                    uris = [t["uri"] for t in tracks if t.get("uri")]
                    STATE.play_media({"uris": uris[:50]})
                elif ctx and ctx != "liked" and uri:
                    STATE.play_media({"context_uri": ctx, "offset_uri": uri})
                elif uri.startswith("spotify:track:"):
                    STATE.play_media({"uris": [uri]})
                elif uri:
                    STATE.play_media({"context_uri": uri})
            self._send_text("ok\n")
            return

        if p == "/ps5/event":
            ev = (qs.get("ev") or [""])[0]
            if not ev:
                ev = self._read_json_body().get("ev", "")
            self._send_json(STATE.handle_ps5_event(ev))
            return

        if p == "/api/auth/exchange":
            body = self._read_json_body()
            code = body.get("code") or body.get("url") or ""
            try:
                res = OAUTH.exchange_code(code)
                AUDIO.restart()
                threading.Thread(target=STATE.poll_now, daemon=True).start()
                self._send_json(res)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 400)
            return

        if p == "/api/play":
            body = self._read_json_body()
            if body.get("context_uri") == "liked":
                # Play liked songs as explicit track URI list
                tracks = STATE.playlist_tracks("liked")
                uris = [t["uri"] for t in tracks]
                if body.get("offset_uri") in uris:
                    idx = uris.index(body["offset_uri"])
                    uris = uris[idx:] + uris[:idx]
                self._send_json(STATE.play_media({"uris": uris[:50]}))
            else:
                self._send_json(STATE.play_media(body))
            return

        if p == "/api/pin":
            body = self._read_json_body()
            res = STATE.pin_link(body.get("url") or "")
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if p == "/api/control":
            body = self._read_json_body()
            self._send_json(STATE.control(body.get("action", ""), body.get("value")))
            return

        if p.startswith("/api/radio/slots/"):
            parts = p.split("/")
            if len(parts) == 6 and parts[5] in ("test", "logo"):
                try:
                    number = int(parts[4])
                    slot = SLOTS.slot(number)
                    body = self._read_json_body()
                    if parts[5] == "test":
                        self._send_json(SLOTS.test_stream(body.get("url", "")))
                        return
                    if "data_url" in body:
                        data_url = body["data_url"]
                        if not isinstance(data_url, str) or not data_url.startswith("data:image/") or ";base64," not in data_url or len(data_url) > MAX_IMAGE * 2:
                            raise ValueError("data_url de imagem inválida.")
                        image_bytes = base64.b64decode(data_url.split(",", 1)[1], validate=True)
                    else:
                        url = validate_url(body.get("url", ""))
                        class SafeRedirect(urllib.request.HTTPRedirectHandler):
                            def redirect_request(self, request, fp, code, msg, headers, newurl):
                                validate_url(newurl)
                                return super().redirect_request(request, fp, code, msg, headers, newurl)
                        with urllib.request.build_opener(SafeRedirect()).open(url, timeout=8) as response:
                            image_bytes = response.read(MAX_IMAGE + 1)
                    version = SLOTS.process_logo(number, image_bytes)
                    self._send_json({"ok": True, "version": version, "logo_url": f"/api/radio/logo/{slot['id']}.png?v={version}"})
                except (ValueError, OSError, urllib.error.URLError, base64.binascii.Error) as e:
                    self._send_json({"ok": False, "error": str(e)}, 400)
                return

        if p == "/api/radio/select":
            body = self._read_json_body()
            station_id = body.get("station", "")
            if not isinstance(station_id, str) or not FM.select(station_id):
                self._send_json({"ok": False, "error": "unknown_station"}, 400)
                return
            self._send_json({"ok": True, "station": station_id})
            return

        self._send_json({"error": "not_found"}, 404)


class CallbackHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        code = (qs.get("code") or [""])[0]
        if code:
            try:
                OAUTH.exchange_code(code)
                AUDIO.restart()
                threading.Thread(target=STATE.poll_now, daemon=True).start()
                html = "<html><body style='background:#111;color:#1db954;font-family:sans-serif;padding:40px'><h2>Spotify conectado ao GTA VI Radio!</h2><p>Pode fechar esta aba e voltar ao PS5 / Web Remote.</p></body></html>"
                self.send_response(200)
            except Exception as e:
                html = f"<html><body><h2>Erro OAuth: {e}</h2></body></html>"
                self.send_response(500)
        else:
            html = "<html><body><h2>Faltou o parâmetro code.</h2></body></html>"
            self.send_response(400)
        raw = html.encode("utf-8")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO.start()
    HEALTH_MONITOR.start()

    cb_srv = ThreadingHTTPServer(("127.0.0.1", CALLBACK_PORT), CallbackHandler)
    threading.Thread(target=cb_srv.serve_forever, daemon=True).start()

    srv = ThreadingHTTPServer(("0.0.0.0", BRIDGE_PORT), BridgeHandler)
    log(f"GTA VI Spotify Radio Bridge listening on :{BRIDGE_PORT} (OAuth callback 127.0.0.1:{CALLBACK_PORT})")

    def shutdown(sig, frame):
        log("Shutting down...")
        HEALTH_MONITOR.stop()
        AUDIO.running = False
        AUDIO.restart()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    srv.serve_forever()


if __name__ == "__main__":
    main()
