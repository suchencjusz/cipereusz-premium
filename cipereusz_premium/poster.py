"""Obskurne plakaty: przepis (styl, teksty, zdjecia, poprawki) zamieniany na obrazek.

Nowy styl to jedna funkcja z dekoratorem @style. Dostaje plansze (Board) i sama uklada na niej warstwy,
a poprawki z przepisu (rozmiar i miejsce tytulu, zdjec, efekty) nakladaja metody planszy.
"""

from __future__ import annotations

import io
import json
import math
import random
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from . import wreck
from .memes import _FONT_DIR, _glitch, _open, _wrap, clean_meme_text

W, H = 1600, 2262
MAX_PICTURES = 6
_STORED_SIDE = 2000
_Color = tuple[int, int, int]

# wszystkie maja polskie znaki; opis czyta model
FONTS = {
    "kaligrafia": ("GreatVibes-Regular.ttf", "ozdobne pismo z długimi zawijasami"),
    "zaproszenie": ("Charm-Bold.ttf", "elegancka kursywa z piórka"),
    "zawijasy": ("BerkshireSwash-Regular.ttf", "gruby z zawijasami"),
    "szeryfowy": ("NotoSerif-Bold.ttf", "gruby, jak w gazecie"),
    "kursywa": ("NotoSerif-BoldItalic.ttf", "gruby pochylony"),
    "terminal": ("NotoSansMono-Bold.ttf", "stała szerokość znaków, jak w konsoli"),
    "maszyna": ("SpecialElite-Regular.ttf", "zdarta maszyna do pisania"),
    "teatr": ("Limelight-Regular.ttf", "afisz z lat 20."),
    "gruby": ("AlfaSlabOne-Regular.ttf", "ciężki, ogłoszeniowy"),
    "gotyk": ("NewRocker-Regular.ttf", "gotyk i metal"),
    "neon": ("Monoton-Regular.ttf", "neon z trzech linii"),
    "kosmos": ("Audiowide-Regular.ttf", "techno z 2003"),
    "cieknący": ("RubikWetPaint-Regular.ttf", "spływająca farba"),
    "wąski": ("Anton-Regular.ttf", "wąski, jak w memie"),
    "komiks": ("Bangers-Regular.ttf", "krzyk z komiksu"),
    "głupkowaty": ("ComicNeue-Bold.ttf", "comic sans"),
    "retro": ("Lobster-Regular.ttf", "szyld baru"),
}


# --- efekty ----------------------------------------------------------------------

# krzywe rgb: punkty (wejscie, wyjscie); zostaje granat, czerwien i neonowe krawedzie
_ACID = (
    ((0, 0), (120, 0), (150, 215), (178, 25), (205, 0), (232, 255), (255, 255)),
    ((0, 0), (165, 0), (192, 30), (212, 215), (228, 20), (246, 255), (255, 255)),
    ((0, 0), (35, 0), (90, 170), (125, 60), (150, 0), (185, 235), (210, 10), (240, 255), (255, 255)),
)


def _curves(picture: Image.Image, strength: float, rng: random.Random) -> Image.Image:
    """Kazdy kanal idzie wlasna fala; powyzej 1 fala zagina sie jeszcze raz i kolorow robi sie wiecej."""
    level = np.arange(256, dtype=float)
    folded = level * max(1.0, strength)
    folded = 255 - np.abs(folded % 510 - 255)
    curves = list(_ACID)
    if rng.random() < 0.6:
        rng.shuffle(curves)
    bands = []
    for band, points in zip(ImageOps.autocontrast(picture.filter(ImageFilter.GaussianBlur(2))).split(), curves):
        x = np.array([at + (rng.uniform(-9, 9) if 0 < at < 255 else 0) for at, _ in points])
        y = np.array([value for _, value in points], float)
        index = np.clip(np.searchsorted(x, folded, "right") - 1, 0, len(x) - 2)
        part = (folded - x[index]) / (x[index + 1] - x[index])
        part = np.clip(part, 0, 1)
        wave = y[index] + (y[index + 1] - y[index]) * part * part * (3 - 2 * part)
        mix = min(1.0, strength)
        bands.append(band.point([round(value) for value in level * (1 - mix) + wave * mix]))
    return Image.merge("RGB", bands)


def _sepia(picture: Image.Image, strength: float, rng: random.Random) -> Image.Image:
    gray = ImageOps.autocontrast(picture.convert("L"), cutoff=round(5 * strength))
    return ImageOps.colorize(gray, "#1c0d02", "#ffe9b0", "#b06a1c")


def _duotone(picture: Image.Image, strength: float, rng: random.Random) -> Image.Image:
    dark, light = rng.choice((("#2a0060", "#ff5cd0"), ("#5c0010", "#ffd400"), ("#001a70", "#40ffd0"), ("#003010", "#ff7a00")))
    gray = ImageEnhance.Contrast(ImageOps.autocontrast(picture.convert("L"), cutoff=2)).enhance(0.6 + strength)
    return ImageOps.colorize(gray, dark, light)


def _stark(picture: Image.Image, strength: float, rng: random.Random) -> Image.Image:
    """Czarno-biale z glebokimi cieniami i ciemnymi rogami."""
    gray = np.asarray(ImageOps.autocontrast(picture.convert("L"), cutoff=1)).astype(float) / 255
    gray = gray ** (1 + 0.35 * strength)
    gray = np.clip((gray - 0.42) * (1 + 0.7 * strength) + 0.42, 0, 1)
    y, x = np.mgrid[0:picture.height, 0:picture.width]
    corners = np.hypot(x / picture.width - 0.5, y / picture.height - 0.5)
    return Image.fromarray((gray * (1 - 0.7 * strength * corners**2) * 255).clip(0, 255).astype(np.uint8)).convert("RGB")


def _photocopy(picture: Image.Image, strength: float, rng: random.Random) -> Image.Image:
    """Czarno-biale kropki ze starego ksera."""
    dot = 2 + round(2 * strength)
    size = max(4, picture.width // dot), max(4, picture.height // dot)
    gray = np.asarray(ImageOps.autocontrast(picture.convert("L").resize(size), cutoff=4)).astype(float)
    y, x = np.mgrid[0:size[1], 0:size[0]]
    screen = 128 + 85 * np.sin((x + y) * 1.57) * np.sin((x - y) * 1.57)
    screen += np.random.default_rng(rng.randrange(2**32)).normal(0, 14, gray.shape)
    return Image.fromarray(((gray > screen) * 255).astype(np.uint8)).resize(picture.size, Image.Resampling.NEAREST).convert("RGB")


def _saturate(picture: Image.Image, strength: float, rng: random.Random) -> Image.Image:
    return ImageEnhance.Contrast(ImageEnhance.Color(picture).enhance(1 + 3 * strength)).enhance(1 + 0.7 * strength)


NO_EFFECT = "brak"
EFFECTS: dict[str, Callable[[Image.Image, float, random.Random], Image.Image]] = {
    NO_EFFECT: lambda picture, strength, rng: picture,
    "krzywe": _curves,
    "czarnobiałe": _stark,
    "saturacja": _saturate,
    "sepia": _sepia,
    "dwukolor": _duotone,
    "ksero": _photocopy,
    "negatyw": lambda picture, strength, rng: ImageOps.invert(picture),
    **{
        name: (lambda picture, strength, rng, effect=effect: effect(picture, rng))
        for name, effect in wreck.EFFECTS.items()
    },
    # ten sam plakat ma po poprawce ten sam przester
    "przester": lambda picture, strength, rng: _glitch(picture, rng),
}


# --- przepis ---------------------------------------------------------------------

LAYERS = ("title", "text", "extra", "photo")


@dataclass(frozen=True, slots=True)
class Recipe:
    """Wszystko, co trzeba, zeby narysowac plakat jeszcze raz.

    Puste pole oznacza, ze wybiera styl: kazdy los (seed) uklada go inaczej, a poprawki zmieniaja tylko swoje pole.
    """

    style: str = "wigilia"
    title: str = ""
    text: str = ""
    extra: str = ""
    # numery zdjec od 1; background 0 = tlo wymyslone przez bota
    background: int = 0
    photos: tuple[int, ...] = ()
    background_effect: str = ""
    photo_effect: str = ""
    finish: str = ""
    strength: float = 1.0
    perspective: float = 1.0
    title_font: str = ""
    text_font: str = ""
    title_color: str = ""
    text_color: str = ""
    title_size: float = 1.0
    title_x: float = 0.0
    title_y: float = 0.0
    title_angle: float = 0.0
    text_size: float = 1.0
    text_x: float = 0.0
    text_y: float = 0.0
    text_angle: float = 0.0
    extra_size: float = 1.0
    extra_x: float = 0.0
    extra_y: float = 0.0
    extra_angle: float = 0.0
    photo_size: float = 1.0
    photo_x: float = 0.0
    photo_y: float = 0.0
    photo_angle: float = 0.0
    decorations: bool = True
    seed: int = 0

    def changed(self, data: dict[str, Any], pictures: int) -> Recipe:
        """Nowy przepis ze zmianami od modelu; czego nie rozumie, tego nie zmienia."""
        new: dict[str, Any] = {}
        for key, value in data.items():
            if key in _TEXTS and isinstance(value, str):
                new[key] = clean_text(value, _TEXTS[key])
            elif key in _RANGES and type(value) in (int, float) and math.isfinite(value):
                low, high = _RANGES[key]
                new[key] = min(high, max(low, float(value)))
            elif key in _CHOICES and isinstance(value, str) and (value in _CHOICES[key] or value == "" and key != "style"):
                new[key] = value
            elif key in ("title_color", "text_color") and isinstance(value, str) and (value == "" or _is_color(value)):
                new[key] = value
            elif key == "decorations" and isinstance(value, bool):
                new[key] = value
            elif key == "background" and type(value) is int and 0 <= value <= pictures:
                new[key] = value
            elif key == "photos" and isinstance(value, (list, tuple)):
                new[key] = tuple(dict.fromkeys(n for n in value if type(n) is int and 1 <= n <= pictures))
            elif key == "seed" and type(value) is int:
                new[key] = value
        return replace(self, **new)


def _is_color(text: str) -> bool:
    try:
        ImageColor.getrgb(text)
    except ValueError:
        return False
    return True


def clean_text(text: str, limit: int) -> str:
    """Bez emoji, ktorych fonty nie maja; podzial na linie zostaje."""
    return "\n".join(clean_meme_text(line) for line in text[:limit].splitlines()).strip("\n")


_TEXTS = {"title": 90, "text": 600, "extra": 120}
_RANGES = {
    "strength": (0.2, 2.0),
    "perspective": (0.0, 2.0),
    **{f"{layer}_size": (0.2, 2.5) for layer in LAYERS},
    **{f"{layer}_{axis}": (-0.9, 0.9) for layer in LAYERS for axis in "xy"},
    **{f"{layer}_angle": (-180.0, 180.0) for layer in LAYERS},
}


# --- plansza ---------------------------------------------------------------------


def load_font(name: str, size: float) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_FONT_DIR / FONTS[name][0], max(8, round(size)))


def _split_title(title: str, lines: int) -> list[str]:
    """Podzial od rozmowcy, a gdy go nie ma, kolejne slowa sklejane, az zmieszcza sie w tylu liniach."""
    given = [line for line in title.splitlines() if line]
    if len(given) != 1:
        return given
    words = given[0].split()
    limit = max(map(len, words))
    while True:
        found: list[str] = []
        for word in words:
            if found and len(found[-1]) + 1 + len(word) <= limit:
                found[-1] += f" {word}"
            else:
                found.append(word)
        if len(found) <= lines:
            return found
        limit += 1


def _fit_text(
    text: str, name: str, width: float, height: float, biggest: int, gap: float = 1.35
) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """Najwiekszy font, przy ktorym tekst miesci sie w ramce."""
    size = biggest
    while True:
        font = load_font(name, size)
        lines = [part for line in text.splitlines() for part in (_wrap(line, font, width) or [""])]
        if size <= 14 or len(lines) * size * gap <= height:
            return font, lines
        size = max(14, int(size * 0.92))


@dataclass
class Title:
    """Linie tytulu dobrane do ramki; maski z roznym obrysem maja ten sam rozmiar, wiec daja sie nakladac."""

    lines: list[str]
    font: str
    size: float
    gap: float

    def mask(self, stroke: float = 0) -> Image.Image:
        """stroke: grubosc obrysu jako czesc wielkosci liter."""
        face = load_font(self.font, self.size)
        margin = round(self.size * 0.7)
        height = self.size * self.gap
        width = max(face.getlength(line) for line in self.lines)
        mask = Image.new("L", (round(width) + 2 * margin, round(height * len(self.lines)) + 2 * margin))
        draw = ImageDraw.Draw(mask)
        for index, line in enumerate(self.lines):
            draw.text((mask.width / 2, margin + height * (index + 0.5)), line, font=face, fill=255, anchor="mm", stroke_width=round(stroke * self.size))
        return mask


class Board:
    def __init__(self, recipe: Recipe, pictures: list[Image.Image]) -> None:
        self.recipe = recipe
        self._pictures = pictures
        self.photos = [pictures[number - 1] for number in recipe.photos]
        self.start(W, H)

    def start(self, width: int, height: int, color: Any = "black") -> None:
        self.width, self.height = width, height
        self.image = Image.new("RGB", (width, height), color)

    def dice(self, name: str) -> random.Random:
        """Osobne losy dla kazdego elementu, zeby poprawka jednego nie przestawiala reszty."""
        return random.Random(f"{self.recipe.seed}:{name}")

    def effect(self, picture: Image.Image, chosen: str, default: str, name: str) -> Image.Image:
        """Efekt z przepisu albo domyslny; przezroczystosc zostaje."""
        changed = EFFECTS[chosen or default](picture.convert("RGB"), self.recipe.strength, self.dice(name)).resize(picture.size)
        if picture.mode == "RGBA":
            changed.putalpha(picture.getchannel("A"))
        return changed

    def background(self, *defaults: str, size: tuple[int, int] | None = None, whole: bool = False) -> Image.Image:
        """Tlo z jednym z podanych efektow; whole: bez losowego kadru."""
        dice = self.dice("background")
        number = self.recipe.background
        if number:
            picture = _on_white(self._pictures[number - 1])
        else:
            picture = Image.open(io.BytesIO(wreck.dream(dice))).convert("RGB")
        size = size or (self.width, self.height)
        zoom, across, down = (1, 0.5, 0.4) if whole else (dice.uniform(1, 1.35), dice.uniform(0.15, 0.85), dice.uniform(0.2, 0.8))
        picture = ImageOps.fit(picture, (round(size[0] * zoom), round(size[1] * zoom)), Image.Resampling.LANCZOS, centering=(across, down))
        left, top = round((picture.width - size[0]) * across), round((picture.height - size[1]) * down)
        picture = picture.crop((left, top, left + size[0], top + size[1]))
        return self.effect(picture, self.recipe.background_effect, dice.choice(defaults), "background effect")

    def put(self, kind: str, layer: Image.Image, x: float, y: float, angle: float = 0, quad: list[tuple[float, float]] | None = None) -> None:
        """Warstwa srodkiem w (x, y), z przesunieciem, rozmiarem i obrotem z przepisu.

        quad: gdzie maja trafic rogi, liczac od srodka (lewy gorny i dalej w prawo); domyslnie prostokat.
        """
        recipe = self.recipe
        layer = layer.convert("RGBA")
        scale = 1.0
        if kind in LAYERS:
            x += getattr(recipe, f"{kind}_x") * self.width
            y += getattr(recipe, f"{kind}_y") * self.height
            angle += getattr(recipe, f"{kind}_angle")
            scale = getattr(recipe, f"{kind}_size")
        half_width, half_height = layer.width / 2, layer.height / 2
        flat = [(-half_width, -half_height), (half_width, -half_height), (half_width, half_height), (-half_width, half_height)]
        bent = [(a + (c - a) * recipe.perspective, b + (d - b) * recipe.perspective) for (a, b), (c, d) in zip(flat, quad or flat)]
        sin, cos = math.sin(math.radians(-angle)), math.cos(math.radians(-angle))
        corners = [(x + scale * (a * cos - b * sin), y + scale * (a * sin + b * cos)) for a, b in bent]
        left, top = (math.floor(min(corner[axis] for corner in corners)) for axis in (0, 1))
        right, bottom = (math.ceil(max(corner[axis] for corner in corners)) for axis in (0, 1))
        left, top, right, bottom = max(0, left), max(0, top), min(self.width, right), min(self.height, bottom)
        if right <= left or bottom <= top:
            return
        source = [(0, 0), (layer.width, 0), (layer.width, layer.height), (0, layer.height)]
        back = _perspective([(a - left, b - top) for a, b in corners], source)
        layer = layer.transform((right - left, bottom - top), Image.Transform.PERSPECTIVE, back, Image.Resampling.BICUBIC)
        self.image.paste(layer, (left, top), layer)

    def photo(
        self, index: int, x: float, y: float, side: float, angle: float = 0, *, default: str = NO_EFFECT,
        frame: Callable[[Image.Image], Image.Image] | None = None,
    ) -> None:
        """Wklejka o dluzszym boku side. frame obrabia brzeg zdjecia, ktore nie ma wycietego tla."""
        picture = self.photos[index]
        scale = side / max(picture.size)
        picture = picture.resize((max(1, round(picture.width * scale)), max(1, round(picture.height * scale))), Image.Resampling.LANCZOS)
        picture = self.effect(picture, self.recipe.photo_effect, default, f"photo effect {index}")
        if frame is not None and picture.mode != "RGBA":
            picture = frame(picture)
        self.put("photo", picture, x, y, angle)

    def title(self, fonts: tuple[str, ...], width: float, height: float, *, lines: int = 2, gap: float = 1.05) -> Title | None:
        """Tytul jednym z podanych fontow, w tylu liniach (do lines), przy ilu litery wychodza najwieksze."""
        if not self.recipe.title:
            return None
        name = self.recipe.title_font or self.dice("title font").choice(fonts)
        probe = load_font(name, 100)

        def fitted(count: int) -> Title:
            found = _split_title(self.recipe.title, count)
            widest = max(probe.getlength(line) for line in found) / 100
            return Title(found, name, min(560, width / max(widest, 0.1), height / (len(found) * gap)), gap)

        return max(map(fitted, range(1, lines + 1)), key=lambda title: title.size)

    def text_font(self, *fonts: str) -> str:
        return self.recipe.text_font or self.dice("text font").choice(fonts)

    def color(self, kind: str, *defaults: Any) -> Any:
        """Kolor tytulu albo tekstu: z przepisu albo jeden z podanych."""
        chosen = getattr(self.recipe, f"{kind}_color")
        return ImageColor.getrgb(chosen)[:3] if chosen else self.dice(f"{kind} color").choice(defaults)


def _perspective(corners: list[tuple[float, float]], source: list[tuple[float, float]]) -> list[float]:
    """Wspolczynniki dla PIL: ktory punkt warstwy trafia w dany punkt plakatu."""
    rows, wanted = [], []
    for (x, y), (u, v) in zip(corners, source):
        rows += [[x, y, 1, 0, 0, 0, -u * x, -u * y], [0, 0, 0, x, y, 1, -v * x, -v * y]]
        wanted += [u, v]
    return np.linalg.lstsq(np.array(rows, float), np.array(wanted, float), rcond=None)[0].tolist()


def _wall(layer: Image.Image, dice: random.Random, amount: float = 1.0) -> list[tuple[float, float]]:
    """Rogi warstwy polozonej na scianie, ktora ucieka w lewo albo w prawo."""
    a, b = layer.width / 2, layer.height / 2
    near, far = 1 + 0.3 * amount * dice.uniform(0.6, 1), 1 - 0.45 * amount * dice.uniform(0.6, 1)
    lift = b * amount * dice.uniform(-0.25, 0.25)
    left, right = (near, far) if dice.random() < 0.5 else (far, near)
    return [(-a, -b * left - lift), (a, -b * right + lift), (a, b * right + lift), (-a, b * left - lift)]


def _fan(layer: Image.Image, dice: random.Random) -> list[tuple[float, float]]:
    """Rogi warstwy polozonej na niebie: gora szersza od dolu, wszystko troche pochylone."""
    a, b = layer.width / 2, layer.height / 2
    left, right, lean = a * dice.uniform(0.02, 0.12), a * dice.uniform(0.05, 0.25), a * dice.uniform(-0.12, 0.12)
    tilt = b * dice.uniform(-0.3, 0.3)
    return [(-a + lean, -b - tilt), (a + lean, -b + tilt), (a - right - lean, b + tilt / 2), (-a + left - lean, b - tilt / 2)]


def _on_white(picture: Image.Image) -> Image.Image:
    if picture.mode != "RGBA":
        return picture
    background = Image.new("RGBA", picture.size, "white")
    background.alpha_composite(picture)
    return background.convert("RGB")


def _colored(mask: Image.Image, paint: Any) -> Image.Image:
    """Kolor albo obrazek przyciety maska."""
    layer = paint.resize(mask.size).convert("RGBA") if isinstance(paint, Image.Image) else Image.new("RGBA", mask.size, paint)
    layer.putalpha(mask)
    return layer


def _gradient(mask: Image.Image, stops: list[tuple[float, _Color]]) -> Image.Image:
    """Gradient z gory na dol, liczony tylko na wysokosci liter."""
    top, bottom = (mask.getbbox() or (0, 0, 0, mask.height))[1::2]
    at = np.clip((np.arange(mask.height) - top) / max(1, bottom - top), 0, 1)
    colors = np.stack([np.interp(at, [p for p, _ in stops], [c[i] for _, c in stops]) for i in range(3)], -1)
    return _colored(mask, Image.fromarray(np.repeat(colors[:, None], mask.width, 1).astype(np.uint8)))


def _write(
    image: Image.Image, text: str, font: str, box: tuple[float, float, float, float], biggest: int, fill: Any,
    *, first: Any = None, gap: float = 1.35, center: bool = True, underline: random.Random | None = None,
) -> None:
    """Tekst w ramce (lewo, gora, prawo, dol); first to kolor linii z cyframi, czyli dat i godzin."""
    left, top, right, bottom = box
    face, lines = _fit_text(text, font, right - left, bottom - top, biggest, gap)
    draw = ImageDraw.Draw(image)
    y = top + max(0, (bottom - top - len(lines) * face.size * gap) / 2)
    for line in lines:
        if y >= bottom:
            break
        color = first if first is not None and any(char.isdigit() for char in line) else fill
        x = (left + right - face.getlength(line)) / 2 if center else left
        draw.text((x, y), line, font=face, fill=color)
        if underline is not None and line and underline.random() < 0.35:
            low = y + face.size * 1.2
            draw.line((x, low, x + face.getlength(line), low), fill=color, width=max(2, round(face.size / 14)))
        y += face.size * gap


def _torn(picture: Image.Image) -> Image.Image:
    """Brzeg wyszarpany po jasnosci zdjecia, jak zle wyciete w gimpie."""
    width, height = picture.size
    light = np.asarray(picture.convert("L").filter(ImageFilter.GaussianBlur(3))).astype(float) / 255
    y, x = np.mgrid[0:height, 0:width]
    distance = np.hypot((x / width - 0.5) * 2, (y / height - 0.5) * 2)
    picture = picture.convert("RGBA")
    picture.putalpha(Image.fromarray(((0.93 - distance + (light - 0.5) * 0.5 > 0) * 255).astype(np.uint8)))
    return picture


def _into_black(picture: Image.Image) -> Image.Image:
    """Ciemne miejsca znikaja, brzegi gasna."""
    width, height = picture.size
    light = np.asarray(ImageOps.autocontrast(picture.convert("L"), cutoff=3)).astype(float) / 255
    y, x = np.mgrid[0:height, 0:width]
    edge = np.minimum(np.minimum(x, width - 1 - x) / width, np.minimum(y, height - 1 - y) / height)
    alpha = np.clip(light * 1.9 - 0.35, 0, 1) * np.clip(edge * 7, 0, 1)
    picture = picture.convert("RGBA")
    picture.putalpha(Image.fromarray((alpha * 255).astype(np.uint8)))
    return picture


def _bordered(color: str, share: float) -> Callable[[Image.Image], Image.Image]:
    return lambda picture: ImageOps.expand(picture, max(2, round(max(picture.size) * share)), color)


# --- rekwizyty -------------------------------------------------------------------


def _ivy(rng: random.Random, length: int) -> Image.Image:
    """Szary bluszcz na przezroczystym tle, rosnie w prawo."""
    layer = Image.new("RGBA", (length, length // 2))
    draw = ImageDraw.Draw(layer)
    for _ in range(3):
        x, y, angle = 0.0, length * 0.25, rng.uniform(-0.3, 0.3)
        while x < length * 0.95:
            angle = max(-0.9, min(0.9, angle + rng.uniform(-0.35, 0.35) - (y / length - 0.25) * 0.5))
            step = length / 42
            new_x, new_y = x + step * math.cos(angle), y + step * math.sin(angle)
            draw.line((x, y, new_x, new_y), fill=(30, 30, 32), width=max(2, length // 260))
            x, y = new_x, new_y
            for _ in range(rng.randint(1, 4)):
                _leaf(draw, x + rng.gauss(0, length / 26), y + rng.gauss(0, length / 26), length * rng.uniform(0.012, 0.03), rng)
    return layer


def _leaf(draw: ImageDraw.ImageDraw, x: float, y: float, size: float, rng: random.Random) -> None:
    turn, squash = rng.uniform(0, 2 * math.pi), rng.uniform(0.55, 1)

    def corner(angle: float, reach: float) -> tuple[float, float]:
        a, b = reach * size * math.cos(angle), reach * size * math.sin(angle) * squash
        return x + a * math.cos(turn) - b * math.sin(turn), y + a * math.sin(turn) + b * math.cos(turn)

    shape = [(0, 1.3), (0.45, 0.75), (1.0, 1.05), (1.5, 0.7), (2.3, 0.9), (math.pi, 0.45)]
    shade = rng.randint(28, 105)
    right = [corner(angle, reach) for angle, reach in shape]
    left = [corner(-angle, reach) for angle, reach in shape]
    draw.polygon(right + left[::-1], fill=(shade, shade, shade + 3))
    draw.polygon(left, fill=(shade // 2, shade // 2, shade // 2 + 2))


def _notes(rng: random.Random, width: int, height: int) -> Image.Image:
    """Kartka w linie z bazgrolami z techniki cyfrowej."""
    paper = Image.new("RGB", (width, height), (188, 194, 198))
    draw = ImageDraw.Draw(paper)
    for x in range(20, width, 26):
        draw.line((x, 0, x + 6, height), fill=(150, 160, 170), width=2)
    ink, pen = (45, 50, 60), load_font("retro", 38)
    for y in range(18, height - 40, 96):
        note = rng.choice(("x1 x2 + x0 = a", "00 01 11 10", "c = x2 x0 + x1", "0 1 0 1 1", "b = x0", "1 0 0 1"))
        draw.text((rng.randint(20, width // 3), y), note, font=pen, fill=ink)
    for y in range(70, height - 80, 170):
        x = rng.randint(width // 5, width * 3 // 5)
        draw.arc((x, y, x + 60, y + 50), -90, 90, fill=ink, width=3)
        draw.line((x + 30, y, x, y, x, y + 50, x + 30, y + 50), fill=ink, width=3)
        draw.line((x + 60, y + 25, x + 150, y + 25), fill=ink, width=3)
    return paper


def _card(text: str) -> Image.Image:
    """As karo z napisem."""
    card = Image.new("RGBA", (430, 610))
    ImageDraw.Draw(card).rounded_rectangle((0, 0, 429, 609), 32, fill=(222, 230, 238))
    red = (208, 16, 48)
    corner = Image.new("RGBA", (90, 190))
    draw = ImageDraw.Draw(corner)
    draw.text((45, 0), "A", font=load_font("szeryfowy", 80), fill=red, anchor="ma")
    draw.polygon([(45, 110), (72, 145), (45, 180), (18, 145)], fill=red)
    card.alpha_composite(corner, (12, 5))
    card.alpha_composite(corner.rotate(180), (328, 415))
    _write(card, text, "szeryfowy", (40, 175, 390, 435), 56, red)
    return card


def _arrow() -> Image.Image:
    """Czerwona strzalka z oczami, jak z clipartu."""
    layer = Image.new("RGBA", (380, 270))
    draw = ImageDraw.Draw(layer)
    for grow, color in ((9, "white"), (5, "black"), (0, "#e8101c")):
        draw.arc((30 - grow, 40 - grow, 290 + grow, 300 + grow), 180, 335, fill=color, width=64 + 2 * grow)
        draw.polygon([(205 - 2 * grow, 150 - grow), (345 + 2 * grow, 115 - 1.5 * grow), (300 + grow, 235 + 2 * grow)], fill=color)
    for x in (140, 176):
        draw.ellipse((x, 48, x + 32, 84), fill="white", outline="black", width=3)
        draw.ellipse((x + 12, 62, x + 22, 76), fill="black")
    return layer


def _rays(size: tuple[int, int], center: tuple[float, float], count: int) -> Image.Image:
    """Maska promieni od srodka."""
    y, x = np.mgrid[0:size[1], 0:size[0]]
    angle = np.arctan2(y - center[1], x - center[0]) / (2 * math.pi) * count
    return Image.fromarray(((np.floor(angle * 2) % 2 == 0) * 255).astype(np.uint8))


def _disco_ball(size: int, rng: random.Random) -> Image.Image:
    layer = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(layer)
    draw.ellipse((0, 0, size - 1, size - 1), fill=(25, 20, 45))
    rows = 15
    for row in range(rows):
        top, bottom = (math.pi * (row + side) / rows for side in (0.06, 0.94))
        ring = math.sin((top + bottom) / 2)
        count = max(3, round(rows * 1.1 * ring))
        for column in range(count):
            left, right = (math.pi * (column + side) / count for side in (0.05, 0.95))
            shape = [
                (size / 2 * (1 - math.sin(a) * math.cos(b)), size / 2 * (1 - math.cos(a)))
                for a, b in ((top, left), (top, right), (bottom, right), (bottom, left))
            ]
            light = rng.random() ** 2
            tint = rng.choice(((255, 255, 255), (255, 120, 230), (120, 220, 255), (190, 150, 255)))
            draw.polygon(shape, fill=tuple(round(60 + (part - 60) * (0.15 + 0.85 * light)) for part in tint))
    return layer


def _rose(size: int, rng: random.Random) -> Image.Image:
    layer = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(layer)
    for index in range(4):
        angle = index * math.pi / 2 + rng.uniform(0, 1)
        x, y = size / 2 + size * 0.34 * math.cos(angle), size / 2 + size * 0.34 * math.sin(angle)
        draw.ellipse((x - size * 0.15, y - size * 0.15, x + size * 0.15, y + size * 0.15), fill=(20, 95, 35))
    for ring in range(6):
        reach, petals = size * (0.36 - 0.06 * ring), 7 - ring
        for petal in range(max(1, petals)):
            angle = 2 * math.pi * petal / max(1, petals) + ring
            x, y = size / 2 + reach * 0.5 * math.cos(angle), size / 2 + reach * 0.5 * math.sin(angle)
            shade = 235 - 26 * ring + rng.randint(-14, 14)
            draw.ellipse((x - reach * 0.6, y - reach * 0.6, x + reach * 0.6, y + reach * 0.6),
                         fill=(max(90, shade), 15 + 8 * ring, 50), outline=(110, 0, 25), width=max(1, size // 90))
    return layer


def _blobs(size: tuple[int, int], dice: random.Random, spots: int) -> Image.Image:
    """Maska plam: grona kol, ktore zlewaja sie w krople."""
    mask = Image.new("L", size)
    draw = ImageDraw.Draw(mask)
    unit = min(size)
    for _ in range(spots):
        x, y, big = dice.uniform(0, size[0]), dice.uniform(0, size[1]), unit * dice.uniform(0.01, 0.055)
        for _ in range(dice.randint(6, 16)):
            reach, turn = big * abs(dice.gauss(0, 1.5)), dice.uniform(0, 2 * math.pi)
            a, b, r = x + reach * math.cos(turn), y + reach * math.sin(turn), big * dice.uniform(0.15, 1) / (1 + reach / big / 2)
            draw.ellipse((a - r, b - r, a + r, b + r), fill=255)
    return mask.filter(ImageFilter.GaussianBlur(unit / 160)).point(lambda value: max(0, min(255, (value - 110) * 8)))


def _blood(board: Board, spots: int) -> None:
    """Krew, przez ktora widac zdjecie, z ciemniejszym brzegiem."""
    mask = _blobs(board.image.size, board.dice("blood"), spots)
    dark = ImageChops.multiply(board.image, Image.new("RGB", board.image.size, (215, 0, 12)))
    blood = Image.blend(dark, Image.new("RGB", board.image.size, (125, 0, 6)), 0.62)
    board.image.paste(blood, (0, 0), mask)
    inside = mask.filter(ImageFilter.GaussianBlur(7)).point(lambda value: max(0, 255 - abs(value - 150) * 5))
    board.image.paste((70, 0, 4), (0, 0), ImageChops.multiply(inside, mask).point(lambda value: value // 2))


_ACID_PAINTS = (
    ((0, 110, 20), (255, 230, 0), (255, 120, 0), (235, 20, 20), (255, 255, 60)),
    ((255, 0, 170), (0, 220, 255), (255, 240, 0), (90, 0, 200), (255, 255, 255)),
    ((0, 0, 0), (255, 60, 0), (255, 220, 0), (160, 0, 40), (255, 140, 0)),
    ((0, 40, 200), (0, 255, 120), (255, 255, 0), (255, 0, 90), (0, 200, 255)),
)


def _psychedelic(size: tuple[int, int], dice: random.Random) -> Image.Image:
    """Zawijasy w kwasnych kolorach."""
    y, x = np.mgrid[0:size[1], 0:size[0]].astype(np.float32) / dice.uniform(12, 19)
    for step in range(1, 5):
        x, y = x + 1.3 / step * np.sin(step * y + dice.uniform(0, 6)), y + 1.3 / step * np.sin(step * x + dice.uniform(0, 6))
    colors = np.array(dice.choice(_ACID_PAINTS), np.uint8)
    return Image.fromarray(colors[(np.floor((np.sin(x) + np.sin(y) + 2) * 2.2).astype(int)) % len(colors)])


def _projector(size: int, dice: random.Random) -> Image.Image:
    """Projektor filmowy zdarty jak ze starego szablonu, czerwono-fioletowy."""
    mask = Image.new("L", (size, size))
    draw = ImageDraw.Draw(mask)
    for x, y, reach in ((0.62, 0.27, 0.26), (0.2, 0.42, 0.18)):
        x, y, reach = x * size, y * size, reach * size
        draw.ellipse((x - reach, y - reach, x + reach, y + reach), fill=255)
        inner = reach * 0.88
        draw.ellipse((x - inner, y - inner, x + inner, y + inner), fill=0)
        start = dice.uniform(0, 1)
        for spoke in range(6):
            turn = start + spoke * math.pi / 3
            draw.line((x, y, x + reach * 0.93 * math.cos(turn), y + reach * 0.93 * math.sin(turn)), fill=255, width=round(reach * 0.2))
        draw.ellipse((x - reach * 0.3, y - reach * 0.3, x + reach * 0.3, y + reach * 0.3), fill=255)
        draw.ellipse((x - reach * 0.08, y - reach * 0.08, x + reach * 0.08, y + reach * 0.08), fill=0)
    draw.rounded_rectangle((size * 0.3, size * 0.55, size * 0.76, size * 0.86), size // 40, fill=255)
    draw.rectangle((size * 0.35, size * 0.6, size * 0.52, size * 0.72), fill=0)
    draw.polygon([(size * 0.76, size * 0.62), (size * 0.93, size * 0.57), (size * 0.93, size * 0.8), (size * 0.76, size * 0.75)], fill=255)
    draw.polygon([(size * 0.42, size * 0.86), (size * 0.64, size * 0.86), (size * 0.74, size), (size * 0.32, size)], fill=255)
    worn = np.random.default_rng(dice.randrange(2**32)).normal(0, 1, (size // 6, size // 6))
    worn = Image.fromarray(np.uint8(np.clip(128 + worn * 60, 0, 255))).resize(mask.size, Image.Resampling.BICUBIC).filter(ImageFilter.GaussianBlur(size / 110))
    mask = ImageChops.multiply(mask, worn.point(lambda value: 255 if value > 112 else 0))
    top, bottom = dice.choice((((90, 60, 230), (255, 30, 40)), ((255, 40, 150), (200, 0, 20)), ((0, 170, 255), (170, 0, 220))))
    return _gradient(mask, [(0, top), (0.4, tuple((a + b) // 2 for a, b in zip(top, bottom))), (0.65, bottom), (1, bottom)])


def _marker(width: int, height: int, dice: random.Random) -> Image.Image:
    """Czarna plama po markerze, ktora cos zaslania."""
    layer = Image.new("RGBA", (width + 40, height + 40))
    draw = ImageDraw.Draw(layer)
    x = 20 + height / 2
    while x <= width + 20 - height / 2 or x == 20 + height / 2:
        y = 20 + height / 2 + dice.uniform(-0.09, 0.09) * height
        draw.rounded_rectangle((x - height / 2, y - height / 2, x + height / 2, y + height / 2), height * 0.3, fill="black")
        x += height * 0.4
    return layer


# --- style -----------------------------------------------------------------------

Draw = Callable[[Board], None]
STYLES: dict[str, tuple[str, Draw]] = {}


def style(name: str, about: str) -> Callable[[Draw], Draw]:
    """about widza ludzie na liscie i model, gdy dobiera styl."""
    def register(draw: Draw) -> Draw:
        STYLES[name] = (about, draw)
        return draw
    return register


_SCRIPTS = ("kaligrafia", "kaligrafia", "zaproszenie", "zawijasy")


@style("wigilia", "rozjechane krzywe, wielka biała kaligrafia, bluszcz, kartka i as karo")
def _eve(board: Board) -> None:
    dice, recipe = board.dice("layout"), board.recipe
    board.image = board.background("krzywe")
    mirrored, title_y = dice.random() < 0.5, dice.choice((560, 640, 1040))

    def place(x: float) -> float:
        return W - x if mirrored else x

    low = title_y < 900
    if recipe.decorations:
        for _ in range(dice.randint(3, 5)):
            side = dice.choice((0, 1))
            board.put("", _ivy(dice, dice.randint(750, 1100)), side * W + dice.randint(-60, 200) * (1 - 2 * side), dice.randint(100, 1500), 180 * side + dice.uniform(-80, 80))
    for index, (x, y, side) in enumerate(((1110, 1500, 1150), (380, 1250, 520), (1300, 1000, 460), (820, 2010, 480))[:len(board.photos)]):
        y = y if low else (520, 420, 1700, 1500)[index]
        board.photo(index, place(x) + dice.randint(-70, 70), y + dice.randint(-70, 70), side * dice.uniform(0.85, 1.1), dice.uniform(-14, 14), frame=_torn)
    if recipe.text:
        paper = _notes(board.dice("notes"), 620, dice.randint(760, 900))
        # pod zaproszeniem bez bazgrolow, zeby dalo sie je przeczytac
        ImageDraw.Draw(paper).rectangle((15, paper.height * 0.27, 605, paper.height * 0.73), fill=(188, 194, 198))
        color, first = board.dice("text color").choice((("#ffee00", "#e00010"), ("#0018c0", "#e00010"), ("#d400c8", "#1020d0"), ("#e00010", "#0a7a20")))
        _write(paper, recipe.text, board.text_font("kursywa", "szeryfowy", "głupkowaty"), (25, 40, 595, paper.height - 40), 50,
               recipe.text_color or color, first=None if recipe.text_color else first)
        board.put("text", paper, place(480) + dice.randint(-60, 60), 1740 + dice.randint(-40, 40), dice.uniform(-7, 7))
    if recipe.extra:
        board.put("extra", _card(recipe.extra), place(1240), 1850 + dice.randint(-60, 40), dice.uniform(-22, 22))
        if recipe.decorations and dice.random() < 0.6:
            arrow = _arrow()
            board.put("", ImageOps.mirror(arrow) if mirrored else arrow, place(900), 1660, dice.uniform(-15, 5))
    if title := board.title(_SCRIPTS, 1080, 900, lines=3, gap=1.0):
        board.put("title", _colored(title.mask(), board.color("title", "white")), 800, title_y, dice.uniform(-9, 9))


_NEON = ("#2a00ff", "#c800ff", "#ff0030", "#00e5ff", "#b4ff00", "#ff00a0", "#ffee00")


@style("blok", "czarno-białe zdjęcie i jaskrawe napisy położone na nim w perspektywie, także na ścianie")
def _block(board: Board) -> None:
    dice, recipe = board.dice("layout"), board.recipe
    board.image = board.background("czarnobiałe")
    text_x, text_y, light = _calm_place(board, 860, 1150, (560, 1960), dice)
    for index in range(len(board.photos[:4])):
        # pierwsze zdjecie po drugiej stronie niz tekst
        x = (1150, 450, 1200, 400)[index] if text_x < 800 else (450, 1150, 400, 1200)[index]
        board.photo(index, x + dice.randint(-90, 90), (1650, 1900, 1100, 1350)[index], dice.randint(560, 760), dice.uniform(-8, 8), default="czarnobiałe", frame=_torn)
    top = dice.choice(_NEON)
    if recipe.text:
        wall = Image.new("RGBA", (780, 1150))
        color = recipe.text_color or dice.choice(_NEON[:3] if light > 95 else _NEON[1:])
        _write(wall, recipe.text, board.text_font("terminal"), (20, 10, 760, 1140), 76, color, gap=1.55, center=False, underline=board.dice("underline"))
        board.put("text", wall, text_x, text_y, dice.uniform(-3, 3), _wall(wall, dice, 0.5))
    if title := board.title(("terminal", "terminal", "wąski", "maszyna"), 1400, dice.choice((330, 480)), lines=2, gap=1.15):
        layer = _colored(title.mask(), board.color("title", top))
        board.put("title", layer, 800 + dice.randint(-60, 60), dice.choice((270, 320, 380)), dice.uniform(-4, 4), _fan(layer, dice))
    if recipe.extra:
        strip = Image.new("RGBA", (1100, 230))
        _write(strip, recipe.extra, board.text_font("terminal"), (10, 10, 1090, 220), 100, board.recipe.text_color or top, gap=1.2)
        board.put("extra", strip, 800 + dice.randint(-180, 180), 2090, dice.uniform(-5, 5), _fan(strip, dice))


def _calm_place(board: Board, width: int, height: int, rows: tuple[int, int], dice: random.Random) -> tuple[float, float, float]:
    """Srodek i jasnosc jednego z ciemniejszych i spokojniejszych miejsc: zwykle sciana, a nie niebo."""
    light = np.asarray(board.image.convert("L").resize((board.width // 20, board.height // 20))).astype(float)
    places = []
    for x in range(width // 2 + 40, board.width - width // 2 - 39, 60):
        for y in range(rows[0] + height // 2, rows[1] - height // 2 + 1, 60):
            part = light[(y - height // 2) // 20:(y + height // 2) // 20, (x - width // 2) // 20:(x + width // 2) // 20]
            places.append((part.mean() + part.std(), x, y, part.mean()))
    return dice.choice(sorted(places)[:max(1, len(places) // 4)])[1:]


@style("baner", "szeroki baner: czarno-białe zdjęcie, tytuł z psychodelicznym wzorem na ścianie, krew")
def _banner(board: Board) -> None:
    dice, recipe = board.dice("layout"), board.recipe
    board.start(2262, 850)
    board.image = board.background("czarnobiałe")
    mirrored = dice.random() < 0.5
    for index in range(len(board.photos[:4])):
        x = (300, 1960, 720, 1500)[index]
        board.photo(index, 2262 - x if mirrored else x, (480, 560, 640, 640)[index], dice.randint(480, 620), dice.uniform(-10, 10),
                    default=dice.choice(("krzywe", "smażenie", "dwukolor")), frame=_torn)
    if recipe.decorations:
        _blood(board, dice.randint(9, 18))
    if title := board.title(("terminal", "wąski", "gruby", "cieknący"), 1500 if board.photos else 1850, 480, gap=1.1):
        mask = title.mask()
        paint = recipe.title_color or _psychedelic(mask.size, board.dice("paint"))
        layer = _colored(mask, ImageColor.getrgb(paint) if isinstance(paint, str) else paint)
        x = 1131 if not board.photos else 1330
        board.put("title", layer, 2262 - x if mirrored else x, dice.randint(330, 420), dice.uniform(-3, 3), _wall(layer, dice, 1.1))
    if recipe.text:
        note = Image.new("RGBA", (1500, 190))
        _write(note, recipe.text.replace("\n", "  "), board.text_font("terminal", "maszyna"), (20, 5, 1480, 185), 60, board.color("text", *_NEON[3:]), gap=1.3)
        shadow = Image.new("RGBA", note.size, (0, 0, 0, 175))
        shadow.alpha_composite(note)
        board.put("text", shadow, dice.choice((800, 1131, 1460)), 735, dice.uniform(-1.5, 1.5))
    if recipe.extra:
        sign = Image.new("RGBA", (420, 210))
        _write(sign, recipe.extra, "kursywa", (10, 5, 410, 205), 84, "#ff0018", gap=1.2)
        board.put("extra", sign, 250 if mirrored else 2010, 130, dice.uniform(-10, 10))


@style("seans", "zapowiedź filmu: czarny nagłówek z projektorem, pod nim plakat filmu zasłonięty czarnym prostokątem z tekstem")
def _screening(board: Board) -> None:
    dice, recipe = board.dice("layout"), board.recipe
    head = dice.randint(480, 620)
    board.image.paste(board.background(NO_EFFECT, NO_EFFECT, "saturacja", size=(W, H - head), whole=True), (0, head))
    body = board.image
    board.start(W, head)
    mirrored = dice.random() < 0.5

    def place(x: float) -> float:
        return W - x if mirrored else x

    # naglowek ma wlasna plansze, zeby wklejki nie wychodzily na plakat filmu
    for index in range(len(board.photos[:4])):
        board.photo(index, place((1150, 760, 1420, 320)[index]), head / 2, head * dice.uniform(1.05, 1.4), default="czarnobiałe", frame=_into_black)
    if recipe.decorations:
        board.put("", _projector(round(head * 0.98), board.dice("projector")), place(300), head / 2, dice.uniform(-5, 5))
    header = board.image
    board.width, board.height, board.image = W, H, body
    body.paste(header, (0, 0))
    if title := board.title(("szeryfowy", "gruby", "maszyna"), 980, head * 0.86, gap=1.0):
        # pierwsza linia czerwonym szeryfem, druga biala kursywa
        for index, line in enumerate(title.lines):
            name = recipe.title_font or (title.font if index == 0 else board.dice("second font").choice(("zaproszenie", "kursywa", "zawijasy")))
            room = head * 0.86 / len(title.lines)
            size = min(room * 0.95, 980 / (load_font(name, 100).getlength(line) / 100))
            color = board.color("title", "#ff0000") if index == 0 or recipe.title_color else "white"
            board.put("title", _colored(Title([line], name, size, 1.0).mask(), color), place(1080), head * 0.07 + room * (index + 0.5))
    if recipe.text:
        width, height = dice.randint(780, 980), dice.randint(620, 880)
        box = Image.new("RGB", (width, height), "black")
        _write(box, recipe.text, board.text_font("terminal"), (50, 40, width - 40, height - 40), 90, board.color("text", "#ffff00", "#ffff00", "#00ff40", "white"), gap=1.38, center=False)
        board.put("text", box, dice.randint(width // 2 + 40, W - width // 2 - 40), dice.randint(head + height // 2 + 120, H - height // 2 - 330))
    if recipe.extra:
        strip = Image.new("RGB", (W, 200), "black")
        _write(strip, recipe.extra.replace("\n", "  "), "szeryfowy", (40, 10, W - 40, 190), 130, "#ff0000", gap=1.2)
        board.put("extra", strip, W / 2, H - 100)


@style("zamazany", "plakat w ramie, na którym ktoś zamazał napisy markerem i dopisał swoje różnymi fontami")
def _redacted(board: Board) -> None:
    dice, recipe = board.dice("layout"), board.recipe
    frame = dice.choice(((178, 160, 108), (150, 20, 24), (40, 70, 60), (190, 190, 195), (60, 40, 30)))
    board.start(W, H, frame)
    draw = ImageDraw.Draw(board.image)
    for inset, shift in ((0, 45), (14, -30), (70, 40), (78, -45)):
        color = tuple(max(0, min(255, part + shift)) for part in frame)
        draw.rectangle((inset, inset + (90 if inset > 20 else 0), W - 1 - inset, H - 1 - inset), outline=color, width=8)
    board.image.paste(board.background(NO_EFFECT, "saturacja", "smażenie", size=(1340, 1920), whole=True), (130, 220))
    right = dice.random() < 0.6
    for index in range(len(board.photos[:4])):
        x, y = ((520, 1450), (1120, 1700), (1130, 900), (470, 850))[index]
        board.photo(index, (x if right else W - x) + dice.randint(-60, 60), y + dice.randint(-60, 60), (980, 560, 460, 460)[index], dice.uniform(-6, 6), frame=_torn)
    markers = board.dice("markers")
    if recipe.text:
        _, lines = _fit_text(recipe.text, "szeryfowy", 700, 1150, 74, 1.55)
        lines = [line for line in lines if line]
        room = 1250 / max(len(lines), 6)
        layer = Image.new("RGBA", (880, 1300))
        inks = ("#00a0f0", "#10a848", "#e01020", "black", "#b0381c", "#7a00c0", "#ff7a00")
        for index, line in enumerate(lines):
            if recipe.decorations and markers.random() < 0.3:
                index_y = 25 + room * index
                blot = _marker(markers.randint(160, 420), round(room * 0.55), markers)
                layer.alpha_composite(blot, (markers.randint(0, 880 - blot.width), max(0, round(index_y))))
            name = recipe.text_font or markers.choice(("teatr", "szeryfowy", "zawijasy", "retro", "gruby", "głupkowaty", "kursywa"))
            size = min(room * 0.72, 84, 760 / (load_font(name, 100).getlength(line) / 100))
            face = load_font(name, size)
            x, y = markers.uniform(10, 860 - face.getlength(line)), 25 + room * index
            ImageDraw.Draw(layer).text((x, y), line, font=face, fill=recipe.text_color or markers.choice(inks), stroke_width=max(2, round(size / 16)), stroke_fill="white")
        board.put("text", layer, 1000 if right else 600, dice.randint(1290, 1420))
    if recipe.decorations:
        for _ in range(markers.randint(3, 6)):
            board.put("", _marker(markers.randint(150, 480), markers.randint(80, 150), markers), markers.randint(300, 1300), markers.choice((640, 700, 2000, 2060)), markers.uniform(-4, 4))
    if title := board.title(("teatr", "zawijasy", "gruby", "retro"), 1380, 380, gap=1.1):
        color = board.color("title", "white", "black", "#ffe000")
        dark = sum(ImageColor.getrgb(color) if isinstance(color, str) else color) < 300
        place = 800, dice.choice((270, 330, 420)), dice.uniform(-3, 3)
        board.put("title", _colored(title.mask(0.045), "white" if dark else "black"), *place)
        board.put("title", _colored(title.mask(), color), *place)
    if recipe.extra:
        strip = Image.new("RGBA", (1300, 150))
        _write(strip, recipe.extra.replace("\n", "  "), board.dice("extra font").choice(("teatr", "zawijasy", "retro")), (10, 5, 1290, 145), 110, "white" if sum(frame) < 400 else "black", gap=1.2)
        plate = Image.new("RGBA", strip.size, frame)
        plate.alpha_composite(strip)
        board.put("extra", plate, 800, 2140)


@style("ksero", "czarno-białe ksero na kolorowym papierze, z paskami do odrywania na dole")
def _copy(board: Board) -> None:
    dice, recipe = board.dice("layout"), board.recipe
    paper = dice.choice(((255, 236, 60), (255, 150, 190), (150, 240, 130), (255, 170, 70), (245, 243, 235), (140, 200, 255)))
    board.start(W, H, "white")
    # kolejnosc pasow: tytul, zdjecie, tekst
    upper = dice.random() < 0.65
    title_y, photo_y, text_y = (290, 1010, 1690) if upper else (1130, 510, 1650)
    width, height = dice.randint(1150, 1500), 880 if upper else 820
    board.image.paste(board.background("ksero", size=(width, height)), ((W - width) // 2, photo_y - height // 2))
    for index in range(len(board.photos[:4])):
        x = (1080, 420, 800, 1290)[index] if dice.random() < 0.5 else (520, 1180, 800, 310)[index]
        board.photo(index, x, photo_y + dice.randint(-40, 140), (760, 560, 420, 380)[index], dice.uniform(-14, 14), default="ksero", frame=_bordered("white", 0.03))
    if recipe.text:
        note = Image.new("RGBA", (1420, 420))
        _write(note, recipe.text, board.text_font("maszyna", "terminal", "głupkowaty"), (10, 5, 1410, 415), 66, board.color("text", "black"), gap=1.2, center=dice.random() < 0.6)
        board.put("text", note, 800, text_y, dice.uniform(-1.5, 1.5))
    if title := board.title(("gruby", "maszyna", "wąski", "gotyk", "teatr"), 1440, 440):
        board.put("title", _colored(title.mask(), board.color("title", "black")), 800, title_y, dice.uniform(-4, 4))
    if recipe.decorations:
        noise = np.random.default_rng(dice.randrange(2**32))
        draw = ImageDraw.Draw(board.image)
        for x, y, size in zip(noise.integers(0, W, 500), noise.integers(0, H, 500), noise.exponential(2.2, 500)):
            draw.ellipse((x, y, x + size, y + size), fill="black")
        smudge = int(noise.integers(100, W - 100))
        draw.line((smudge, 0, smudge + 12, H), fill=(120, 120, 120), width=3)
    board.image = ImageChops.multiply(board.image, Image.new("RGB", (W, H), paper))
    if recipe.extra:
        _tear_strips(board, paper)


def _tear_strips(board: Board, paper: _Color) -> None:
    dice, count, height = board.dice("strips"), 9, 330
    strip = Image.new("RGB", (height, W // count), paper)
    _write(strip, board.recipe.extra, "maszyna", (16, 8, height - 16, strip.height - 8), 44, "black", gap=1.1)
    strip = strip.rotate(90, expand=True)
    torn = dice.sample(range(count), dice.randint(1, 4)) if board.recipe.decorations else []
    draw = ImageDraw.Draw(board.image)
    draw.rectangle((0, H - height, W, H), fill=paper)
    for index in range(count):
        left = index * W // count
        if index in torn:
            edge = [(left + step * W / count / 8, H - height + dice.randint(-14, 14)) for step in range(9)]
            draw.polygon([*edge, (left + W // count, H), (left, H)], fill=(40, 38, 36))
        else:
            board.image.paste(strip, (left, H - height))
        draw.line((left, H - height, left, H), fill="black", width=3)


@style("okup", "list z żądaniem okupu: litery wycięte z gazet, czerń i czerwień")
def _ransom(board: Board) -> None:
    dice, recipe = board.dice("layout"), board.recipe
    dark, light, middle = dice.choice((("black", "#ff2a2a", "#7a0008"), ("black", "#f0f0f0", "#6a6a6a"), ("#10002a", "#ffe600", "#a0003a")))
    base = board.background(NO_EFFECT)
    board.image = base if recipe.background_effect else ImageOps.colorize(ImageOps.autocontrast(base.convert("L"), cutoff=8), dark, light, middle)
    title_y = dice.choice((420, 480, 1180))
    for index in range(len(board.photos[:4])):
        x = 800 + (dice.choice((-1, 1)) * dice.randint(60, 220) if index == 0 else (0, -430, 430, 300)[index])
        y = (1230 if title_y < 900 else 520) + (0, 230, 260, -330)[index]
        board.photo(index, x, y, (920, 560, 560, 420)[index], dice.uniform(-13, 13), default=dice.choice(("ksero", "czarnobiałe")), frame=_bordered("#f4f0e6", 0.035))
    if recipe.decorations:
        _warning_tape(board)
    if recipe.text:
        font = board.text_font("maszyna", "terminal")
        face, lines = _fit_text(recipe.text, font, 1250, 480, 64, gap=1.7)
        layer = Image.new("RGBA", (1560, 640))
        y = 320 - (len(lines) - 1) * face.size * 0.85
        for line in filter(None, lines):
            strip = Image.new("RGB", (round(face.getlength(line)) + 50, round(face.size * 1.45)), "#f4f0e6")
            ImageDraw.Draw(strip).text((25, strip.height / 2), line, font=face, fill=board.color("text", "black"), anchor="lm")
            strip = strip.convert("RGBA").rotate(dice.uniform(-2.5, 2.5), Image.Resampling.BICUBIC, expand=True)
            layer.alpha_composite(strip, (max(0, round(780 - strip.width / 2 + dice.randint(-90, 90))), max(0, round(y - strip.height / 2))))
            y += face.size * 1.7
        board.put("text", layer, 790, 1770)
    if recipe.extra:
        note = Image.new("RGB", (1000, 170), (215, 0, 20))
        _write(note, recipe.extra.replace("\n", "  "), "wąski", (30, 10, 970, 160), 110, "white", gap=1.25)
        board.put("extra", note, dice.choice((580, 800, 1020)), 2130, dice.uniform(-4, 4))
    if recipe.title:
        _cut_letters(board, _split_title(recipe.title, 3), title_y)


def _warning_tape(board: Board) -> None:
    dice = board.dice("tape")
    draw = ImageDraw.Draw(board.image)
    for _ in range(dice.randint(2, 5)):
        y, tilt = dice.randint(300, H - 200), dice.randint(-400, 400)
        draw.line((-20, y, W + 20, y + tilt), fill=(255, 210, 0), width=74)
        for x in range(-20, W, 120):
            at = y + tilt * x / W
            draw.polygon([(x, at - 37), (x + 55, at - 37), (x + 20, at + 40), (x - 35, at + 40)], fill="black")


def _cut_letters(board: Board, lines: list[str], center_y: float) -> None:
    """Kazda litera z innej gazety."""
    dice = board.dice("letters")
    fonts = ("szeryfowy", "kursywa", "gruby", "wąski", "maszyna", "teatr")
    papers = (("#f4f0e6", "black"), ("black", "white"), ("#ffd400", "black"), ("#d8001a", "white"), ("#9fd8ff", "#10106a"), ("white", "#d8001a"))
    size = min(1420 / max(map(len, lines)), 720 / len(lines), 300)
    layer = Image.new("RGBA", (W, round(size * 1.1 * len(lines) + size)))
    for row, line in enumerate(lines):
        for index, char in enumerate(line):
            if char == " ":
                continue
            paper, ink = dice.choice(papers)
            char = char.upper() if dice.random() < 0.7 else char
            tile = Image.new("RGB", (round(size * dice.uniform(0.86, 1.05)), round(size * dice.uniform(1.0, 1.15))), paper)
            face = load_font(board.recipe.title_font or dice.choice(fonts), size * dice.uniform(0.78, 0.92))
            ImageDraw.Draw(tile).text((tile.width / 2, tile.height / 2), char, font=face, fill=board.recipe.title_color or ink, anchor="mm")
            tile = tile.convert("RGBA").rotate(dice.uniform(-9, 9), Image.Resampling.BICUBIC, expand=True)
            x = W / 2 + (index - (len(line) - 1) / 2) * size
            y = layer.height / 2 + (row - (len(lines) - 1) / 2) * size * 1.1 + dice.uniform(-0.06, 0.06) * size
            layer.alpha_composite(tile, (max(0, round(x - tile.width / 2)), max(0, round(y - tile.height / 2))))
    board.put("title", layer, W / 2, center_y)


@style("dyskoteka", "dyskoteka z 2003: lasery, kula lustrzana i chromowany tytuł")
def _disco(board: Board) -> None:
    dice, recipe = board.dice("layout"), board.recipe
    board.image = ImageEnhance.Brightness(board.background("dwukolor", "krzywe")).enhance(0.62)
    ball = dice.randint(280, 1320)
    if recipe.decorations:
        _lasers(board, ball)
    title_y, photo_y = dice.choice(((640, 1260), (1400, 850)))
    for index in range(len(board.photos[:4])):
        x, side = ((800, 960), (330, 560), (1280, 560), (800, 420))[index]
        board.photo(index, x + dice.randint(-120, 120), photo_y + (0, 190, 190, 350)[index], side, dice.uniform(-9, 9), default="saturacja", frame=_glow_frame)
    if recipe.decorations:
        board.put("", _disco_ball(dice.randint(330, 460), dice), ball, 215)
        _stars(board)
    if title := board.title(("neon", "teatr", "zaproszenie"), 1420, 430, gap=1.1):
        place = 800, title_y, dice.choice((0, 0, -7, 7))
        glow = title.mask(0.05).filter(ImageFilter.GaussianBlur(title.size * 0.09))
        board.put("title", _colored(glow, dice.choice(((255, 0, 190), (0, 140, 255), (140, 255, 0)))), *place)
        board.put("title", _colored(title.mask(0.03), (20, 0, 60)), *place)
        chrome = dice.choice((
            [(0, (235, 250, 255)), (0.46, (70, 130, 220)), (0.5, (15, 10, 60)), (0.54, (255, 170, 240)), (1, (255, 255, 255))],
            [(0, (255, 255, 190)), (0.46, (255, 150, 0)), (0.5, (90, 10, 0)), (0.54, (255, 210, 60)), (1, (255, 255, 230))],
        ))
        board.put("title", _colored(title.mask(), recipe.title_color) if recipe.title_color else _gradient(title.mask(), chrome), *place)
    if recipe.text:
        panel = Image.new("RGBA", (1360, 390), (10, 0, 40, 190))
        _write(panel, recipe.text, board.text_font("terminal", "szeryfowy", "kursywa"), (40, 25, 1320, 365), 62, board.color("text", "#7dfcff", "#ff9cf0", "#c8ff3c"), first=None if recipe.text_color else "#fff200", gap=1.3)
        board.put("text", panel, 800, 1840, dice.uniform(-2, 2))
    if recipe.extra:
        mask = Image.new("L", (1560, 190))
        _write(mask, recipe.extra.replace("\n", "  "), board.dice("extra font").choice(("teatr", "zaproszenie", "kursywa")), (30, 20, 1530, 170), 130, 255, gap=1.1)
        board.put("extra", _colored(mask.filter(ImageFilter.MaxFilter(15)), "#ff0090"), 800, 2140)
        board.put("extra", _colored(mask, "white"), 800, 2140)


def _lasers(board: Board, source: int) -> None:
    dice = board.dice("lasers")
    light = Image.new("RGB", board.image.size)
    draw = ImageDraw.Draw(light)
    for _ in range(dice.randint(9, 20)):
        end, spread = dice.randint(-900, W + 900), dice.randint(8, 70)
        color = dice.choice(((255, 0, 160), (0, 230, 255), (120, 255, 0), (150, 60, 255)))
        draw.polygon([(source, 210), (end - spread, H), (end + spread, H)], fill=tuple(part // 2 for part in color))
    board.image = ImageChops.screen(board.image, light.filter(ImageFilter.GaussianBlur(5)))


def _stars(board: Board) -> None:
    dice = board.dice("stars")
    draw = ImageDraw.Draw(board.image)
    for _ in range(34):
        x, y, reach = dice.randint(0, W), dice.randint(0, H), dice.randint(8, 46)
        draw.polygon([
            (x + (reach if turn % 2 == 0 else reach / 9) * math.cos(turn * math.pi / 4),
             y + (reach if turn % 2 == 0 else reach / 9) * math.sin(turn * math.pi / 4)) for turn in range(8)
        ], fill="white")


def _glow_frame(picture: Image.Image) -> Image.Image:
    """Miekko wygaszone brzegi."""
    mask = Image.new("L", picture.size)
    margin = min(picture.size) // 9
    ImageDraw.Draw(mask).rounded_rectangle((margin, margin, picture.width - margin, picture.height - margin), margin * 2, fill=255)
    picture = picture.convert("RGBA")
    picture.putalpha(mask.filter(ImageFilter.GaussianBlur(margin / 2)))
    return picture


@style("odpust", "odpustowy obrazek: złoto, promienie, róże i zdjęcie w owalnej ramie")
def _fair(board: Board) -> None:
    dice, recipe = board.dice("layout"), board.recipe
    board.image = board.background("sepia", "sepia", "dwukolor")
    center = dice.randint(500, 1100), dice.randint(850, 1200)
    rays = _rays((W, H), center, dice.randint(14, 34)).point(lambda value: value * 0.45).filter(ImageFilter.GaussianBlur(4))
    board.image.paste(dice.choice(((255, 214, 70), (255, 170, 200), (150, 215, 255))), (0, 0), rays)
    for index in range(len(board.photos[:4])):
        x, y, side = ((800, 1070, 1000), (270, 1330, 440), (1330, 1330, 440), (800, 1560, 380))[index]
        if index == 0:
            x, side = center[0], dice.randint(860, 1040)
        board.photo(index, x, y, side, dice.uniform(-5, 5), frame=_oval)
    velvet = dice.choice(((110, 0, 25), (0, 50, 30), (20, 20, 90)))
    gold = [(0, (255, 245, 170)), (0.45, (226, 160, 20)), (0.55, (150, 90, 0)), (1, (255, 225, 110))]
    if recipe.text:
        panel = Image.new("RGB", (1300, 370), velvet)
        draw = ImageDraw.Draw(panel)
        for inset, width in ((0, 12), (22, 4)):
            draw.rectangle((inset, inset, 1299 - inset, 369 - inset), outline=(230, 175, 50), width=width)
        _write(panel, recipe.text, board.text_font("kursywa", "szeryfowy"), (50, 35, 1250, 335), 58, board.color("text", (255, 236, 170)), first=None if recipe.text_color else "white")
        board.put("text", panel, 800, 1815, dice.uniform(-2, 2))
    if recipe.extra:
        ribbon = Image.new("RGBA", (1500, 190))
        draw = ImageDraw.Draw(ribbon)
        for shape in ([(0, 40), (230, 40), (230, 190), (0, 190), (70, 115)], [(1500, 40), (1270, 40), (1270, 190), (1500, 190), (1430, 115)]):
            draw.polygon(shape, fill=velvet)
        draw.rectangle((150, 0, 1350, 150), fill=(205, 10, 40), outline=(240, 190, 60), width=8)
        _write(ribbon, recipe.extra.replace("\n", "  "), "gotyk", (180, 15, 1320, 135), 96, "white", gap=1.15)
        board.put("extra", ribbon, 800, 2130)
    if recipe.decorations:
        roses = board.dice("roses")
        for _ in range(roses.randint(6, 12)):
            board.put("", _rose(roses.randint(190, 330), roses), roses.choice((110, 250, 1350, 1490)), roses.choice((120, 1600, 1750, 1900)) + roses.randint(-40, 40), roses.uniform(0, 360))
    if title := board.title(("gotyk", "kursywa", "teatr"), 1300, 420, gap=1.0):
        board.put("title", _colored(title.mask(0.06), (80, 0, 15)), 800 + title.size * 0.02, 290 + title.size * 0.02)
        board.put("title", _colored(title.mask(), recipe.title_color) if recipe.title_color else _gradient(title.mask(), gold), 800, 290)


def _oval(picture: Image.Image) -> Image.Image:
    """Zdjecie w zlotej owalnej ramie."""
    width, height = picture.size
    frame = max(6, max(width, height) // 24)
    result = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(result)
    for inset, color in ((0, (120, 70, 0)), (frame // 5, (250, 205, 80)), (frame // 2, (180, 115, 10)), (frame * 4 // 5, (255, 235, 150))):
        draw.ellipse((inset, inset, width - 1 - inset, height - 1 - inset), fill=color)
    mask = Image.new("L", picture.size)
    ImageDraw.Draw(mask).ellipse((frame, frame, width - 1 - frame, height - 1 - frame), fill=255)
    result.paste(picture, (0, 0), mask)
    return result


_CHOICES = {
    "style": STYLES, "title_font": FONTS, "text_font": FONTS,
    "background_effect": EFFECTS, "photo_effect": EFFECTS, "finish": EFFECTS,
}


# --- calosc ----------------------------------------------------------------------


def render(recipe: Recipe, pictures: list[Image.Image]) -> bytes:
    board = Board(recipe, pictures)
    STYLES[recipe.style][1](board)
    image = EFFECTS[recipe.finish or NO_EFFECT](board.image, recipe.strength, board.dice("finish"))
    buffer = io.BytesIO()
    for quality in (90, 75, 55):
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=quality)
        # discord bez boostow przyjmuje 10 MB
        if buffer.tell() < 8 * 1024 * 1024:
            break
    return buffer.getvalue()


def prepare(data: bytes) -> tuple[bytes, bool]:
    """Zdjecie zmniejszone do zapisania (z gifa pierwsza klatka) i czy ma wyciete tlo."""
    picture = ImageOps.exif_transpose(_open(data)).convert("RGBA")
    picture.thumbnail((_STORED_SIDE, _STORED_SIDE))
    low, _high = picture.getchannel("A").getextrema()
    cut = low < 128 and picture.getchannel("A").getbbox() is not None
    picture = picture.crop(picture.getchannel("A").getbbox()) if cut else _on_white(picture)
    buffer = io.BytesIO()
    picture.save(buffer, "WEBP", quality=92)
    return buffer.getvalue(), cut


def assign(recipe: Recipe, cut: list[bool]) -> Recipe:
    """Domyslne role: pierwsze zdjecie z tlem idzie na tlo, reszta to wklejki."""
    background = next((number for number, is_cut in enumerate(cut, 1) if not is_cut), 0)
    return replace(recipe, background=background, photos=tuple(n for n in range(1, len(cut) + 1) if n != background)[:4])


class Posters:
    """Kazdy plakat ma katalog ze zdjeciami i lista wersji przepisu, dzieki czemu poprawki dzialaja tez po restarcie."""

    def __init__(self, directory: Path, keep: int = 60) -> None:
        self.directory = directory
        self.keep = keep

    def _state(self, poster_id: str) -> dict[str, Any] | None:
        try:
            return json.loads((self.directory / poster_id / "plakat.json").read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def _save(self, poster_id: str, state: dict[str, Any]) -> None:
        path = self.directory / poster_id / "plakat.json"
        fresh = path.with_suffix(".tmp")
        fresh.write_text(json.dumps(state, ensure_ascii=False), "utf-8")
        fresh.replace(path)

    def create(self, poster_id: str, author_id: int, guild_id: int, pictures: list[tuple[bytes, bool]]) -> None:
        folder = self.directory / poster_id
        folder.mkdir(parents=True)
        self._save(poster_id, {"people": [], "guild": guild_id, "cut": [], "versions": []})
        self.add_pictures(poster_id, author_id, pictures)
        self._prune()

    def add_pictures(self, poster_id: str, author_id: int, pictures: list[tuple[bytes, bool]]) -> int:
        """Dopisuje zdjecia, o ile jest miejsce; zwraca, ile ich teraz jest."""
        state = self._state(poster_id)
        state["people"] = sorted({*state["people"], author_id})
        for data, is_cut in pictures[:MAX_PICTURES - len(state["cut"])]:
            state["cut"].append(is_cut)
            (self.directory / poster_id / f"{len(state['cut'])}.webp").write_bytes(data)
        self._save(poster_id, state)
        return len(state["cut"])

    def cut(self, poster_id: str) -> list[bool]:
        return self._state(poster_id)["cut"]

    def get(self, poster_id: str, version: int, guild_id: int) -> tuple[Recipe, int | None] | None:
        """Przepis i numer wersji, z ktorej powstal; None, gdy plakat jest z innego serwera albo go juz nie ma."""
        state = self._state(poster_id)
        if state is None or state["guild"] != guild_id or not 0 <= version < len(state["versions"]):
            return None
        saved = dict(state["versions"][version])
        parent = saved.pop("parent")
        known = {field.name for field in fields(Recipe)}
        return Recipe().changed({key: value for key, value in saved.items() if key in known}, len(state["cut"])), parent

    def add_version(self, poster_id: str, recipe: Recipe, parent: int | None) -> int:
        state = self._state(poster_id)
        state["versions"].append({**asdict(recipe), "parent": parent})
        self._save(poster_id, state)
        return len(state["versions"]) - 1

    def render(self, poster_id: str, recipe: Recipe) -> bytes:
        pictures = []
        for number in range(1, len(self.cut(poster_id)) + 1):
            with Image.open(self.directory / poster_id / f"{number}.webp") as picture:
                pictures.append(picture.convert("RGBA" if picture.mode == "RGBA" else "RGB"))
        return render(recipe, pictures)

    def _folders(self) -> list[Path]:
        return [path for path in self.directory.iterdir() if path.is_dir()] if self.directory.is_dir() else []

    def _delete(self, folder: Path) -> None:
        for path in folder.iterdir():
            path.unlink(missing_ok=True)
        folder.rmdir()

    def _prune(self) -> None:
        folders = sorted(self._folders(), key=lambda path: path.stat().st_mtime, reverse=True)
        for folder in folders[self.keep:]:
            self._delete(folder)

    def forget_user(self, user_id: int) -> int:
        """Kasuje plakaty, ktore ta osoba zamowila albo do ktorych dolozyla zdjecie."""
        doomed = [folder for folder in self._folders() if user_id in (self._state(folder.name) or {}).get("people", ())]
        for folder in doomed:
            self._delete(folder)
        return len(doomed)
