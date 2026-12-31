#!/usr/bin/env python3
"""Render eight 256 px FM wheel marks and PS5 swizzled BC7/BC1 icons."""

import struct
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from br_radios import LOGO_DIR, STATIONS

SWIZZLER = Path(__file__).resolve().parent.parent / "bin" / "bc7_icon"
SIZE = 256
SCALE = 4
FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
]
LABELS = {
    "metropolitana": ("METRO", "POLITANA"),
    "jovempan": ("JOVEM", "PAN"),
    "alphafm": ("ALPHA", "FM"),
    "radiorock89": ("89", "RÁDIO ROCK"),
    "mixfm": ("MIX", "FM"),
    "antena1": ("ANTENA", "1"),
    "bandfm": ("BAND", "FM"),
    "fmodia": ("FM", "O DIA"),
}


def rgb(hex_color):
    return tuple(bytes.fromhex(hex_color.lstrip("#")))


def font(size):
    for path in FONTS:
        if Path(path).exists():
            return ImageFont.truetype(path, round(size * SCALE))
    return ImageFont.load_default()


def fit_font(draw, text, max_width, size):
    while size > 10:
        face = font(size)
        if draw.textbbox((0, 0), text, font=face, stroke_width=0)[2] <= max_width * SCALE:
            return face
        size -= 1
    return font(size)


def center_text(draw, y, text, face, fill):
    box = draw.textbbox((0, 0), text, font=face)
    width = box[2] - box[0]
    draw.text(((SIZE * SCALE - width) // 2, y * SCALE - box[1]), text, font=face, fill=fill)


def render(station):
    brand = rgb(station["brand_color"])
    accent = rgb(station["accent_color"])
    im = Image.new("RGBA", (SIZE * SCALE, SIZE * SCALE), (18, 18, 18, 255))
    draw = ImageDraw.Draw(im)
    # Deep inset disc with a clean station-color outer ring.
    draw.ellipse((8*SCALE, 8*SCALE, 248*SCALE, 248*SCALE), fill=(*brand, 255))
    draw.ellipse((15*SCALE, 15*SCALE, 241*SCALE, 241*SCALE), fill=(12, 14, 19, 255))
    draw.rounded_rectangle((26*SCALE, 35*SCALE, 230*SCALE, 209*SCALE), radius=24*SCALE, fill=(*brand, 255))
    # Broad diagonal shine adds depth without sacrificing readability.
    shine = tuple(min(255, int(v * 1.13 + 16)) for v in brand)
    draw.polygon([(28*SCALE, 38*SCALE), (194*SCALE, 38*SCALE), (30*SCALE, 189*SCALE)], fill=(*shine, 255))
    draw.rounded_rectangle((32*SCALE, 47*SCALE, 224*SCALE, 193*SCALE), radius=19*SCALE, fill=(10, 12, 18, 255))
    # Signal-wave motif.
    for i in range(3):
        x = (93 + i*18) * SCALE
        h = (9 + (1 if i == 1 else 0)*8) * SCALE
        draw.rounded_rectangle((x, 58*SCALE-h//2, x+7*SCALE, 58*SCALE+h//2), radius=3*SCALE, fill=(*brand, 255))
    primary, secondary = LABELS[station["id"]]
    if station["id"] == "radiorock89":
        center_text(draw, 72, primary, fit_font(draw, primary, 170, 69), (255, 255, 255, 255))
        center_text(draw, 143, secondary, fit_font(draw, secondary, 173, 21), (*brand, 255))
    elif station["id"] == "antena1":
        center_text(draw, 79, primary, fit_font(draw, primary, 175, 32), (255, 255, 255, 255))
        center_text(draw, 108, secondary, fit_font(draw, secondary, 175, 64), (*brand, 255))
    else:
        center_text(draw, 86, primary, fit_font(draw, primary, 177, 42), (255, 255, 255, 255))
        center_text(draw, 132, secondary, fit_font(draw, secondary, 177, 34), (*brand, 255))
    # Frequency badge sits on the brand-color rim and remains readable in a small wheel.
    badge = station["freq"]
    draw.rounded_rectangle((64*SCALE, 195*SCALE, 192*SCALE, 226*SCALE), radius=13*SCALE, fill=(255, 255, 255, 255))
    center_text(draw, 201, badge, fit_font(draw, badge, 108, 16), (14, 20, 31, 255))
    return im.resize((SIZE, SIZE), Image.Resampling.LANCZOS)


def pack565(color):
    r, g, b = color
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def unpack565(value):
    r, g, b = (value >> 11) & 31, (value >> 5) & 63, value & 31
    return ((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2))


def encode_bc1_block(pixels):
    # Inset the RGB bounds to retain crisp antialiased edges in four-color BC1.
    low = [min(pixel[c] for pixel in pixels) for c in range(3)]
    high = [max(pixel[c] for pixel in pixels) for c in range(3)]
    inset = [(high[c] - low[c]) // 10 for c in range(3)]
    c0 = pack565(tuple(high[c] - inset[c] for c in range(3)))
    c1 = pack565(tuple(low[c] + inset[c] for c in range(3)))
    if c0 < c1:
        c0, c1 = c1, c0
    p0, p1 = unpack565(c0), unpack565(c1)
    palette = (p0, p1,
               tuple((2 * p0[c] + p1[c] + 1) // 3 for c in range(3)),
               tuple((p0[c] + 2 * p1[c] + 1) // 3 for c in range(3)))
    indices = 0
    if c0 != c1:
        for i, pixel in enumerate(pixels):
            choice = min(range(4), key=lambda j: sum((pixel[c] - palette[j][c]) ** 2 for c in range(3)))
            indices |= choice << (2 * i)
    return struct.pack("<HHI", c0, c1, indices)


def encode_bc1(image):
    if image.size != (SIZE, SIZE):
        raise ValueError("BC1 logo must be 256 x 256")
    # Precompose alpha against the wheel background before compressing.
    background = Image.new("RGBA", image.size, (18, 18, 18, 255))
    source = Image.alpha_composite(background, image.convert("RGBA")).convert("RGB")
    pixels = source.load()
    result = bytearray(32768)
    offsets = set()
    for by in range(64):
        for bx in range(64):
            lx, ly = bx % 32, by % 16
            b = ((lx & 1) | ((ly & 1) << 1) | (((ly >> 1) & 1) << 2)
                 | (((lx >> 1) & 1) << 3) | (((lx >> 2) & 1) << 4)
                 | (((ly >> 2) & 1) << 5) | (((lx >> 3) & 1) << 6)
                 | (((ly >> 3) & 1) << 7) | (((lx >> 4) & 1) << 8))
            tile = (by // 16) * 2 + (bx // 32)
            offset = tile * 4096 + b * 8
            if offset in offsets:
                raise RuntimeError("duplicate BC1 block offset")
            offsets.add(offset)
            block = [pixels[bx * 4 + x, by * 4 + y] for y in range(4) for x in range(4)]
            result[offset:offset + 8] = encode_bc1_block(block)
    if len(offsets) != 4096:
        raise RuntimeError("incomplete BC1 swizzle")
    return bytes(result)


def main():
    if not SWIZZLER.is_file():
        raise SystemExit(f"PS5 BC7 encoder missing: {SWIZZLER}")
    LOGO_DIR.mkdir(parents=True, exist_ok=True)
    for station in STATIONS:
        image = render(station)
        stem = station["id"]
        png_path = LOGO_DIR / f"{stem}.png"
        bc7_path = LOGO_DIR / f"{stem}.bc7"
        bc1_path = LOGO_DIR / f"{stem}.bc1"
        image.save(png_path, optimize=True)
        encoded = subprocess.run([str(SWIZZLER)], input=image.tobytes(), capture_output=True, timeout=20, check=True)
        if len(encoded.stdout) != 65536:
            raise RuntimeError(f"{stem}: BC7 length {len(encoded.stdout)} != 65536; {encoded.stderr[:200]!r}")
        bc7_path.write_bytes(encoded.stdout)
        bc1_path.write_bytes(encode_bc1(image))
        print(f"{stem}: PNG {png_path.stat().st_size} B, BC7 {bc7_path.stat().st_size} B, BC1 {bc1_path.stat().st_size} B")


if __name__ == "__main__":
    main()
