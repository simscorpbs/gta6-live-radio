"""Offline checks for the curated one-click radio catalog."""

import ipaddress
import json
from pathlib import Path
import re
import sys
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import br_radios
import bridge

EXPECTED_GENRES = {
    "Brasil Pop & Hits", "Rock & Indie", "Synthwave & Vaporwave",
    "Eletrônica & House", "Trap & Hip-Hop", "Forró & Sertanejo",
    "Lo-Fi & Chill", "Notícias & Talk",
}


class CatalogTests(unittest.TestCase):
    def test_catalog_content(self):
        stations = json.loads((ROOT / "curated_catalog.json").read_text(encoding="utf-8"))["stations"]
        self.assertGreaterEqual(len(stations), 30)
        self.assertLessEqual(len(stations), 45)
        self.assertEqual(len({s["id"] for s in stations}), len(stations))
        self.assertEqual({s["genre"] for s in stations}, EXPECTED_GENRES)
        for station in stations:
            with self.subTest(station=station["id"]):
                self.assertTrue(re.fullmatch(r"[a-z0-9_-]+", station["id"]))
                self.assertTrue(station["name"] and station["freq"] and station["country"])
                self.assertIsInstance(station["tags"], list)
                self.assertTrue(all(isinstance(tag, str) and tag for tag in station["tags"]))
                for key in ("stream_url", "fallback_url", "logo_url"):
                    url = station[key]
                    if key != "stream_url" and not url:
                        continue
                    parsed = urlsplit(url)
                    self.assertIn(parsed.scheme, ("http", "https"))
                    self.assertTrue(parsed.hostname)
                    self.assertIsNone(parsed.username)
                    self.assertIsNone(parsed.password)
                    try:
                        address = ipaddress.ip_address(parsed.hostname)
                    except ValueError:
                        pass
                    else:
                        self.assertTrue(address.is_global)
                    self.assertNotRegex(url.lower(), r"(?:token|api[_-]?key|secret|password|auth)=")

    def test_endpoint_filters(self):
        handler = bridge.BridgeHandler.__new__(bridge.BridgeHandler)
        handler.client_address = ("127.0.0.1", 0)
        handler.headers = {}
        sent = []
        handler._send_json = lambda obj, status=200: sent.append((obj, status))
        for path in ("/api/radio/catalog", "/api/radio/catalog?genre=Rock+%26+Indie",
                     "/api/radio/catalog?country=BR", "/api/radio/catalog?q=KEXP"):
            handler.path = path
            handler.do_GET()
        self.assertEqual([status for _, status in sent], [200] * 4)
        full, rock, brazil, searched = [obj for obj, _ in sent]
        self.assertTrue(full["ok"])
        self.assertEqual(full["count"], len(full["stations"]))
        self.assertEqual(set(full["genres"]), EXPECTED_GENRES)
        self.assertTrue(rock["count"] and all(s["genre"] == "Rock & Indie" for s in rock["stations"]))
        self.assertTrue(brazil["count"] and all(s["country"] == "BR" for s in brazil["stations"]))
        self.assertEqual([s["name"] for s in searched["stations"]], ["KEXP 90.3"])

    def test_hls_decoder_options(self):
        hls = br_radios._decode_command("https://radio.example/hls/live.m3u8")
        self.assertEqual(hls[hls.index("-protocol_whitelist") + 1], "file,http,https,tcp,tls,crypto")
        self.assertEqual(hls[hls.index("-af") + 1], br_radios.FM_AUDIO_FILTER)
        self.assertNotIn("-headers", hls)
        self.assertNotIn("-protocol_whitelist", br_radios._decode_command("https://radio.example/live.mp3"))


if __name__ == "__main__":
    unittest.main()
