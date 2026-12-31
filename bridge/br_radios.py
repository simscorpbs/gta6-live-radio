"""Brazilian FM station registry and client-scoped live PCM capture."""

import re
import subprocess
import threading
import time
import urllib.request
import weakref
from pathlib import Path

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
FM_AUDIO_FILTER = "dynaudnorm=f=150:g=15:p=0.90:m=12:s=8,alimiter=limit=0.95:attack=5:release=50"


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

    def stream(self, station_id, write, generation):
        state = self.states[station_id]
        stop = threading.Event()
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
                    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-rw_timeout", "8000000", "-headers", "Icy-MetaData: 1\r\n", "-fflags", "nobuffer", "-flags", "low_delay", "-analyzeduration", "400000", "-probesize", "65536", "-i", url, "-vn", "-af", FM_AUDIO_FILTER, "-ac", "2", "-ar", "48000", "-acodec", "pcm_s16le", "-f", "s16le", "pipe:1"]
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
