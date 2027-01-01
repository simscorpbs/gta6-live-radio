"""Offline health, asset, and embedded Web Remote regression checks."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
sys.path.insert(0, str(ROOT))

import health_monitor
import slots_store


class LruBytesCacheTests(unittest.TestCase):
    def test_hit_miss_and_get_refreshes_lru_order(self):
        cache = health_monitor.LruBytesCache(max_items=2, max_bytes=10)
        self.assertIsNone(cache.get('missing'))
        cache.put('a', b'a')
        cache.put('b', b'b')
        self.assertEqual(cache.get('a'), b'a')
        cache.put('c', b'c')
        self.assertIsNone(cache.get('b'))
        self.assertEqual(cache.get('a'), b'a')
        self.assertEqual(cache.get('c'), b'c')

    def test_byte_budget_replacement_and_oversized_values(self):
        cache = health_monitor.LruBytesCache(max_items=4, max_bytes=5)
        cache.put('a', b'abc')
        cache.put('b', b'de')
        cache.put('c', b'f')
        self.assertIsNone(cache.get('a'))
        cache.put('b', b'12345')
        self.assertIsNone(cache.get('c'))
        self.assertEqual(cache.get('b'), b'12345')
        cache.put('b', b'123456')
        self.assertIsNone(cache.get('b'))
        self.assertEqual(cache._bytes, 0)
        with self.assertRaises(TypeError):
            cache.put('x', 'text')

    def test_concurrent_gets_and_puts_preserve_bounds(self):
        cache = health_monitor.LruBytesCache(max_items=16, max_bytes=64)

        def exercise(worker):
            for index in range(200):
                key = (worker, index % 5)
                cache.put(key, bytes([worker]) * (index % 7 + 1))
                cache.get(key)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(exercise, range(8)))
        with cache._lock:
            self.assertLessEqual(len(cache._items), 16)
            self.assertLessEqual(cache._bytes, 64)
            self.assertEqual(cache._bytes, sum(map(len, cache._items.values())))


class RadioHealthMonitorTests(unittest.TestCase):
    def setUp(self):
        self.slots = [
            {'id': 'fm', 'enabled': True, 'stream_urls': ['https://primary', 'https://backup']},
            {'id': 'off', 'enabled': False, 'stream_urls': ['https://unused']},
        ]
        self.monitor = health_monitor.RadioHealthMonitor()

    def test_snapshot_defaults_and_disabled_slot(self):
        snapshot = self.monitor.snapshot(self.slots)
        self.assertEqual(list(snapshot), ['slots'])
        self.assertEqual([s['id'] for s in snapshot['slots']], ['fm', 'off'])
        self.assertEqual(snapshot['slots'][0]['status'], 'down')
        self.assertEqual(snapshot['slots'][1]['status'], 'disabled')
        for slot in snapshot['slots']:
            self.assertIsNone(slot['checked_at'])
            self.assertIsNone(slot['latency_ms'])
            self.assertIsNone(slot['active_url_index'])

    def test_primary_fallback_down_and_disabled_transitions(self):
        with patch.object(self.monitor, '_probe', side_effect=[12, None, 37, None, None]) as probe, \
                patch.object(health_monitor.time, 'time', return_value=1234.5):
            outcomes = [self.monitor.probe_once(self.slots)['slots'] for _ in range(3)]
        self.assertEqual([s[0]['status'] for s in outcomes], ['ok', 'degraded', 'down'])
        self.assertEqual([s[0]['latency_ms'] for s in outcomes], [12, 37, None])
        self.assertEqual([s[0]['active_url_index'] for s in outcomes], [0, 1, None])
        self.assertTrue(all(s[0]['checked_at'] == 1234.5 for s in outcomes))
        self.assertTrue(all(s[1]['status'] == 'disabled' for s in outcomes))
        self.assertTrue(all(s[1]['latency_ms'] is None for s in outcomes))
        self.assertEqual([call.args[0] for call in probe.call_args_list],
                         ['https://primary', 'https://primary', 'https://backup',
                          'https://primary', 'https://backup'])

    def test_probe_measures_success_latency_and_handles_failure(self):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, size):
                self_read_sizes.append(size)
                return b'audio'

        self_read_sizes = []
        with patch.object(health_monitor.time, 'monotonic', side_effect=[1.0, 1.125]), \
                patch.object(health_monitor.urllib.request, 'urlopen', return_value=Response()) as open_url:
            self.assertEqual(self.monitor._probe('https://primary'), 125)
        self.assertEqual(self_read_sizes, [2048])
        self.assertEqual(open_url.call_args.kwargs['timeout'], 4)
        with patch.object(health_monitor.urllib.request, 'urlopen', side_effect=TimeoutError):
            self.assertIsNone(self.monitor._probe('https://primary'))


class SlotsStoreEdgeTests(unittest.TestCase):
    def test_normalize_target_validates_then_clamps_and_persists(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'stations.json'
            store = slots_store.SlotsStore(path)
            for requested, expected in [(-30, -24.0), (-24, -24.0),
                                        (-14, -14.0), (-6, -6.0), (-5, -6.0)]:
                with self.subTest(requested=requested):
                    settings, _ = store.update_settings({'normalize_target_db': requested})
                    self.assertEqual(settings['normalize_target_db'], expected)
                    self.assertEqual(slots_store.SlotsStore(path).snapshot()['settings'], settings)
            before = store.snapshot()
            for invalid in (-31, -4, True, None, '−14', float('nan'), float('inf')):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    store.update_settings({'normalize_target_db': invalid})
            self.assertEqual(store.snapshot(), before)
            self.assertEqual(json.loads(path.read_text()), before)


class ReleaseAssetTests(unittest.TestCase):
    def test_default_station_schema_and_logo_sets(self):
        data = json.loads((ROOT / 'stations.default.json').read_text(encoding='utf-8'))
        self.assertEqual(set(data), {'version', 'settings', 'slots'})
        self.assertIsInstance(data['version'], int)
        self.assertEqual(set(data['settings']),
                         {'default_car_station', 'normalize_enabled', 'normalize_target_db'})
        self.assertEqual(data['settings']['default_car_station'], 'spotify')
        self.assertIsInstance(data['settings']['normalize_enabled'], bool)
        self.assertTrue(-24.0 <= data['settings']['normalize_target_db'] <= -6.0)
        slots = data['slots']
        self.assertEqual(len(slots), 8)
        self.assertEqual([slot['slot'] for slot in slots], list(range(1, 9)))
        ids = [slot['id'] for slot in slots]
        self.assertEqual(len(set(ids)), 8)
        for slot in slots:
            with self.subTest(station=slot['id']):
                self.assertEqual(set(slot), {'slot', 'enabled', 'id', 'name', 'freq',
                                             'city', 'genre', 'brand_color',
                                             'accent_color', 'stream_urls'})
                sid = slot['id']
                self.assertRegex(sid, r'^[a-z0-9_-]{1,32}$')
                self.assertTrue(slot['enabled'])
                self.assertRegex(slot['freq'], r'^\d{2,3}\.\d FM$')
                self.assertTrue(87.5 <= float(slot['freq'].split()[0]) <= 108.0)
                self.assertTrue(slot['name'])
                self.assertTrue(slot['city'])
                self.assertTrue(slot['genre'])
                for color in ('brand_color', 'accent_color'):
                    self.assertRegex(slot[color], r'^#[0-9a-fA-F]{6}$')
                self.assertIn(len(slot['stream_urls']), (1, 2))
                for index, url in enumerate(slot['stream_urls']):
                    parsed = urlsplit(url)
                    self.assertIn(parsed.scheme, ('https',) if index == 0 else ('http', 'https'))
                    self.assertTrue(parsed.hostname)
                self.assertEqual((ROOT / 'logos' / f'{sid}.bc7').stat().st_size, 65536)
                self.assertEqual((ROOT / 'logos' / f'{sid}.bc1').stat().st_size, 32768)
                with Image.open(ROOT / 'logos' / f'{sid}.png') as image:
                    self.assertEqual((image.format, image.size), ('PNG', (256, 256)))
                    image.verify()

    def test_embedded_web_remote_javascript_syntax(self):
        source = REPO / 'mods/openleonida-web-remote/base/loader/src/web_server.cpp'
        if not source.is_file():
            self.skipTest('Web Remote source is not present in this checkout')
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed')
        scripts = re.findall(r'<script(?:\s[^>]*)?>(.*?)</script\s*>',
                             source.read_text(encoding='utf-8'), re.I | re.S)
        self.assertTrue(scripts, 'No embedded Web Remote script found')
        with tempfile.TemporaryDirectory() as folder:
            for index, script in enumerate(scripts):
                with self.subTest(script=index):
                    path = Path(folder) / f'embedded-{index}.js'
                    path.write_text(script, encoding='utf-8')
                    result = subprocess.run([node, '--check', str(path)],
                                            capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_hardcoded_spotify_credentials_in_bridge_sources(self):
        assignment = re.compile(
            r'(?i)\b(?:SPOTIFY_)?(?:CLIENT_ID|CLIENT_SECRET|ACCESS_TOKEN|REFRESH_TOKEN)'
            r'\b\s*(?:=|:)\s*[\'\"]([^\'\"\s]{16,})[\'\"]')
        bearer = re.compile(r'(?i)\bBearer\s+BQ[A-Za-z0-9_-]{30,}\b')
        exposed = []
        for path in ROOT.rglob('*'):
            if not path.is_file() or path.name == '.env' or '__pycache__' in path.parts:
                continue
            if path.suffix not in ('.py', '.json', '.sh', '.md', '.txt', '.cpp', '.example'):
                continue
            content = path.read_text(encoding='utf-8')
            if assignment.search(content) or bearer.search(content):
                exposed.append(str(path.relative_to(ROOT)))
        self.assertEqual(exposed, [], f'Possible Spotify credentials in: {exposed}')


if __name__ == '__main__':
    unittest.main()
