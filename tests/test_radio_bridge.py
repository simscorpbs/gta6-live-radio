"""Offline regression tests for the Spotify/Brazilian FM bridge."""
from array import array
import io
import json
import math
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import audio_norm
import br_radios
import bridge
import slots_store
import zero_api_provider


def sine(db, frames=480):
    peak = 32767 * 10 ** (db / 20)
    return array('h', (round(peak * math.sin(2 * math.pi * 1000 * i / 48000))
                       for i in range(frames) for _ in range(2))).tobytes()


def peak(data):
    return max(abs(sample) for sample in array('h', data))


def rms_db(data):
    samples = array('h', data)
    return 20 * math.log10(math.sqrt(sum(x * x for x in samples) / len(samples)) / 32768)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'stations.json'
        self.store = slots_store.SlotsStore(self.path)

    def test_default_seeding(self):
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved['version'], 1)
        self.assertEqual([s['slot'] for s in saved['slots']], list(range(1, 9)))
        ids = [s['id'] for s in saved['slots']]
        self.assertEqual(len(set(ids)), 8)
        self.assertTrue(all(re.fullmatch(r'[a-z0-9_-]{1,32}', sid) for sid in ids))
        self.assertEqual(saved, json.loads((ROOT / 'stations.default.json').read_text()))

    def test_slot_update_persists_atomically(self):
        original_replace = slots_store.os.replace
        replacements = []
        def observed_replace(src, dst):
            self.assertEqual(Path(dst), self.path)
            self.assertEqual(json.loads(Path(src).read_text())['slots'][0]['name'], 'Test FM')
            replacements.append((src, dst))
            return original_replace(src, dst)
        with patch.object(slots_store.os, 'replace', side_effect=observed_replace):
            slot, version = self.store.update_slot(1, {'name': 'Test FM', 'brand_color': '#123ABC'})
        self.assertEqual(len(replacements), 1)
        self.assertEqual(version, 2)
        self.assertEqual(slot['name'], 'Test FM')
        self.assertEqual(slots_store.SlotsStore(self.path).snapshot()['slots'][0], slot)
        self.assertEqual(list(Path(self.tmp.name).glob('.stations-*')), [])

    def test_invalid_names_and_colors_preserve_store(self):
        before = self.store.snapshot()
        for fields in ({'name': ''}, {'name': 'x' * 29}, {'brand_color': 'red'},
                       {'accent_color': '#12345G'}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.store.update_slot(1, fields)
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual(json.loads(self.path.read_text()), before)

    def test_ssrf_urls_rejected_without_network(self):
        urls = ['file:///etc/passwd', 'http://127.0.0.1:8790',
                'http://169.254.169.254/', 'http://10.0.0.1/stream', 'pipe:0']
        before = self.store.snapshot()
        def numeric_only(host, port, **kwargs):
            return [(None, None, None, None, (host, port))]
        with patch.object(slots_store.socket, 'getaddrinfo', side_effect=numeric_only) as lookup:
            for url in urls:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    self.store.update_slot(1, {'stream_url': url})
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual(lookup.call_count, 3)

    def test_settings_persist_and_reject_out_of_bounds_db(self):
        station = self.store.slot(2)['id']
        settings, version = self.store.update_settings({
            'default_car_station': station, 'normalize_enabled': False,
            'normalize_target_db': -20.0})
        self.assertEqual(version, 2)
        self.assertEqual(settings, slots_store.SlotsStore(self.path).snapshot()['settings'])
        for invalid in (-31, -4, float('nan'), True):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                self.store.update_settings({'normalize_target_db': invalid})
        self.assertEqual(json.loads(self.path.read_text())['settings'], settings)
        self.assertEqual(self.store.snapshot()['version'], 2)

    def test_process_logo(self):
        if not slots_store.BC7_BIN.is_file():
            self.skipTest('BC7 encoder unavailable on this host')
        source = io.BytesIO()
        Image.new('RGBA', (80, 40), '#123456').save(source, format='PNG')
        version = self.store.process_logo(1, source.getvalue())
        self.assertEqual(version, 2)
        folder = self.path.parent / 'logos'
        sid = self.store.slot(1)['id']
        with Image.open(folder / f'{sid}.png') as logo:
            self.assertEqual(logo.format, 'PNG')
            self.assertEqual(logo.size, (256, 256))
            logo.verify()
        self.assertEqual((folder / f'{sid}.bc1').stat().st_size, 32768)
        self.assertEqual((folder / f'{sid}.bc7').stat().st_size, 65536)


class AudioTests(unittest.TestCase):
    def test_quiet_wave_boosts_without_clipping(self):
        data = sine(-28)
        norm = audio_norm.PcmNormalizer()
        for _ in range(400):
            result = norm.process(data)
        self.assertGreater(peak(result), peak(data))
        self.assertLessEqual(peak(result), 32767)
        self.assertAlmostEqual(rms_db(result), -16.0, delta=0.5)

    def test_loud_wave_soft_limited_without_wraparound(self):
        data = sine(-1)
        norm = audio_norm.PcmNormalizer()
        for _ in range(100):
            result = norm.process(data)
        samples = array('h', result)
        self.assertLess(peak(result), 32767)
        self.assertAlmostEqual(rms_db(result), -16.0, delta=0.7)
        self.assertLess(peak(result), 0.99 * 32768)
        self.assertGreater(max(samples), 0)
        self.assertLess(min(samples), 0)

    def test_noise_gate_and_disabled(self):
        quiet = sine(-60)
        self.assertEqual(audio_norm.PcmNormalizer().process(quiet), quiet)
        loud = sine(-1)
        self.assertEqual(audio_norm.PcmNormalizer().process(loud, enabled=False), loud)

    def test_one_second_performance(self):
        data = sine(-28)
        norm = audio_norm.PcmNormalizer()
        start = time.perf_counter()
        for _ in range(100):
            norm.process(data)
        self.assertLess(time.perf_counter() - start, 0.2)

    def test_quiet_fm_and_loud_master_converge(self):
        levels = []
        for input_db in (-28, -2):
            normalizer = audio_norm.PcmNormalizer(-16.0)
            for _ in range(400):
                output = normalizer.process(sine(input_db))
            levels.append(rms_db(output))
        self.assertLess(abs(levels[0] - levels[1]), 1.5)


class ProviderTests(unittest.TestCase):
    def test_playback_events(self):
        p = zero_api_provider.ZeroApiProvider()
        first, second = 'A' * 22, 'B' * 22
        playing = p.update_event({'PLAYER_EVENT': 'playing', 'TRACK_ID': first, 'NAME': 'First'})
        self.assertTrue(playing['playing'])
        self.assertEqual((playing['track_id'], playing['title']), (first, 'First'))
        paused = p.update_event({'event': 'paused'})
        self.assertFalse(paused['playing'])
        changed = p.update_event({'event': 'changed', 'track_id': second, 'title': 'Second'})
        self.assertTrue(changed['playing'])
        self.assertEqual((changed['track_id'], changed['title'], changed['position_ms']), (second, 'Second', 0))
        stopped = p.update_event({'event': 'stopped'})
        self.assertFalse(stopped['playing'])
        self.assertEqual(stopped['seq'], playing['seq'] + 3)

    def test_oembed_cache_and_timeout(self):
        p = zero_api_provider.ZeroApiProvider()
        response = io.BytesIO(b'{"thumbnail_url":"https://images.example/cover.jpg"}')
        with patch.object(zero_api_provider.urllib.request, 'urlopen', return_value=response) as fetch:
            self.assertEqual(p.resolve_cover_url('A' * 22), 'https://images.example/cover.jpg')
            self.assertEqual(p.resolve_cover_url('A' * 22), 'https://images.example/cover.jpg')
            fetch.assert_called_once()
        with patch.object(zero_api_provider.urllib.request, 'urlopen', side_effect=TimeoutError):
            self.assertEqual(p.resolve_cover_url('B' * 22), '')


class RadioTests(unittest.TestCase):
    def test_clean_field(self):
        result = br_radios.clean_field('  A|B\rC\n' + 'x' * 100)
        self.assertEqual(len(result), 60)
        self.assertNotIn('|', result)
        self.assertNotIn('\r', result)
        self.assertNotIn('\n', result)
        self.assertTrue(result.startswith('A/B C'))

    def test_icy_title_and_junk(self):
        class Beat:
            pass
        fm = br_radios.FMState(Beat, lambda *args: None)
        sid = 'metropolitana'
        fm.set_title(sid, 'Artist - Song')
        state = dict(fm.states[sid])
        self.assertEqual((state['artist'], state['title']), ('Artist', 'Song'))
        for junk in ('Stream', 'Audio', 'unknown', 'advertisement', '#song#'):
            with self.subTest(junk=junk):
                fm.set_title(sid, junk)
                self.assertEqual((fm.states[sid]['artist'], fm.states[sid]['title']), ('Artist', 'Song'))
                self.assertEqual(fm.states[sid]['seq'], state['seq'])

    def test_reload_stations_updates_instances(self):
        class Beat:
            pass
        fm = br_radios.FMState(Beat, lambda *args: None)
        original = [dict(s) for s in br_radios.STATIONS]
        replacement = [{'id': 'newfm', 'name': 'New FM', 'stream_urls': ['https://example.com/live']}]
        try:
            br_radios.reload_stations(replacement)
            self.assertEqual(br_radios.get_station('newfm')['name'], 'New FM')
            self.assertIn('newfm', fm.states)
            self.assertNotIn(original[0]['id'], fm.states)
            with self.assertRaises(ValueError):
                br_radios.reload_stations(replacement * 2)
            self.assertEqual(br_radios.get_station('newfm')['name'], 'New FM')
        finally:
            br_radios.reload_stations(original)


class PrewarmerTests(unittest.TestCase):
    def setUp(self):
        self.station = {'id': 'sample', 'stream_urls': ['https://example.com/live']}
        self.warmer = br_radios.FMPrewarmer([self.station], idle_timeout_sec=0.04)
        self.addCleanup(self.warmer.stop_all)

    def test_ring_bounded_and_instant_read(self):
        ring = br_radios._WarmRing(self.station)
        ring.write(b'\x01' * (br_radios.RING_BYTES + br_radios.PCM_CHUNK))
        self.assertEqual(len(ring.buffer), br_radios.RING_BYTES)
        self.warmer.rings['sample'] = ring
        start = time.perf_counter()
        stream = self.warmer.read_stream('sample', lambda: True)
        self.assertEqual(next(stream), b'\x01' * br_radios.PCM_CHUNK)
        self.assertLess(time.perf_counter() - start, 0.05)
        stream.close()

    def test_idle_shutdown_and_reload_cleanup(self):
        def fake_decode(ring):
            ring.stop.wait()
        with patch.object(self.warmer, '_decode', side_effect=fake_decode):
            self.warmer.touch_activity()
            old = self.warmer.rings['sample']
            self.warmer.reload_stations([{'id': 'sample', 'stream_urls': ['https://example.com/new']}])
            self.assertTrue(old.stop.is_set())
            self.assertIsNot(old, self.warmer.rings['sample'])
            self.warmer.reload_stations([])
            self.assertFalse(self.warmer.rings)
            self.warmer.reload_stations([self.station])
            self.warmer.touch_activity()
            deadline = time.monotonic() + 0.5
            while self.warmer.status()['active'] and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(self.warmer.status()['active'])


class SearchTests(unittest.TestCase):
    def test_search_filters_ssrf_and_uses_cache(self):
        bridge._SEARCH_CACHE.clear()
        stations = [
            {'name': 'Good', 'url_resolved': 'https://public.example/live', 'lastcheckok': 1,
             'country': 'Brazil', 'countrycode': 'BR', 'tags': 'pop', 'bitrate': 128,
             'codec': 'AAC', 'favicon': 'https://public.example/logo.png', 'votes': 3},
            {'name': 'Private', 'url_resolved': 'http://127.0.0.1/', 'lastcheckok': 1},
            {'name': 'Broken', 'url_resolved': 'https://public.example/broken', 'lastcheckok': 0},
        ]
        response = io.BytesIO(json.dumps(stations).encode())
        with patch.object(bridge.urllib.request, 'urlopen', return_value=response) as fetch, \
                patch.object(bridge, 'validate_url', side_effect=lambda url: url if 'public.example' in url else (_ for _ in ()).throw(ValueError('private'))):
            first = bridge.radio_search('pop', 'BR', 'pop', 25)
            second = bridge.radio_search('pop', 'BR', 'pop', 25)
        self.assertEqual(first, second)
        self.assertEqual([r['name'] for r in first['results']], ['Good'])
        fetch.assert_called_once()
        self.assertIn('timeout', fetch.call_args.kwargs)
        self.assertEqual(fetch.call_args.kwargs['timeout'], 6)

    def test_search_get_endpoint(self):
        handler = bridge.BridgeHandler.__new__(bridge.BridgeHandler)
        handler.path = '/api/radio/search?q=jazz&limit=2'
        handler.client_address = ('127.0.0.1', 0)
        handler.headers = {}
        sent = []
        handler._send_json = lambda obj, status=200: sent.append((obj, status))
        with patch.object(bridge, 'radio_search', return_value={'ok': True, 'results': []}) as search:
            handler.do_GET()
        search.assert_called_once_with('jazz', '', '', '2')
        self.assertEqual(sent, [({'ok': True, 'results': []}, 200)])

    def test_slot_put_fetches_favicon_and_converts_logo(self):
        handler = bridge.BridgeHandler.__new__(bridge.BridgeHandler)
        handler.path = '/api/radio/slots/1'
        handler.client_address = ('127.0.0.1', 0)
        handler.headers = {}
        handler._read_json_body = lambda: {'name': 'Jazz', 'favicon_url': 'https://public.example/icon.png'}
        sent = []
        handler._send_json = lambda obj, status=200: sent.append((obj, status))
        store = Mock()
        store.update_slot.return_value = ({'id': 'jazz', 'name': 'Jazz'}, 2)
        store.process_logo.return_value = 3
        with patch.object(bridge, 'SLOTS', store), patch.object(bridge, 'fetch_favicon', return_value=b'png'), \
                patch.object(bridge, 'sync_stations'):
            handler.do_PUT()
        store.update_slot.assert_called_once_with('1', {'name': 'Jazz'})
        store.process_logo.assert_called_once_with('1', b'png')
        self.assertEqual(sent[0][0]['version'], 3)

    def test_favicon_rejects_oversize(self):
        class Opener:
            def open(self, request, timeout):
                return io.BytesIO(b'x' * (2 * 1024 * 1024 + 1))
        with patch.object(bridge, 'validate_url', return_value='https://public.example/icon.png'), \
                patch.object(bridge.urllib.request, 'build_opener', return_value=Opener()):
            with self.assertRaisesRegex(ValueError, '2 MB'):
                bridge.fetch_favicon('https://public.example/icon.png')


class AssetTests(unittest.TestCase):
    def test_eight_official_logo_sets(self):
        ids = [s['id'] for s in json.loads((ROOT / 'stations.default.json').read_text())['slots']]
        self.assertEqual(len(ids), 8)
        for sid in ids:
            with self.subTest(station=sid):
                folder = ROOT / 'logos'
                self.assertEqual((folder / f'{sid}.bc7').stat().st_size, 65536)
                self.assertEqual((folder / f'{sid}.bc1').stat().st_size, 32768)
                with Image.open(folder / f'{sid}.png') as image:
                    self.assertEqual((image.format, image.size), ('PNG', (256, 256)))
                    image.verify()


if __name__ == '__main__':
    unittest.main()
