"""Persisted, validated radio wheel configuration and PS5 logo conversion."""
import io
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent
BC7_BIN = Path('/opt/gta6-spotify-radio/bc7_icon')
MAX_IMAGE = 4 * 1024 * 1024
_COLOR = re.compile(r'^#[0-9a-fA-F]{6}$')
_ID = re.compile(r'^[a-z0-9_-]{1,32}$')


def validate_url(url):
    if not isinstance(url, str) or len(url) > 512 or not url.startswith(('http://', 'https://')):
        raise ValueError('URL deve começar com http:// ou https:// e ter até 512 caracteres.')
    parts = urlsplit(url)
    host = parts.hostname
    if not host or parts.username or parts.password or any(c in url for c in '\r\n\x00'):
        raise ValueError('URL inválida.')
    try:
        addresses = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == 'https' else 80), type=socket.SOCK_STREAM)
    except (OSError, ValueError):
        raise ValueError('Não foi possível resolver o endereço da URL.') from None
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError('URL de rede local ou privada não é permitida.')
    return url


class SlotsStore:
    def __init__(self, path=None):
        self.path = Path(path) if path else ROOT / 'stations.json'
        self.lock = threading.RLock()
        if not self.path.exists():
            self.data = json.loads((ROOT / 'stations.default.json').read_text(encoding='utf-8'))
            self._save()
        else:
            self.data = json.loads(self.path.read_text(encoding='utf-8'))
        if len(self.data.get('slots', [])) != 8:
            raise ValueError('A configuração deve conter exatamente 8 slots.')

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.stations-', suffix='.json', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                json.dump(self.data, out, ensure_ascii=False, indent=2)
                out.write('\n')
                out.flush()
                os.fsync(out.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))

    def slot(self, number):
        try:
            number = int(number)
        except (TypeError, ValueError):
            raise ValueError('Slot deve ser um número de 1 a 8.') from None
        if number not in range(1, 9):
            raise ValueError('Slot deve ser um número de 1 a 8.')
        return self.data['slots'][number - 1]

    def update_slot(self, number, fields):
        if not isinstance(fields, dict):
            raise ValueError('Envie um objeto JSON com os campos do slot.')
        allowed = {'enabled', 'id', 'name', 'freq', 'city', 'genre', 'brand_color', 'accent_color', 'stream_url', 'fallback_url', 'stream_urls'}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError('Campo de slot desconhecido: ' + ', '.join(sorted(unknown)))
        with self.lock:
            old = self.slot(number)
            candidate = dict(old)
            for key, value in fields.items():
                if key == 'enabled':
                    if not isinstance(value, bool):
                        raise ValueError('enabled deve ser verdadeiro ou falso.')
                elif key == 'id':
                    if not isinstance(value, str) or not _ID.fullmatch(value):
                        raise ValueError('id deve conter 1 a 32 letras minúsculas, números, _ ou -.')
                    if any(s['id'] == value and s is not old for s in self.data['slots']):
                        raise ValueError('id já está em uso por outro slot.')
                elif key in ('name', 'freq', 'city', 'genre'):
                    limits = {'name': (1, 28), 'freq': (0, 16), 'city': (0, 16), 'genre': (0, 32)}
                    low, high = limits[key]
                    if not isinstance(value, str) or not low <= len(value) <= high or any(c in value for c in '|\r\n\x00'):
                        raise ValueError(f'{key} deve ter entre {low} e {high} caracteres, sem | ou quebra de linha.')
                elif key in ('brand_color', 'accent_color'):
                    if not isinstance(value, str) or not _COLOR.fullmatch(value):
                        raise ValueError(f'{key} deve ter formato #RRGGBB.')
                elif key in ('stream_url', 'fallback_url'):
                    if key == 'fallback_url' and value is None:
                        value = ''
                    if value != '' or key == 'stream_url':
                        validate_url(value)
                    urls = list(candidate.get('stream_urls', []))
                    while len(urls) < 2:
                        urls.append('')
                    urls[0 if key == 'stream_url' else 1] = value
                    candidate['stream_urls'] = [u for u in urls if u]
                    continue
                elif key == 'stream_urls':
                    if not isinstance(value, list) or not 1 <= len(value) <= 2:
                        raise ValueError('stream_urls deve ter uma ou duas URLs.')
                    for u in value:
                        validate_url(u)
                candidate[key] = value
            self.data['slots'][int(number) - 1] = candidate
            self.data['version'] += 1
            self._save()
            return dict(candidate), self.data['version']

    def update_settings(self, fields):
        if not isinstance(fields, dict) or set(fields) - {'default_car_station', 'normalize_enabled', 'normalize_target_db'}:
            raise ValueError('Configurações inválidas.')
        with self.lock:
            settings = dict(self.data['settings'])
            for key, value in fields.items():
                if key == 'default_car_station':
                    if value != 'spotify' and value not in [s['id'] for s in self.data['slots'] if s['enabled']]:
                        raise ValueError('Estação padrão deve ser spotify ou um slot FM ativado.')
                elif key == 'normalize_enabled':
                    if not isinstance(value, bool):
                        raise ValueError('normalize_enabled deve ser verdadeiro ou falso.')
                elif key == 'normalize_target_db':
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not -30 <= value <= -5:
                        raise ValueError('normalize_target_db deve estar entre -30 e -5 dB.')
                    value = max(-24.0, min(-6.0, float(value)))
                settings[key] = value
            self.data['settings'] = settings
            self.data['version'] += 1
            self._save()
            return dict(settings), self.data['version']

    def process_logo(self, slot_num, image_bytes):
        if not image_bytes or len(image_bytes) > MAX_IMAGE:
            raise ValueError('Imagem deve ter até 4 MB.')
        with self.lock:
            station = self.slot(slot_num)
            try:
                im = Image.open(io.BytesIO(image_bytes))
                if im.format not in ('PNG', 'JPEG', 'WEBP') or im.width * im.height > 20_000_000:
                    raise ValueError('Use PNG, JPEG ou WEBP com até 20 megapixels.')
                im.load()
                im = im.convert('RGBA')
            except (UnidentifiedImageError, OSError) as e:
                raise ValueError('Não foi possível abrir a imagem PNG, JPEG ou WEBP.') from e
            alpha = im.getchannel('A')
            opaque_square = im.width == im.height and alpha.getextrema() == (255, 255)
            if not opaque_square:
                box = alpha.getbbox()
                if not box:
                    raise ValueError('A imagem está totalmente transparente.')
                im = im.crop(box)
            side = 256 if opaque_square else 184
            im.thumbnail((side, side), Image.Resampling.LANCZOS)
            canvas = Image.new('RGBA', (256, 256), (0, 0, 0, 0))
            canvas.alpha_composite(im, ((256-im.width)//2, (256-im.height)//2))
            from generate_br_logos import encode_bc1
            png = io.BytesIO()
            canvas.save(png, format='PNG')
            try:
                bc7 = subprocess.run([str(BC7_BIN)], input=canvas.tobytes(), capture_output=True, timeout=20, check=True).stdout
            except (OSError, subprocess.SubprocessError) as e:
                raise ValueError('Falha ao converter logo para BC7.') from e
            bc1 = encode_bc1(canvas)
            if len(bc7) != 65536 or len(bc1) != 32768:
                raise ValueError('Conversão de logo retornou tamanho inválido.')
            folder = self.path.parent / 'logos'
            folder.mkdir(exist_ok=True)
            for ext, raw in (('png', png.getvalue()), ('bc7', bc7), ('bc1', bc1)):
                target = folder / f"{station['id']}.{ext}"
                fd, name = tempfile.mkstemp(prefix='.logo-', dir=folder)
                try:
                    with os.fdopen(fd, 'wb') as out:
                        out.write(raw)
                    os.replace(name, target)
                finally:
                    if os.path.exists(name):
                        os.unlink(name)
            self.data['version'] += 1
            self._save()
            return self.data['version']

    @staticmethod
    def test_stream(url):
        validate_url(url)
        started = time.monotonic()
        try:
            result = subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-rw_timeout', '6000000', '-t', '2', '-i', url, '-vn', '-ac', '2', '-ar', '48000', '-f', 's16le', 'pipe:1'], capture_output=True, timeout=8)
            return {'ok': result.returncode == 0 and bool(result.stdout), 'latency_ms': round((time.monotonic()-started)*1000), 'frames': len(result.stdout)//4, 'error': result.stderr.decode(errors='replace')[:300] if result.returncode else ''}
        except (OSError, subprocess.TimeoutExpired) as e:
            return {'ok': False, 'latency_ms': round((time.monotonic()-started)*1000), 'frames': 0, 'error': str(e)[:300]}
