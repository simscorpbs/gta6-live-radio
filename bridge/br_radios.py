"""Brazilian FM station registry and client-scoped live PCM capture."""

import os
import re
import subprocess
import threading
import time
import urllib.request
import urllib.parse
import weakref
from pathlib import Path
from audio_norm import PcmNormalizer

LOGO_DIR = Path(__file__).with_name("logos")

STATIONS = [
    {"id": "metropolitana", "name": "Metropolitana FM", "freq": "98.5 FM", "city": "SP", "genre": "Pop / Hits / Funk", "brand_color": "#F3C512", "accent_color": "#151515", "stream_urls": ["https://ice.fabricahost.com.br/metropolitana985sp", "http://ice.fabricahost.com.br/metropolitana985sp"]},
    {"id": "jovempan", "name": "Jovem Pan FM", "freq": "100.9 FM", "city": "SP", "genre": "Hits / Pop / Entretenimento", "brand_color": "#E62D36", "accent_color": "#FFFFFF", "stream_urls": ["https://stream.zeno.fm/c45wbq2us3buv", "http://stream.zeno.fm/c45wbq2us3buv"]},
    {"id": "alphafm", "name": "Alpha FM", "freq": "101.7 FM", "city": "SP", "genre": "Adulto Contemporâneo", "brand_color": "#204D99", "accent_color": "#FFFFFF", "stream_urls": ["https://playerservices.streamtheworld.com/api/livestream-redirect/RADIO_ALPHAFM_ADP.aac", "https://26563.live.streamtheworld.com/RADIO_ALPHAFM_ADP.aac"]},
    {"id": "radiorock89", "name": "89 FM Rádio Rock", "freq": "89.1 FM", "city": "SP", "genre": "Rock clássico / atual", "brand_color": "#D6222F", "accent_color": "#FFFFFF", "stream_urls": ["https://playerservices.streamtheworld.com/api/livestream-redirect/RADIO_89FM_ADP.aac", "https://playerservices.streamtheworld.com/api/livestream-redirect/RADIO_89FM_ADP_SC"]},
    {"id": "mixfm", "name": "Mix FM", "freq": "106.3 FM", "city": "SP", "genre": "Pop / Eletrônica / Hits", "brand_color": "#E72D43", "accent_color": "#FFDF33", "stream_urls": ["https://playerservices.streamtheworld.com/api/livestream-redirect/MIXFM_SAOPAULOAAC.aac", "https://playerservices.streamtheworld.com/api/livestream-redirect/MIXFM_SAOPAULOAAC"]},
    {"id": "antena1", "name": "Antena 1", "freq": "94.7 FM", "city": "SP", "genre": "Internacional clássico / atual", "brand_color": "#254782", "accent_color": "#E53632", "stream_urls": ["https://hd-antena1.crossradio.com.br/stream/2;", "https://antenaone.crossradio.com.br/antena-1.mp3"]},
    {"id": "bandfm", "name": "Band FM", "freq": "96.1 FM", "city": "SP", "genre": "Sertanejo / Pagode / Pop", "brand_color": "#E5322D", "accent_color": "#FFFFFF", "stream_urls": ["https://playerservices.streamtheworld.com/api/livestream-redirect/BANDFM_SPAAC.aac", "https://playerservices.streamtheworld.com/api/livestream-redirect/BANDFM_SPAAC"]},
    {"id": "fmodia", "name": "FM O Dia", "freq": "100.5 FM", "city": "RJ", "genre": "Funk / Pagode / Axé", "brand_color": "#1597D4", "accent_color": "#FFFFFF", "stream_urls": ["https://streaming.livespanel.com:20000/live", "http://streaming.livespanel.com:20000/live"]},
]
BY_ID = {station["id"]: station for station in STATIONS}
_REGISTRY_LOCK = threading.RLock()
_INSTANCES = weakref.WeakSet()
FM_AUDIO_FILTER = "dynaudnorm=f=200:g=15:p=0.52:m=12.0:s=10.0,volume=-1.5dB,alimiter=limit=0.86:attack=5:release=50"


def _is_hls(url):
    path = urllib.parse.urlsplit(url).path.lower()
    return path.endswith('.m3u8') or '/hls/' in path


def _input_options(url, icy_metadata=False):
    options = ["-reconnect", "1", "-reconnect_streamed", "1",
               "-reconnect_delay_max", "5", "-rw_timeout", "8000000"]
    if _is_hls(url):
        options += ["-protocol_whitelist", "file,http,https,tcp,tls,crypto"]
    elif icy_metadata:
        options += ["-headers", "Icy-MetaData: 1\r\n"]
    return options


def get_station(station_id):
    """Return the current station definition, including runtime URL overrides."""
    with _REGISTRY_LOCK:
        return BY_ID.get(station_id)


def reload_stations(stations_list):
    """Replace the registry in place so existing bridge imports see new stations."""
    updated = {}
    for station in stations_list:
        sid = station.get("id")
        urls = station.get("stream_urls")
        if not isinstance(sid, str) or not sid or sid in updated or not isinstance(urls, list) or not urls:
            raise ValueError("Each station needs a unique id and nonempty stream_urls list")
        updated[sid] = dict(station)
    with _REGISTRY_LOCK:
        STATIONS[:] = updated.values()
        BY_ID.clear()
        BY_ID.update(updated)
        for instance in list(_INSTANCES):
            with instance.lock:
                for sid in updated:
                    instance.states.setdefault(sid, instance._new_state())
                for sid in list(instance.states):
                    if sid not in updated and instance.states[sid]["clients"] == 0:
                        del instance.states[sid]
_TITLE = re.compile(r"StreamTitle\s*=\s*['\"]([^'\"]*)", re.I)
_FFMPEG_TITLE = re.compile(r"\bStreamTitle\s*:\s*(.+)", re.I)
_JUNK_TITLE = re.compile(r"^(?:stream|live|audio|mp3|aac|unknown|advertisement|-|\d+)$", re.I)


def clean_field(value):
    return str(value or "").replace("|", "/").replace("\r", " ").replace("\n", " ").strip()[:60]


class FMState:
    """Metadata and beat state; ffmpeg exists only during a PCM HTTP response."""

    def __init__(self, beat_factory, logger):
        self.lock = threading.Lock()
        self.beat_factory = beat_factory
        self.logger = logger
        with _REGISTRY_LOCK:
            self.states = {sid: self._new_state() for sid in BY_ID}
            _INSTANCES.add(self)
        self.selected = "spotify"
        self.generation = 0
        self.active_proc = None

    def _new_state(self):
        return {"beat": self.beat_factory(), "title": "", "artist": "", "playing": False, "seq": 1, "clients": 0}

    def select(self, station_id):
        if station_id != "spotify" and get_station(station_id) is None:
            return False
        with self.lock:
            self.selected = station_id
        if get_station(station_id) is not None:
            threading.Thread(target=self.probe_metadata, args=(station_id,), daemon=True).start()
        return True

    def begin_stream(self, station_id):
        with self.lock:
            previous = self.active_proc
            self.generation += 1
            generation = self.generation
            self.selected = station_id
            if station_id in self.states:
                state = self.states[station_id]
                state["clients"] += 1
                state["playing"] = True
                state["beat"].reset()
                state["title"] = ""
                state["artist"] = ""
                state["seq"] += 1
        if previous is not None and previous.poll() is None:
            previous.terminate()
        return generation

    def is_current(self, generation):
        with self.lock:
            return self.generation == generation

    def end_stream(self, station_id):
        if station_id in self.states:
            with self.lock:
                state = self.states[station_id]
                state["clients"] = max(0, state["clients"] - 1)
                state["playing"] = state["clients"] > 0

    def set_title(self, station_id, raw):
        raw = clean_field(raw).strip(" \"' ;")
        if (not raw or _JUNK_TITLE.fullmatch(raw) or re.search(r"https?://", raw, re.I)
                or "#song#" in raw.lower() or "#singer#" in raw.lower()):
            return
        if " - " in raw:
            artist, title = raw.split(" - ", 1)
        else:
            station = get_station(station_id)
            title, artist = raw, station["name"] if station else station_id
        if not title.strip() or _JUNK_TITLE.fullmatch(title.strip()):
            return
        with self.lock:
            state = self.states.get(station_id)
            if state is None:
                return
            if (title, artist) != (state["title"], state["artist"]):
                state["title"], state["artist"] = clean_field(title), clean_field(artist)
                state["seq"] += 1

    def probe_metadata(self, station_id, stop=None):
        """Read optional Icecast/Shoutcast ICY blocks; close promptly on disconnect."""
        station = get_station(station_id)
        if station is None:
            return
        for url in station["stream_urls"]:
            if _is_hls(url):
                continue  # HLS segments do not carry Icecast ICY metadata.
            if stop is not None and stop.is_set():
                return
            try:
                req = urllib.request.Request(url, headers={"Icy-MetaData": "1", "User-Agent": "GTA6RadioBridge/1.0"})
                with urllib.request.urlopen(req, timeout=8) as response:
                    interval = int(response.headers.get("icy-metaint", "0"))
                    if not 0 < interval <= 1048576:
                        return
                    for _ in range(120 if stop is not None else 3):
                        if stop is not None and stop.is_set():
                            return
                        remaining = interval
                        while remaining > 0:
                            chunk = response.read(min(remaining, 16384))
                            if not chunk:
                                return
                            remaining -= len(chunk)
                        length_byte = response.read(1)
                        if not length_byte:
                            return
                        raw = response.read(length_byte[0] * 16).decode("utf-8", "replace")
                        match = _TITLE.search(raw)
                        if match:
                            self.set_title(station_id, match.group(1))
                return
            except Exception:
                continue

    def metadata(self, station_id):
        with self.lock:
            state = self.states[station_id]
            playing, title, artist, seq = state["playing"], state["title"], state["artist"], state["seq"]
        bpm, energy = state["beat"].snapshot()
        station = get_station(station_id)
        if station is None:
            station = {"name": station_id, "freq": "", "city": ""}
        return {"playing": playing, "title": title or station["name"], "artist": artist or f"{station['freq']} · {station['city']}", "bpm10": int(round(bpm * 10)) if playing else 0, "energy": energy if playing else 0, "seq": seq}

    def compact_meta_line(self, station_id):
        m = self.metadata(station_id)
        # Match the existing seven-field Spotify wire format, including its sequence field.
        return f"{int(m['playing'])}|{m['seq']}|{clean_field(m['title'])}|{clean_field(m['artist'])}|{m['bpm10']}|{m['energy']}|{m['seq']}\n"

    def stream(self, station_id, write, generation, target_db=-16.0):
        state = self.states[station_id]
        stop = threading.Event()
        normalizer = PcmNormalizer(target_db)
        threading.Thread(target=self.probe_metadata, args=(station_id, stop), daemon=True).start()
        try:
            while self.is_current(generation):
                streamed = False
                station = get_station(station_id)
                if station is None:
                    return
                for url in station["stream_urls"]:
                    if not self.is_current(generation):
                        return
                    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info", *_input_options(url, icy_metadata=True), "-fflags", "nobuffer", "-flags", "low_delay", "-analyzeduration", "400000", "-probesize", "65536", "-i", url, "-vn", "-af", FM_AUDIO_FILTER, "-ac", "2", "-ar", "48000", "-acodec", "pcm_s16le", "-f", "s16le", "pipe:1"]
                    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
                    with self.lock:
                        self.active_proc = proc
                    def drain_stderr(process):
                        with process.stderr:
                            for raw in iter(process.stderr.readline, b""):
                                line = raw.decode("utf-8", "replace").strip()
                                match = _FFMPEG_TITLE.search(line)
                                if match:
                                    self.set_title(station_id, match.group(1))
                    threading.Thread(target=drain_stderr, args=(proc,), daemon=True).start()
                    pending = bytearray()
                    pace_t0 = None
                    sent_chunks = 0
                    try:
                        while self.is_current(generation):
                            data = proc.stdout.read(1920)
                            if not data:
                                break
                            pending.extend(data)
                            while len(pending) >= 1920:
                                chunk = bytes(pending[:1920])
                                del pending[:1920]
                                chunk = normalizer.process(chunk)
                                state["beat"].feed_10ms(chunk)
                                # Exact 48 kHz real-time pacing (1920 B = 10 ms) after 150 ms prebuffer
                                # so Icecast/HLS burst buffers never overflow the PS5 PCM ring!
                                now_m = time.monotonic()
                                if pace_t0 is None:
                                    pace_t0 = now_m - 0.150
                                sent_chunks += 1
                                target_m = pace_t0 + (sent_chunks * 0.010)
                                if target_m > now_m:
                                    time.sleep(target_m - now_m)
                                elif (now_m - target_m) > 0.250:
                                    pace_t0 = now_m - (sent_chunks * 0.010)
                                write(chunk)
                                streamed = True
                    finally:
                        with self.lock:
                            if self.active_proc is proc:
                                self.active_proc = None
                        if proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=1)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=1)
                        proc.stdout.close()
                if not self.is_current(generation):
                    break
                time.sleep(0.3 if streamed else 1.0)
        finally:
            stop.set()
            self.end_stream(station_id)


PCM_CHUNK = 1920
RING_BYTES = 480000  # 2.5 seconds of 48 kHz stereo s16le
IDLE_TIMEOUT_SEC = 1200


def _decode_command(url):
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", *_input_options(url),
            "-fflags", "nobuffer", "-flags", "low_delay", "-i", url, "-vn",
            "-af", FM_AUDIO_FILTER, "-ac", "2", "-ar", "48000", "-acodec", "pcm_s16le",
            "-f", "s16le", "pipe:1"]


class _WarmRing:
    def __init__(self, station):
        self.station = dict(station)
        self.buffer = bytearray()
        self.head = 0
        self.condition = threading.Condition()
        self.stop = threading.Event()
        self.proc = None
        self.thread = None

    def write(self, data):
        with self.condition:
            self.buffer.extend(data)
            self.head += len(data)
            if len(self.buffer) > RING_BYTES:
                del self.buffer[:len(self.buffer) - RING_BYTES]
            self.condition.notify_all()

    def read(self, cursor, timeout=0.05):
        with self.condition:
            if self.head - cursor < PCM_CHUNK and not self.stop.is_set():
                self.condition.wait(timeout)
            cursor = max(cursor, self.head - len(self.buffer))
            if self.head - cursor < PCM_CHUNK:
                return None, cursor
            offset = cursor - (self.head - len(self.buffer))
            return bytes(self.buffer[offset:offset + PCM_CHUNK]), cursor + PCM_CHUNK


class FMPrewarmer:
    """Lazily maintains one decoder and a bounded PCM ring per configured station."""

    def __init__(self, stations=None, idle_timeout_sec=IDLE_TIMEOUT_SEC, target_db=-16.0):
        self.lock = threading.RLock()
        self.stations = {s['id']: dict(s) for s in (stations if stations is not None else STATIONS)}
        self.rings = {}
        self.direct_procs = {}
        self.idle_timeout_sec = idle_timeout_sec
        self.target_db = target_db
        self.last_activity_ts = time.monotonic()
        self.watchdog = None

    def touch_activity(self):
        with self.lock:
            self.last_activity_ts = time.monotonic()
            if os.environ.get('RADIO_PREWARM', '1') == '0':
                return
            for sid, station in self.stations.items():
                if sid not in self.rings:
                    ring = _WarmRing(station)
                    self.rings[sid] = ring
                    ring.thread = threading.Thread(target=self._decode, args=(ring,), daemon=True)
                    ring.thread.start()
            if self.watchdog is None or not self.watchdog.is_alive():
                self.watchdog = threading.Thread(target=self._watch, daemon=True)
                self.watchdog.start()

    def _decode(self, ring):
        delay = 2
        while not ring.stop.is_set():
            for url in ring.station['stream_urls']:
                if ring.stop.is_set():
                    return
                proc = None
                try:
                    with ring.condition:
                        if ring.stop.is_set():
                            return
                        proc = subprocess.Popen(_decode_command(url), stdout=subprocess.PIPE,
                                                stderr=subprocess.DEVNULL, bufsize=0)
                        ring.proc = proc
                    normalizer = PcmNormalizer(self.target_db)
                    pending = bytearray()
                    while not ring.stop.is_set():
                        data = proc.stdout.read(PCM_CHUNK)
                        if not data:
                            break
                        pending.extend(data)
                        while len(pending) >= PCM_CHUNK:
                            ring.write(normalizer.process(bytes(pending[:PCM_CHUNK])))
                            del pending[:PCM_CHUNK]
                            delay = 2
                except OSError:
                    pass
                finally:
                    with ring.condition:
                        if ring.proc is proc:
                            ring.proc = None
                    if proc is not None:
                        self._terminate(proc)
            if ring.stop.wait(delay):
                break
            delay = min(delay * 2, 30)

    @staticmethod
    def _terminate(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)
        if proc.stdout:
            proc.stdout.close()

    def _stop_ring(self, ring):
        with ring.condition:
            ring.stop.set()
            proc = ring.proc
            ring.condition.notify_all()
        if proc is not None:
            self._terminate(proc)
        if ring.thread and ring.thread is not threading.current_thread():
            ring.thread.join(timeout=2)

    def stop_all(self):
        with self.lock:
            rings = list(self.rings.values())
            self.rings.clear()
            direct = list(self.direct_procs.values())
            self.direct_procs.clear()
        for ring in rings:
            self._stop_ring(ring)
        for proc in direct:
            self._terminate(proc)

    def _watch(self):
        while True:
            with self.lock:
                remaining = self.idle_timeout_sec - (time.monotonic() - self.last_activity_ts)
                if not self.rings:
                    return
            if remaining <= 0:
                self.stop_all()
                return
            time.sleep(min(remaining, 1.0))

    def reload_stations(self, stations):
        updated = {s['id']: dict(s) for s in stations}
        with self.lock:
            active = bool(self.rings) and time.monotonic() - self.last_activity_ts < self.idle_timeout_sec
            removed = [self.rings.pop(sid) for sid in list(self.rings)
                       if sid not in updated or self.rings[sid].station != updated[sid]]
            self.stations = updated
        for ring in removed:
            self._stop_ring(ring)
        if active:
            self.touch_activity()

    def is_warm(self, station_id):
        with self.lock:
            ring = self.rings.get(station_id)
        return bool(ring and len(ring.buffer) >= PCM_CHUNK)

    def read_stream(self, station_id, stop_check):
        with self.lock:
            ring = self.rings.get(station_id)
        if ring and ring.head >= PCM_CHUNK:
            cursor = max(ring.head - 40 * PCM_CHUNK, ring.head - len(ring.buffer))
            next_send = time.monotonic()
            while stop_check() and not ring.stop.is_set():
                chunk, cursor = ring.read(cursor)
                if chunk is not None:
                    delay = next_send - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)
                    yield chunk
                    next_send = max(next_send + 0.010, time.monotonic())
            return
        # A cold request owns its decoder, so first retire the background decoder.
        if ring:
            with self.lock:
                self.rings.pop(station_id, None)
            self._stop_ring(ring)
        station = self.stations.get(station_id)
        if not station:
            return
        normalizer = PcmNormalizer(self.target_db)
        for url in station['stream_urls']:
            if not stop_check():
                return
            with self.lock:
                previous = self.direct_procs.pop(station_id, None)
                if previous is not None:
                    self._terminate(previous)
                proc = subprocess.Popen(_decode_command(url), stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0)
                self.direct_procs[station_id] = proc
            try:
                while stop_check():
                    chunk = proc.stdout.read(PCM_CHUNK)
                    if len(chunk) < PCM_CHUNK:
                        break
                    yield normalizer.process(chunk)
            finally:
                with self.lock:
                    if self.direct_procs.get(station_id) is proc:
                        del self.direct_procs[station_id]
                self._terminate(proc)

    def status(self):
        with self.lock:
            return {'enabled': os.environ.get('RADIO_PREWARM', '1') != '0',
                    'active': bool(self.rings),
                    'warmed': [sid for sid, ring in self.rings.items() if len(ring.buffer) >= PCM_CHUNK],
                    'idle_sec': int(max(0, time.monotonic() - self.last_activity_ts))}
