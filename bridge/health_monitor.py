"""Lightweight stream checks and bounded in-memory cover cache."""

from collections import OrderedDict
import os
import threading
import time
import urllib.request


class LruBytesCache:
    def __init__(self, max_items=64, max_bytes=8 * 1024 * 1024):
        self.max_items = max_items
        self.max_bytes = max_bytes
        self._items = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key, value):
        if not isinstance(value, bytes):
            raise TypeError("cache values must be bytes")
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self._bytes -= len(old)
            if self.max_items <= 0 or len(value) > self.max_bytes:
                return
            self._items[key] = value
            self._bytes += len(value)
            while len(self._items) > self.max_items or self._bytes > self.max_bytes:
                _, removed = self._items.popitem(last=False)
                self._bytes -= len(removed)


class RadioHealthMonitor:
    def __init__(self, slots_provider=None, interval=300):
        self.slots_provider = slots_provider
        self.interval = interval
        self._results = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    @staticmethod
    def _probe(url):
        started = time.monotonic()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "GTA6SpotifyRadio/1.0"})
            with urllib.request.urlopen(req, timeout=4) as response:
                status = response.status
                response.read(2048)
            if status == 200:
                return round((time.monotonic() - started) * 1000)
        except Exception:
            pass
        return None

    def probe_once(self, slots_list):
        results = {}
        for slot in slots_list:
            status, latency, index = "disabled", None, None
            if slot.get("enabled"):
                status = "down"
                for i, url in enumerate((slot.get("stream_urls") or [])[:2]):
                    if not url:
                        continue
                    latency = self._probe(url)
                    if latency is not None:
                        status, index = ("ok" if i == 0 else "degraded"), i
                        break
            results[slot["id"]] = {
                "status": status, "latency_ms": latency,
                "checked_at": time.time(), "active_url_index": index,
            }
        with self._lock:
            self._results.update(results)
        return self.snapshot(slots_list)

    def snapshot(self, slots_list):
        with self._lock:
            results = dict(self._results)
        slots = []
        for slot in slots_list:
            health = results.get(slot["id"], {
                "status": "down", "latency_ms": None,
                "checked_at": None, "active_url_index": None,
            })
            if not slot.get("enabled"):
                health = dict(health, status="disabled", latency_ms=None, active_url_index=None)
            slots.append(dict(slot, **health))
        return {"slots": slots}

    def start(self):
        if self._thread is not None:
            return
        if self.slots_provider is None:
            raise ValueError("slots_provider is required to start")
        self._thread = threading.Thread(target=self._run, name="radio-health", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        if hasattr(os, "SCHED_IDLE"):
            try:
                os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
            except (OSError, PermissionError):
                pass
        while not self._stop.is_set():
            try:
                self.probe_once(self.slots_provider())
            except Exception:
                pass  # Keep the monitor alive if the slot store is temporarily unavailable.
            self._stop.wait(self.interval)
