#!/usr/bin/env python3
"""Spotify iFruit App renderer (renders 512x1024 / WxH Spotify Dark Mode UI -> PS5 BC7)."""
import io
from pathlib import Path
import os
import subprocess
import threading
import time
import urllib.request
from PIL import Image, ImageDraw, ImageFont

BC7_FRAME_BIN = str(Path(__file__).resolve().parent.parent / "bin" / "bc7_frame")
BC1_FRAME_BIN = str(Path(__file__).resolve().parent.parent / "bin" / "bc1_frame")
FONT_BOLD = "/usr/share/fonts/escritorio/Aptos-Bold.ttf"
FONT_REG = "/usr/share/fonts/escritorio/Aptos.ttf"


def _load_font(path, size):
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def _fmt_ms(ms):
    s = max(0, int((ms or 0) // 1000))
    return f"{s // 60}:{s % 60:02d}"


def _trunc(draw, text, font, max_w):
    text = (text or "").strip()
    if not text:
        return ""
    if draw.textlength(text, font=font) <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid] + "...", font=font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "..."


class SpotifyPhoneUI:
    def __init__(self, state):
        self.state = state
        self.lock = threading.Lock()
        self.tab = 0  # 0=Tocando, 1=Playlists, 2=Faixas
        self.now_row = 0  # 0=transport (0..3), 1=actions (0..2)
        self.now_col = 1  # default on Play/Pause
        self.pl_idx = 0
        self.pl_scroll = 0
        self.tr_idx = 0
        self.tr_scroll = 0
        self.tr_header = "Recentes"
        self.tr_ctx_uri = None
        self.playlists_cache = []
        self.tracks_cache = []
        self.cover_url = ""
        self.cover_img = None
        self.seq = 1
        self.toast = ""
        self.toast_until = 0.0
        self.last_bc7 = b""
        self.last_key = None
        self.f_hdr = _load_font(FONT_BOLD, 30)
        self.f_tab = _load_font(FONT_BOLD, 21)
        self.f_title = _load_font(FONT_BOLD, 30)
        self.f_sub = _load_font(FONT_REG, 22)
        self.f_btn = _load_font(FONT_BOLD, 22)
        self.f_row = _load_font(FONT_BOLD, 23)
        self.f_row_sub = _load_font(FONT_REG, 18)
        self.f_tiny = _load_font(FONT_REG, 17)

    def _set_toast(self, msg, secs=2.5):
        self.toast = msg
        self.toast_until = time.monotonic() + secs

    def _ensure_playlists(self):
        if not self.playlists_cache:
            try:
                self.playlists_cache = self.state.playlists() or []
            except Exception:
                self.playlists_cache = []

    def _ensure_tracks(self, pid=None, title="Recentes", ctx_uri=None):
        try:
            if pid:
                self.tracks_cache = self.state.playlist_tracks(pid) or []
                self.tr_header = title
                self.tr_ctx_uri = ctx_uri
            else:
                self.tracks_cache = self.state.recent_tracks() or []
                self.tr_header = "Tocadas Recentemente"
                self.tr_ctx_uri = None
            self.tr_idx = 0
            self.tr_scroll = 0
        except Exception:
            self.tracks_cache = []

    def _get_cover_img(self, url):
        if not url:
            return None
        if url == self.cover_url and self.cover_img is not None:
            return self.cover_img
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "GTA6-iFruit-Spotify/1.0"})
            with urllib.request.urlopen(req, timeout=4) as r:
                raw = r.read(2 * 1024 * 1024)
            im = Image.open(io.BytesIO(raw)).convert("RGBA")
            self.cover_url = url
            self.cover_img = im
            return im
        except Exception:
            return self.cover_img

    def handle_input(self, btn):
        """Process DualSense input; returns (seq, action_code)."""
        action = "none"
        with self.lock:
            btn = (btn or "").lower().strip()
            if btn == "open":
                self.tab = 0
                self.now_row = 0
                self.now_col = 1
                self.seq += 1
                threading.Thread(target=self._ensure_playlists, daemon=True).start()
                return self.seq, "none"
            if btn == "close":
                self.seq += 1
                return self.seq, "close"
            if btn == "l1":
                self.tab = (self.tab - 1) % 3
                if self.tab == 1:
                    self._ensure_playlists()
                elif self.tab == 2 and not self.tracks_cache:
                    self._ensure_tracks()
            elif btn == "r1":
                self.tab = (self.tab + 1) % 3
                if self.tab == 1:
                    self._ensure_playlists()
                elif self.tab == 2 and not self.tracks_cache:
                    self._ensure_tracks()
            elif self.tab == 0:
                if btn == "up":
                    self.now_row = max(0, self.now_row - 1)
                    self.now_col = min(self.now_col, 3 if self.now_row == 0 else 2)
                elif btn == "down":
                    self.now_row = min(1, self.now_row + 1)
                    self.now_col = min(self.now_col, 3 if self.now_row == 0 else 2)
                elif btn == "left":
                    self.now_col = max(0, self.now_col - 1)
                elif btn == "right":
                    lim = 3 if self.now_row == 0 else 2
                    self.now_col = min(lim, self.now_col + 1)
                elif btn == "b":
                    action = "close"
                elif btn == "a":
                    if self.now_row == 0:
                        if self.now_col == 0:
                            self.state.control("prev")
                            self._set_toast("Faixa anterior")
                        elif self.now_col == 1:
                            self.state.control("toggle")
                            self._set_toast("Play / Pause")
                        elif self.now_col == 2:
                            self.state.control("next")
                            self._set_toast("Proxima faixa")
                        elif self.now_col == 3:
                            self.state.control("shuffle")
                            self._set_toast("Aleatorio alternado")
                    else:
                        if self.now_col == 0:
                            action = "tune_on"
                            self._set_toast("Sintonizando no carro...")
                        elif self.now_col == 1:
                            action = "paredao"
                            self._set_toast("Paredao 150m alternado!")
                        elif self.now_col == 2:
                            action = "on_foot"
                            self._set_toast("Fone a Pe alternado!")
            elif self.tab == 1:
                self._ensure_playlists()
                n = len(self.playlists_cache)
                if btn == "up" and n > 0:
                    self.pl_idx = (self.pl_idx - 1) % n
                elif btn == "down" and n > 0:
                    self.pl_idx = (self.pl_idx + 1) % n
                elif btn == "right" and n > 0:
                    pl = self.playlists_cache[self.pl_idx]
                    if not (pl.get("pinned") or str(pl.get("id", "")).startswith("pin:")):
                        self._ensure_tracks(pl.get("id"), pl.get("name", "Playlist"), pl.get("uri"))
                        self.tab = 2
                elif btn == "a" and n > 0:
                    pl = self.playlists_cache[self.pl_idx]
                    uri = pl.get("uri", "")
                    if uri == "liked":
                        tracks = self.state.playlist_tracks("liked") or []
                        uris = [t["uri"] for t in tracks if t.get("uri")]
                        self.state.play_media({"uris": uris[:50]})
                    elif uri.startswith("spotify:track:"):
                        self.state.play_media({"uris": [uri]})
                    else:
                        self.state.play_media({"context_uri": uri})
                    action = "tune_on"
                    self._set_toast("Tocando: " + (pl.get("name") or "")[:24])
                    self.tab = 0
                elif btn == "b":
                    self.tab = 0
            elif self.tab == 2:
                n = len(self.tracks_cache)
                if btn == "up" and n > 0:
                    self.tr_idx = (self.tr_idx - 1) % n
                elif btn == "down" and n > 0:
                    self.tr_idx = (self.tr_idx + 1) % n
                elif btn == "a" and n > 0:
                    tr = self.tracks_cache[self.tr_idx]
                    if self.tr_ctx_uri and self.tr_ctx_uri != "liked":
                        self.state.play_media({"context_uri": self.tr_ctx_uri, "offset_uri": tr.get("uri")})
                    else:
                        self.state.play_media({"uris": [tr.get("uri")]})
                    action = "tune_on"
                    self._set_toast("Tocando: " + (tr.get("title") or "")[:24])
                    self.tab = 0
                elif btn in ("b", "left"):
                    self.tab = 1

            self.seq += 1
            return self.seq, action

    def render_rgba(self, W=512, H=1024):
        st = self.state.status_dict()
        # Always design at logical 512x1024 and resize cleanly if target texture differs
        LW, LH = 512, 1024
        img = Image.new("RGBA", (LW, LH), (14, 15, 18, 255))
        d = ImageDraw.Draw(img)

        # Subtle Spotify green top ambient glow
        for y in range(0, 180, 4):
            a = int(38 * (1.0 - y / 180.0))
            d.rectangle([0, y, LW, y + 4], fill=(18, 36 + a, 24 + a // 2, 255))

        # Status bar (safe notch padding at top of iFruit glass)
        d.ellipse([24, 34, 52, 62], fill=(29, 185, 84, 255))
        d.text((62, 31), "Spotify", font=self.f_hdr, fill=(255, 255, 255, 255))
        bpm = int(round(st.get("bpm") or 0))
        badge_txt = f"{bpm} BPM" if bpm >= 50 else ("AO VIVO" if st.get("playing") else "PAUSADO")
        bw = int(d.textlength(badge_txt, font=self.f_tiny)) + 22
        bcol = (29, 185, 84, 255) if st.get("playing") else (52, 56, 66, 255)
        d.rounded_rectangle([LW - 24 - bw, 32, LW - 24, 62], radius=14, fill=bcol)
        d.text((LW - 24 - bw + 11, 37), badge_txt, font=self.f_tiny, fill=(10, 12, 14, 255) if st.get("playing") else (220, 224, 230, 255))

        # Tab pills (Tocando | Playlists | Faixas)
        tabs = ["Tocando", "Playlists", "Faixas"]
        tw = (LW - 48 - 16) // 3
        for i, label in enumerate(tabs):
            x0 = 24 + i * (tw + 8)
            x1 = x0 + tw
            active = (self.tab == i)
            bg = (29, 185, 84, 255) if active else (32, 35, 42, 255)
            fg = (10, 12, 14, 255) if active else (195, 200, 210, 255)
            d.rounded_rectangle([x0, 82, x1, 124], radius=18, fill=bg)
            lw = d.textlength(label, font=self.f_tab)
            d.text((x0 + (tw - lw) / 2, 91), label, font=self.f_tab, fill=fg)

        if self.tab == 0:
            # Big Album Cover
            cs = 328
            cx0 = (LW - cs) // 2
            cy0 = 152
            cov = self._get_cover_img(st.get("cover"))
            d.rounded_rectangle([cx0 - 4, cy0 - 4, cx0 + cs + 4, cy0 + cs + 4], radius=24, fill=(38, 42, 50, 255))
            if cov is not None:
                c_res = cov.resize((cs, cs), Image.Resampling.BILINEAR)
                img.paste(c_res, (cx0, cy0))
            else:
                d.rounded_rectangle([cx0, cy0, cx0 + cs, cy0 + cs], radius=20, fill=(24, 58, 36, 255))
                d.text((cx0 + 96, cy0 + 146), "SPOTIFY", font=self.f_hdr, fill=(29, 185, 84, 255))

            # Track title & artist
            title = _trunc(d, st.get("title") or "Escolha uma playlist", self.f_title, LW - 56)
            artist = _trunc(d, st.get("artist") or "GTA VI Radio conectado", self.f_sub, LW - 56)
            d.text((28, 506), title, font=self.f_title, fill=(255, 255, 255, 255))
            d.text((28, 546), artist, font=self.f_sub, fill=(170, 178, 190, 255))

            # Progress bar
            dur = max(1, int(st.get("duration_ms") or 0))
            prog = min(dur, max(0, int(st.get("progress_ms") or 0)))
            pct = prog / dur if st.get("duration_ms") else 0.0
            px0, px1, py = 28, LW - 28, 594
            d.rounded_rectangle([px0, py, px1, py + 10], radius=5, fill=(52, 56, 66, 255))
            if pct > 0.01:
                d.rounded_rectangle([px0, py, px0 + max(10, int((px1 - px0) * pct)), py + 10], radius=5, fill=(29, 185, 84, 255))
            d.text((px0, py + 16), _fmt_ms(prog), font=self.f_tiny, fill=(150, 158, 170, 255))
            tot_s = _fmt_ms(st.get("duration_ms") or 0)
            d.text((px1 - d.textlength(tot_s, font=self.f_tiny), py + 16), tot_s, font=self.f_tiny, fill=(150, 158, 170, 255))

            # Row 0: Transport buttons
            t_labels = ["<<", "PAUSAR" if st.get("playing") else "TOCAR", ">>", "ALEAT"]
            bw0 = (LW - 56 - 24) // 4
            for i, lab in enumerate(t_labels):
                bx0 = 28 + i * (bw0 + 8)
                bx1 = bx0 + bw0
                sel = (self.now_row == 0 and self.now_col == i)
                if sel:
                    bg, fg, bd = (29, 185, 84, 255), (10, 12, 14, 255), (255, 255, 255, 255)
                elif i == 3 and st.get("shuffle"):
                    bg, fg, bd = (24, 92, 48, 255), (140, 255, 175, 255), (29, 185, 84, 255)
                else:
                    bg, fg, bd = (34, 38, 46, 255), (235, 240, 245, 255), (60, 66, 78, 255)
                d.rounded_rectangle([bx0, 654, bx1, 728], radius=18, fill=bg, outline=bd, width=3 if sel else 1)
                lw = d.textlength(lab, font=self.f_btn)
                d.text((bx0 + (bw0 - lw) / 2, 678), lab, font=self.f_btn, fill=fg)

            # Row 1: Car Radio Quick Actions
            a_labels = ["Sintonizar", "Paredao 150m", "Fone a Pe"]
            bw1 = (LW - 56 - 16) // 3
            for i, lab in enumerate(a_labels):
                bx0 = 28 + i * (bw1 + 8)
                bx1 = bx0 + bw1
                sel = (self.now_row == 1 and self.now_col == i)
                bg = (29, 185, 84, 255) if sel else (28, 32, 40, 255)
                fg = (10, 12, 14, 255) if sel else (215, 222, 232, 255)
                d.rounded_rectangle([bx0, 754, bx1, 822], radius=16, fill=bg, outline=(255, 255, 255, 255) if sel else (52, 58, 70, 255), width=3 if sel else 1)
                lw = d.textlength(lab, font=self.f_tiny)
                d.text((bx0 + (bw1 - lw) / 2, 778), lab, font=self.f_tiny, fill=fg)

            # Status strip
            eng = int(st.get("energy") or 0)
            eng_s = "Danca Alta" if eng >= 2 else ("Ritmo Ativo" if eng == 1 else "Aguardando som")
            roda_s = "Sintonizado" if st.get("ps5_tuned") else "Fora"
            st_line = f"Roda: {roda_s}  |  {eng_s}"
            d.rounded_rectangle([28, 846, LW - 28, 892], radius=12, fill=(24, 27, 34, 255))
            lw = d.textlength(st_line, font=self.f_tiny)
            d.text(((LW - lw) / 2, 859), st_line, font=self.f_tiny, fill=(165, 175, 190, 255))

        elif self.tab == 1:
            self._ensure_playlists()
            items = self.playlists_cache
            vis = 8
            if self.pl_idx < self.pl_scroll:
                self.pl_scroll = self.pl_idx
            elif self.pl_idx >= self.pl_scroll + vis:
                self.pl_scroll = self.pl_idx - vis + 1
            hdr = f"Suas Playlists ({len(items)})"
            d.text((28, 142), hdr, font=self.f_sub, fill=(170, 180, 195, 255))
            y = 180
            for idx in range(self.pl_scroll, min(len(items), self.pl_scroll + vis)):
                pl = items[idx]
                sel = (idx == self.pl_idx)
                bg = (29, 185, 84, 255) if sel else (26, 29, 36, 255)
                fg = (10, 12, 14, 255) if sel else (240, 244, 248, 255)
                sub_fg = (18, 42, 24, 255) if sel else (145, 155, 170, 255)
                d.rounded_rectangle([24, y, LW - 24, y + 82], radius=14, fill=bg)
                prefix = "[FIX] " if pl.get("pinned") else ("[*] " if pl.get("id") == "liked" else "")
                nm = _trunc(d, prefix + (pl.get("name") or "Playlist"), self.f_row, LW - 84)
                cnt = int(pl.get("tracks") or 0)
                sub = f"{cnt} faixas  |  X Tocar   > Ver faixas" if sel else (f"{cnt} faixas" if cnt > 0 else "Playlist Spotify")
                d.text((40, y + 12), nm, font=self.f_row, fill=fg)
                d.text((40, y + 46), sub, font=self.f_row_sub, fill=sub_fg)
                y += 90

        else:
            items = self.tracks_cache
            vis = 8
            if self.tr_idx < self.tr_scroll:
                self.tr_scroll = self.tr_idx
            elif self.tr_idx >= self.tr_scroll + vis:
                self.tr_scroll = self.tr_idx - vis + 1
            hdr = _trunc(d, f"{self.tr_header} ({len(items)})", self.f_sub, LW - 56)
            d.text((28, 142), hdr, font=self.f_sub, fill=(29, 185, 84, 255))
            y = 180
            for idx in range(self.tr_scroll, min(len(items), self.tr_scroll + vis)):
                tr = items[idx]
                sel = (idx == self.tr_idx)
                bg = (29, 185, 84, 255) if sel else (26, 29, 36, 255)
                fg = (10, 12, 14, 255) if sel else (240, 244, 248, 255)
                sub_fg = (18, 42, 24, 255) if sel else (145, 155, 170, 255)
                d.rounded_rectangle([24, y, LW - 24, y + 82], radius=14, fill=bg)
                nm = _trunc(d, tr.get("title") or "Faixa", self.f_row, LW - 84)
                sub = _trunc(d, (tr.get("artist") or "") + "  " + _fmt_ms(tr.get("duration_ms") or 0), self.f_row_sub, LW - 84)
                d.text((40, y + 12), nm, font=self.f_row, fill=fg)
                d.text((40, y + 46), sub, font=self.f_row_sub, fill=sub_fg)
                y += 90

        # Toast notification
        if self.toast and time.monotonic() < self.toast_until:
            d.rounded_rectangle([36, LH - 114, LW - 36, LH - 72], radius=14, fill=(29, 185, 84, 255))
            tw_t = d.textlength(self.toast, font=self.f_tiny)
            d.text(((LW - tw_t) / 2, LH - 103), self.toast, font=self.f_tiny, fill=(10, 12, 14, 255))

        # Bottom DualSense control bar
        d.rectangle([0, LH - 58, LW, LH], fill=(10, 11, 14, 255))
        hint = "D-Pad Mover  |  X Ok  |  L1/R1 Abas  |  O Sair"
        hw = d.textlength(hint, font=self.f_tiny)
        d.text(((LW - hw) / 2, LH - 40), hint, font=self.f_tiny, fill=(145, 152, 165, 255))

        if (W, H) != (LW, LH):
            img = img.resize((W, H), Image.Resampling.BILINEAR)
        return img.tobytes()

    def get_bc7(self, W=512, H=1024):
        st = self.state.status_dict()
        # Cache key: re-encode when UI seq changes, track changes, play state changes, or every ~2s for progress bar
        key = (
            self.seq, W, H, self.tab,
            st.get("title"), st.get("playing"), int((st.get("progress_ms") or 0) // 3000),
            int(round(st.get("bpm") or 0)), st.get("ps5_tuned"),
            self.toast if time.monotonic() < self.toast_until else "",
        )
        with self.lock:
            if self.last_key == key and len(self.last_bc7) == W * H:
                return self.last_bc7, self.seq
        if W == 512 and H == 512:
            rgba = self.render_rgba(512, 1024)
            bc7 = subprocess.check_output([BC1_FRAME_BIN, "512", "1024"], input=rgba, timeout=5)
        else:
            rgba = self.render_rgba(W, H)
            bc7 = subprocess.check_output([BC7_FRAME_BIN, str(W), str(H)], input=rgba, timeout=5)
        with self.lock:
            self.last_key = key
            self.last_bc7 = bc7
            return bc7, self.seq
