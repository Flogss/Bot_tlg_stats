"""Génération de l'image de la cagnotte (podium + classement)."""

from __future__ import annotations

import ctypes
import ctypes.util
import gc
import io
import os
import sys
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFilter, ImageFont

WIDTH = 1080
SS = 3  # facteur de supersampling pour des cercles bien lisses

GOLD = (255, 204, 77)
SILVER = (205, 214, 230)
BRONZE = (222, 148, 92)
WHITE = (255, 255, 255)
MUTED = (168, 160, 200)
MEDAL_COLORS = [GOLD, SILVER, BRONZE]

# Direction artistique par groupe : fond (haut, bas), halos (x, y, rayon, couleur, alpha),
# accent (avatars sans photo, anneaux du classement), barres, texte secondaire.
# Les positions de halo "x" négatives partent du bord droit, "y" None = sous l'en-tête.
THEMES = {
    "violet": {
        "bg": ((30, 16, 64), (10, 10, 28)),
        "glows": [(160, 120, 260, (140, 82, 255), 120), (-120, 420, 280, (255, 90, 170), 70),
                  (540, None, 320, (255, 200, 80), 45)],
        "accent": (124, 92, 255), "bar": (150, 110, 255), "muted": MUTED,
    },
    "luxe": {
        "bg": ((26, 21, 12), (3, 3, 3)),
        "glows": [(160, 110, 260, (214, 168, 70), 70), (-120, 420, 280, (150, 110, 40), 45),
                  (540, None, 320, (255, 204, 77), 40)],
        "accent": (176, 134, 48), "bar": (222, 178, 76), "muted": (200, 182, 140),
    },
}

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
# Police principale puis polices de secours, testées caractère par caractère
# (petites capitales ꜰᴇᴜʀ, lettres mathématiques 𝘃𝟮 𝗯𝗶𝗼, emojis…).
FALLBACK_FONTS = ["DejaVuSans-Bold.ttf", "NotoSansMath-Regular.ttf", "NotoEmoji.ttf"]
PRIMARY_FONTS = {"bold": "Montserrat-Bold.ttf", "black": "Montserrat-Black.ttf"}
# Caractères invisibles (sélecteurs de variante, ZWJ…) qu'on ignore s'ils n'ont pas de glyphe
_INVISIBLE = {"Mn", "Me", "Cf"}


@lru_cache(maxsize=None)
def _cmap(filename: str) -> frozenset[int]:
    return frozenset(TTFont(os.path.join(FONT_DIR, filename), lazy=True).getBestCmap())


# (borne : chaque taille de chaque police est un objet FreeType en memoire ;
# les tailles varient avec la longueur des pseudos)
@lru_cache(maxsize=40)
def _truetype(filename: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(os.path.join(FONT_DIR, filename), size)


class RichFont:
    """Police avec repli automatique par caractère."""

    def __init__(self, size: int, weight: str = "bold"):
        self.size = size
        self.files = [PRIMARY_FONTS[weight]] + FALLBACK_FONTS

    def runs(self, text: str) -> list[tuple[str, ImageFont.FreeTypeFont]]:
        runs: list[tuple[str, ImageFont.FreeTypeFont]] = []
        for ch in text:
            filename = next((f for f in self.files if ord(ch) in _cmap(f)), None)
            if filename is None:
                if unicodedata.category(ch) in _INVISIBLE:
                    continue
                filename = self.files[1]  # glyphe manquant : DejaVu affiche un carré propre
            font = _truetype(filename, self.size)
            if runs and runs[-1][1] is font:
                runs[-1] = (runs[-1][0] + ch, font)
            else:
                runs.append((ch, font))
        return runs

    @property
    def primary(self) -> ImageFont.FreeTypeFont:
        return _truetype(self.files[0], self.size)


def _font(size: int, weight: str = "bold") -> RichFont:
    return RichFont(size, weight)


def _width(text: str, font: RichFont) -> float:
    return sum(f.getlength(t) for t, f in font.runs(text))


def _text(draw: ImageDraw.ImageDraw, xy, text: str, font: RichFont, fill, anchor: str = "la") -> None:
    """Dessine du texte multi-polices ; anchor = (l|m|r)(m) comme Pillow."""
    x, y = xy
    w = _width(text, font)
    if anchor[0] == "m":
        x -= w / 2
    elif anchor[0] == "r":
        x -= w
    # ligne de base commune calée sur la police principale pour un centrage vertical stable
    top, bottom = font.primary.getbbox("Hg", anchor="ls")[1::2]
    baseline = y - (top + bottom) / 2 if anchor[1] == "m" else y
    for t, f in font.runs(text):
        draw.text((x, baseline), t, font=f, fill=fill, anchor="ls")
        x += f.getlength(t)


@dataclass
class Entry:
    name: str
    amount: float
    avatar: bytes | None = None


def format_eur(amount: float) -> str:
    txt = f"{amount:,.2f}".replace(",", " ").replace(".", ",")
    if txt.endswith(",00"):
        txt = txt[:-3]
    return f"{txt} €"


def _fit(draw: ImageDraw.ImageDraw, text: str, font: RichFont, max_w: int) -> str:
    if _width(text, font) <= max_w:
        return text
    while text and _width(text + "…", font) > max_w:
        text = text[:-1]
    return text + "…"


def _gradient(w: int, h: int, top: tuple, bottom: tuple) -> Image.Image:
    base = Image.new("RGB", (1, 256))
    for y in range(256):
        t = y / 255
        base.putpixel((0, y), tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)))
    return base.resize((w, h), Image.BICUBIC)


_K_GLOW = 4


@lru_cache(maxsize=32)
def _glow_flou(radius: int, color: tuple, alpha: int) -> Image.Image:
    # le flou est calculé en basse résolution puis agrandi : visuellement identique, bien plus rapide
    k = _K_GLOW
    pad = radius // k
    r = radius // k
    n = 2 * (r + 2 * pad)
    layer = Image.new("RGBA", (n, n), color + (0,))
    ImageDraw.Draw(layer).ellipse((2 * pad, 2 * pad, 2 * pad + 2 * r, 2 * pad + 2 * r), fill=color + (alpha,))
    return layer.filter(ImageFilter.GaussianBlur(max(1, r // 2)))


def _glow_sprite(radius: int, color: tuple, alpha: int) -> Image.Image:
    # Seul le petit calque flou est garde en memoire (quelques centaines de Ko) ;
    # l'agrandi (jusqu'a 15 Mo pour le grand halo du fond) est refait a chaque
    # fois : avant, une soixantaine pouvaient rester en memoire pour toujours.
    petit = _glow_flou(radius, color, alpha)
    return petit.resize((petit.width * _K_GLOW, petit.height * _K_GLOW), Image.BILINEAR)


def _glow(img: Image.Image, center: tuple[int, int], radius: int, color: tuple, alpha: int) -> None:
    sprite = _glow_sprite(radius, color, alpha)
    x, y = center
    img.paste(sprite, (x - sprite.width // 2, y - sprite.height // 2), sprite)


def _initials_avatar(name: str, size: int, color: tuple) -> Image.Image:
    img = _gradient(size, size, color, tuple(max(0, c - 90) for c in color)).convert("RGBA")
    d = ImageDraw.Draw(img, "RGBA")
    letters = "".join(next((c for c in p if c.isalnum()), "") for p in name.split()[:2]).upper() or "?"
    f = _font(int(size * 0.4))
    _text(d, (size / 2, size / 2), letters, font=f, fill=WHITE, anchor="mm")
    return img


def _circle_avatar(entry: Entry, size: int, ring: tuple, ring_w: int, fond: tuple = (124, 92, 255)) -> Image.Image:
    """Avatar rond avec anneau coloré, anti-aliasé."""
    big = size * SS
    src = None
    if entry.avatar:
        try:
            src = Image.open(io.BytesIO(entry.avatar)).convert("RGBA")
        except Exception:
            src = None
    if src is None:
        src = _initials_avatar(entry.name, big, fond)
    # recadrage carré centré
    s = min(src.size)
    left, top = (src.width - s) // 2, (src.height - s) // 2
    src = src.crop((left, top, left + s, top + s)).resize((big, big), Image.LANCZOS)

    out = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    ring_mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(ring_mask).ellipse((0, 0, big - 1, big - 1), fill=255)
    out.paste(Image.new("RGBA", (big, big), ring + (255,)), (0, 0), ring_mask)

    inset = ring_w * SS
    inner = big - 2 * inset
    photo = src.resize((inner, inner), Image.LANCZOS)
    mask = Image.new("L", (inner, inner), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, inner - 1, inner - 1), fill=255)
    out.paste(photo, (inset, inset), mask)
    return out.resize((size, size), Image.LANCZOS)


def _shadow(img: Image.Image, box: tuple, radius: int, blur: int = 18, alpha: int = 110) -> None:
    pad = blur * 3
    x0, y0, x1, y1 = (int(v) for v in box)
    layer = Image.new("RGBA", (x1 - x0 + 2 * pad, y1 - y0 + 2 * pad), (0, 0, 0, 0))
    ImageDraw.Draw(layer).rounded_rectangle((pad, pad, pad + x1 - x0, pad + y1 - y0), radius=radius, fill=(0, 0, 0, alpha))
    layer = layer.filter(ImageFilter.GaussianBlur(blur))
    img.paste(layer, (x0 - pad, y0 - pad), layer)


def _crown(draw: ImageDraw.ImageDraw, cx: int, bottom: int, w: int) -> None:
    h = int(w * 0.62)
    x0, x1 = cx - w // 2, cx + w // 2
    top = bottom - h
    pts = [
        (x0, bottom), (x0, top + h * 0.28), (x0 + w * 0.25, top + h * 0.62),
        (cx, top), (x1 - w * 0.25, top + h * 0.62), (x1, top + h * 0.28), (x1, bottom),
    ]
    draw.polygon(pts, fill=GOLD)
    r = max(3, w // 14)
    for px, py in [(x0, top + h * 0.28), (cx, top), (x1, top + h * 0.28)]:
        draw.ellipse((px - r, py - r, px + r, py + r), fill=GOLD)
    draw.rectangle((x0, bottom - h * 0.16, x1, bottom), fill=(232, 170, 40))


# (le fond pleine taille, ~3 à 6 Mo : les deux derniers seulement, au lieu de 16)
@lru_cache(maxsize=2)
def _background(height: int, header_h: int, theme: str = "violet") -> Image.Image:
    t = THEMES[theme]
    img = _gradient(WIDTH, height, *t["bg"])
    for x, y, radius, color, alpha in t["glows"]:
        _glow(img, (WIDTH + x if x < 0 else x, header_h + 200 if y is None else y), radius, color, alpha)
    return img


def warmup() -> None:
    """Précharge polices et fonds pour que la première image soit rapide."""
    for n in (0, 1, 3, 10):
        render([Entry(f"x{i}", 1) for i in range(n)], n)
    rend_memoire()


# --- Rendre au système la mémoire des images ---------------------------------
# Une image se dessine dans un fil à part (asyncio.to_thread) : sous Linux, la
# mémoire libérée y reste réservée par l'allocateur (une zone par fil), et le
# processus ne redescend jamais. On limite les zones à deux et on rend la
# mémoire libre après chaque image. Sans effet hors Linux.
_libc = None
if sys.platform.startswith("linux"):
    try:
        _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
        _libc.mallopt(-8, 2)  # M_ARENA_MAX = 2
    except Exception:
        _libc = None


def rend_memoire() -> None:
    gc.collect()
    if _libc is not None:
        try:
            _libc.malloc_trim(0)
        except Exception:
            pass


def render(entries: list[Entry], total: float, title: str = "CAGNOTTE", theme: str = "violet") -> bytes:
    t = THEMES[theme]
    muted = t["muted"]
    entries = sorted(entries, key=lambda e: e.amount, reverse=True)
    podium = entries[:3]
    rest = entries[3:10]

    header_h = 360
    podium_h = 620 if podium else 160
    row_h = 104
    rest_h = (len(rest) * row_h + 40) if rest else 0
    footer_h = 90
    height = header_h + podium_h + rest_h + footer_h

    img = _background(height, header_h, theme).copy()
    d = ImageDraw.Draw(img, "RGBA")

    # --- En-tête ---
    f_title = _font(44)
    spaced = "  ".join(title.upper())
    _text(d, (WIDTH / 2, 88), spaced, font=f_title, fill=muted, anchor="mm")
    f_total = _font(132, "black")
    total_txt = format_eur(total)
    while _width(total_txt, f_total) > WIDTH - 120 and f_total.size > 60:
        f_total = _font(f_total.size - 6, "black")
    # léger halo doré derrière le montant
    halo = Image.new("RGBA", (WIDTH, 260), GOLD + (0,))
    _text(ImageDraw.Draw(halo), (WIDTH / 2, 130), total_txt, font=f_total, fill=GOLD + (150,), anchor="mm")
    halo = halo.resize((WIDTH // 4, 65)).filter(ImageFilter.GaussianBlur(5)).resize((WIDTH, 260), Image.BILINEAR)
    img.paste(halo, (0, 75), halo)
    d = ImageDraw.Draw(img, "RGBA")
    _text(d, (WIDTH / 2, 205), total_txt, font=f_total, fill=GOLD, anchor="mm")
    n = len(entries)
    sub = f"{n} participant{'s' if n > 1 else ''}"
    f_sub = _font(34)
    sw = _width(sub, f_sub) + 60
    d.rounded_rectangle((WIDTH / 2 - sw / 2, 285, WIDTH / 2 + sw / 2, 339), radius=27,
                        fill=(255, 255, 255, 28), outline=(255, 255, 255, 60), width=2)
    _text(d, (WIDTH / 2, 312), sub, font=f_sub, fill=WHITE, anchor="mm")

    # --- Podium ---
    y0 = header_h
    if not podium:
        _text(d, (WIDTH / 2, y0 + 70), "Aucune contribution pour l'instant", font=_font(38), fill=muted, anchor="mm")
    else:
        # ordre visuel : 2e - 1er - 3e
        slots = {0: (WIDTH // 2, 240, 0), 1: (WIDTH // 2 - 330, 190, 70), 2: (WIDTH // 2 + 330, 170, 95)}
        block_heights = {0: 190, 1: 140, 2: 110}
        base_y = y0 + podium_h - 20
        for rank, entry in enumerate(podium):
            cx, size, offset = slots[rank]
            color = MEDAL_COLORS[rank]
            # marche du podium
            bw = 280
            bh = block_heights[rank]
            box = (cx - bw // 2, base_y - bh, cx + bw // 2, base_y)
            _shadow(img, box, 26)
            d = ImageDraw.Draw(img, "RGBA")
            step = _gradient(bw, bh, tuple(min(255, c + 10) for c in color), tuple(int(c * 0.55) for c in color)).convert("RGBA")
            m = Image.new("L", (bw * SS, bh * SS), 0)
            ImageDraw.Draw(m).rounded_rectangle((0, 0, bw * SS - 1, bh * SS + 60 * SS), radius=26 * SS, fill=255)
            img.paste(step, (box[0], box[1]), m.resize((bw, bh), Image.LANCZOS))
            d = ImageDraw.Draw(img, "RGBA")
            _text(d, (cx, box[1] + bh / 2), str(rank + 1), font=_font(84 if rank == 0 else 70, "black"),
                   fill=(255, 255, 255, 235), anchor="mm")

            # montant + nom au-dessus de la marche
            f_amt = _font(44 if rank == 0 else 38)
            _text(d, (cx, box[1] - 34), format_eur(entry.amount), font=f_amt, fill=color, anchor="mm")
            f_name = _font(34 if rank == 0 else 30)
            while _width(entry.name, f_name) > 310 and f_name.size > 22:
                f_name = _font(f_name.size - 2)
            _text(d, (cx, box[1] - 82), _fit(d, entry.name, f_name, 310), font=f_name, fill=WHITE, anchor="mm")

            # avatar
            av_bottom = box[1] - 118
            av_top = av_bottom - size
            _glow(img, (cx, av_top + size // 2), size // 2 + 30, color, 90)
            av = _circle_avatar(entry, size, color, 8 if rank == 0 else 6, t["accent"])
            img.paste(av, (cx - size // 2, av_top), av)
            d = ImageDraw.Draw(img, "RGBA")
            if rank == 0:
                _crown(d, cx, av_top + 6, 96)

    # --- Suite du classement ---
    if rest:
        y = header_h + podium_h + 20
        top_amount = entries[0].amount or 1
        f_rank = _font(34, "black")
        f_name = _font(34)
        f_amt = _font(34)
        for i, entry in enumerate(rest, start=4):
            box = (60, y, WIDTH - 60, y + row_h - 18)
            d.rounded_rectangle(box, radius=24, fill=(255, 255, 255, 20), outline=(255, 255, 255, 38), width=2)
            cy = (box[1] + box[3]) // 2
            _text(d, (112, cy), f"{i}", font=f_rank, fill=muted, anchor="mm")
            av = _circle_avatar(entry, 62, t["accent"], 3, t["accent"])
            img.paste(av, (160, cy - 31), av)
            d = ImageDraw.Draw(img, "RGBA")
            amt = format_eur(entry.amount)
            amt_w = _width(amt, f_amt)
            _text(d, (WIDTH - 96, cy - 10), amt, font=f_amt, fill=WHITE, anchor="rm")
            _text(d, (244, cy - 10), _fit(d, entry.name, f_name, int(WIDTH - 96 - amt_w - 290)), font=f_name, fill=WHITE, anchor="lm")
            # barre de progression relative au premier
            bar_x0, bar_x1, bar_y = 244, WIDTH - 96, cy + 22
            d.rounded_rectangle((bar_x0, bar_y, bar_x1, bar_y + 8), radius=4, fill=(255, 255, 255, 30))
            ratio = max(0.02, min(1.0, entry.amount / top_amount)) if top_amount > 0 else 0.02
            d.rounded_rectangle((bar_x0, bar_y, bar_x0 + (bar_x1 - bar_x0) * ratio, bar_y + 8), radius=4, fill=t["bar"])
            y += row_h

    # --- Pied de page ---
    extra = len(entries) - 10
    footer = f"+ {extra} autre{'s' if extra > 1 else ''} participant{'s' if extra > 1 else ''}" if extra > 0 else "/top <montant> pour participer"
    _text(d, (WIDTH / 2, height - footer_h / 2), footer, font=_font(28), fill=muted, anchor="mm")

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=93, subsampling=0)
    return out.getvalue()
