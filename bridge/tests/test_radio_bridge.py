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
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import audio_norm
import br_radios
import slots_store
import zero_api_provider


def sine(db, frames=480):
    peak = 32767 * 10 ** (db / 20)
    return array('h', (round(peak * math.sin(2 * math.pi * 1000 * i / 48000))
                       for i in range(frames) for _ in range(2))).tobytes()


def peak(data):
    return max(abs(sample) for sample in array('h', data))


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

    def test_loud_wave_soft_limited_without_wraparound(self):
        data = sine(-1)
        norm = audio_norm.PcmNormalizer()
        for _ in range(100):
            result = norm.process(data)
        samples = array('h', result)
        self.assertLess(peak(result), 32767)
        self.assertGreater(peak(result), 10000)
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
