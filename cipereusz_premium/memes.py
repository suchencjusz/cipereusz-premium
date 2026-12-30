"""Skladanie memow: bialy pasek z tekstem u gory, obrazek (albo gif) pod spodem, na zyczenie przysmazony."""

from __future__ import annotations

import io
import math
import random
import re
import unicodedata
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFont, ImageOps, ImageSequence

_FONT_DIR = Path(__file__).parent / "fonts"
# wszystkie maja polskie znaki; opis czyta model, gdy dobiera font
FONTS = {
    "anton": ("Anton-Regular.ttf", "klasyczny mem"),
    "bangers": ("Bangers-Regular.ttf", "krzyk i akcja"),
    "comic": ("ComicNeue-Bold.ttf", "głupkowaty"),
    "lobster": ("Lobster-Regular.ttf", "fałszywa elegancja"),
    "pixel": ("PressStart2P-Regular.ttf", "gry"),
}
DEFAULT_FONT = "anton"
ANIMATIONS = ("brak", "trzesienie", "zoom", "obrot", "disco")
# opis czyta model, gdy dobiera efekt
EFFECTS = {
    "brak": "zwykły obrazek",
    "smazony": "deep fried: ostra saturacja i kontrast",
    "spalony": "przepalony do granic, prawie nic nie widać",
    "przester": "rozjechane kolory i poszarpane pasy",
}
FORMATS = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp", "GIF": "gif", "BMP": "bmp"}

MEME_MAX_CHARS = 160
# discord bez boostow przyjmuje 10 MB
MEME_MAX_BYTES = 8 * 1024 * 1024
_MAX_PIXELS = 40_000_000
# wieksze gify zostaja nieruchome, inaczej mielilyby sie minutami
_MAX_GIF_PIXELS = 300_000_000
_MAX_FRAMES = 60
_MIN_WIDTH = 320


def _open(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data), formats=tuple(FORMATS))
    if image.width * image.height > _MAX_PIXELS:
        raise ValueError(f"za duzy obrazek: {image.width}x{image.height}")
    return image


def _flat(image: Image.Image) -> Image.Image:
    """Klatka jako RGB, przezroczystosc na bialym tle, obrot z EXIF uwzgledniony."""
    image = ImageOps.exif_transpose(image).convert("RGBA")
    background = Image.new("RGBA", image.size, "white")
    background.alpha_composite(image)
    return background.convert("RGB")


def check_image(data: bytes) -> tuple[str, bool]:
    """Rozszerzenie i czy animowany; blad, gdy to nie jest obrazek, ktory umiemy otworzyc."""
    image = _open(data)
    image.load()
    return FORMATS[str(image.format)], getattr(image, "n_frames", 1) > 1


def thumbnail(data: bytes, size: int = 768) -> bytes:
    """Mniejszy jpeg (pierwsza klatka) dla modelu, ktory opisuje obrazek."""
    image = _flat(_open(data))
    image.thumbnail((size, size))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=85)
    return buffer.getvalue()


def clean_meme_text(text: str) -> str:
    """Bez emoji i niewidocznych znakow (fonty ich nie maja, wyszlyby kwadraty)."""
    kept = "".join(
        char if unicodedata.category(char) not in {"So", "Sk", "Cs", "Co", "Cn", "Cf", "Cc", "Mn"} else " "
        for char in unicodedata.normalize("NFC", text)
    )
    text = re.sub(r"\s+", " ", kept.replace("*", "")).strip().strip("\"„”").strip()
    if len(text) > MEME_MAX_CHARS:
        text = text[:MEME_MAX_CHARS].rsplit(" ", 1)[0]
    return text


def parse_meme_line(line: str) -> tuple[str, str, str, str]:
    """"font | animacja | efekt | tekst" od modelu; nieznane albo pominiete to po prostu domyslne."""
    parts = [part.strip() for part in line.split("|")]
    count = 3 if len(parts) > 3 and parts[2].lower() in EFFECTS else min(2, len(parts) - 1)
    head, text = parts[:count], " ".join(parts[count:])
    names = [part.lower() for part in head]
    font = next((name for name in names if name in FONTS), DEFAULT_FONT)
    animation = next((name for name in names if name in ANIMATIONS), "brak")
    effect = next((name for name in names if name in EFFECTS and name != "brak"), "brak")
    return font, animation, effect, text


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: float) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if font.getlength(candidate) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
        # slowo szersze niz pasek trzeba polamac
        while font.getlength(word) > width and len(word) > 1:
            cut = next((i for i in range(len(word) - 1, 1, -1) if font.getlength(word[:i]) <= width), 1)
            lines.append(word[:cut])
            word = word[cut:]
        current = word
    return [*lines, current] if current else lines


def _header(text: str, font_name: str, width: int) -> Image.Image:
    path = _FONT_DIR / FONTS.get(font_name, FONTS[DEFAULT_FONT])[0]
    usable = width * 0.92
    size = max(16, width // 8)
    while True:
        font = ImageFont.truetype(path, size)
        lines = _wrap(text, font, usable)
        widest_word = max(font.getlength(word) for word in text.split())
        if size <= 14 or (len(lines) <= 4 and widest_word <= usable):
            break
        size -= 2

    line_height = sum(font.getmetrics())
    padding = size // 2
    header = Image.new("RGB", (width, line_height * len(lines) + padding * 2), "white")
    draw = ImageDraw.Draw(header)
    for index, line in enumerate(lines):
        draw.text((width / 2, padding + index * line_height), line, font=font, fill="black", anchor="ma")
    return header


def _fit(size: tuple[int, int], max_width: int) -> tuple[int, int]:
    scale = min(max_width / size[0], max_width * 1.25 / size[1])
    return max(1, round(size[0] * scale)), max(1, round(size[1] * scale))


def _jpeg(picture: Image.Image, quality: int) -> Image.Image:
    """Zapisany i otwarty jeszcze raz, zeby zlapal kwadraty po kompresji."""
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=quality)
    return Image.open(buffer).convert("RGB")


def _fry(picture: Image.Image, color: float, contrast: float, sharpness: float, noise: float, quality: int) -> Image.Image:
    size = picture.size
    picture = _jpeg(picture.resize((max(1, size[0] // 2), max(1, size[1] // 2))), quality).resize(size)
    picture = ImageEnhance.Color(picture).enhance(color)
    picture = ImageEnhance.Contrast(picture).enhance(contrast)
    # cieplej: wiecej czerwieni, mniej niebieskiego
    red, green, blue = picture.split()
    picture = Image.merge("RGB", (red.point(lambda v: min(255, v * 1.15)), green, blue.point(lambda v: v * 0.8)))
    grain = Image.effect_noise(size, noise).convert("RGB")
    picture = ImageChops.add(picture, grain, offset=-128)
    return _jpeg(ImageEnhance.Sharpness(picture).enhance(sharpness), quality)


def _glitch(picture: Image.Image, rng: random.Random | None = None) -> Image.Image:
    rng = rng or random.Random()
    width, height = picture.size
    shift = max(2, width // 40)
    picture = ImageEnhance.Contrast(ImageEnhance.Color(picture).enhance(2.2)).enhance(1.5)
    red, green, blue = picture.split()
    picture = Image.merge("RGB", (ImageChops.offset(red, shift, 0), green, ImageChops.offset(blue, -shift, 0)))
    for _ in range(9):
        top = rng.randrange(height)
        bottom = min(height, top + rng.randint(1, max(1, height // 12)))
        band = picture.crop((0, top, width, bottom))
        picture.paste(ImageChops.offset(band, rng.randint(-width // 6, width // 6), 0), (0, top))
    return picture


def _apply(picture: Image.Image, effect: str) -> Image.Image:
    if effect == "smazony":
        return _fry(picture, color=3.5, contrast=1.8, sharpness=6, noise=18, quality=18)
    if effect == "spalony":
        return _fry(ImageOps.posterize(picture, 3), color=8, contrast=3.5, sharpness=15, noise=45, quality=6)
    if effect == "przester":
        return _glitch(picture)
    return picture


def _animate(picture: Image.Image, animation: str, index: int, count: int) -> Image.Image:
    width, height = picture.size
    phase = index / count
    if animation == "obrot":
        return picture.rotate(-360 * phase, resample=Image.Resampling.BILINEAR, fillcolor="white")
    if animation == "disco":
        hue, saturation, value = picture.convert("HSV").split()
        shift = round(256 * phase)
        hue = hue.point([(level + shift) % 256 for level in range(256)])
        saturation = saturation.point([min(255, level + 60) for level in range(256)])
        return Image.merge("HSV", (hue, saturation, value)).convert("RGB")
    if animation in {"zoom", "trzesienie"}:
        zoom = 1.12 if animation == "trzesienie" else 1 + 0.8 * phase
        crop_width, crop_height = width / zoom, height / zoom
        x, y = (width - crop_width) / 2, (height - crop_height) / 2
        if animation == "trzesienie":
            x += x * math.sin(index * 2.4)
            y += y * math.cos(index * 3.7)
        return picture.resize(picture.size, Image.Resampling.BILINEAR, box=(x, y, x + crop_width, y + crop_height))
    return picture


def _frames(image: Image.Image, size: tuple[int, int], animation: str) -> tuple[list[Image.Image], list[int]]:
    total = getattr(image, "n_frames", 1)
    if image.width * image.height * total > _MAX_GIF_PIXELS:
        total = 1
    if total == 1:
        image.seek(0)
        picture = _flat(image).resize(size, Image.Resampling.LANCZOS)
        if animation == "brak":
            return [picture], [0]
        count = 20
        return [_animate(picture, animation, index, count) for index in range(count)], [60] * count

    step = math.ceil(total / _MAX_FRAMES)
    count = math.ceil(total / step)
    pictures: list[Image.Image] = []
    durations: list[int] = []
    for index, frame in enumerate(ImageSequence.Iterator(image)):
        duration = max(20, int(frame.info.get("duration") or 100))
        if index % step:
            # pominieta klatka oddaje swoj czas poprzedniej, tempo gifa zostaje
            durations[-1] += duration
            continue
        picture = _flat(frame).resize(size, Image.Resampling.BILINEAR)
        pictures.append(_animate(picture, animation, len(pictures), count))
        durations.append(duration)
    return pictures, durations


def render_meme(
    data: bytes, text: str, font: str = DEFAULT_FONT, animation: str = "brak", effect: str = "brak"
) -> tuple[bytes, str]:
    """Gotowy mem i nazwa pliku. Gif wejsciowy zostaje gifem, a animacja robi gif z kazdego obrazka.

    Bez tekstu przechodzi tylko obrazek z efektem, wtedy bez bialego paska.
    """
    text = clean_meme_text(text)
    animation = animation if animation in ANIMATIONS else "brak"
    effect = effect if effect in EFFECTS else "brak"
    if not text and effect == "brak":
        raise ValueError("mem bez tekstu")

    source = _open(data)
    moving = animation != "brak" or getattr(source, "n_frames", 1) > 1
    upright = source.size if getattr(source, "n_frames", 1) > 1 else ImageOps.exif_transpose(source).size
    # ziarno zle sie pakuje w gifie, wiec z efektem od razu mniejszy
    sizes = (800,) if not moving else (480, 360, 260) if effect == "brak" else (360, 260)
    for max_width in sizes:
        size = _fit(upright, max_width)
        pictures, durations = _frames(_open(data), size, animation)
        width = max(size[0], _MIN_WIDTH)
        header = _header(text, font, width) if text else None
        top = header.height if header is not None else 0
        memes = []
        for picture in pictures:
            meme = Image.new("RGB", (width, top + size[1]), "white")
            if header is not None:
                meme.paste(header, (0, 0))
            meme.paste(_apply(picture, effect), ((width - size[0]) // 2, top))
            memes.append(meme)

        buffer = io.BytesIO()
        if len(memes) == 1:
            memes[0].save(buffer, "JPEG", quality=92, subsampling=0)
            return buffer.getvalue(), "mem.jpg"
        memes[0].save(buffer, "GIF", save_all=True, append_images=memes[1:], duration=durations, loop=0)
        if buffer.tell() <= MEME_MAX_BYTES:
            return buffer.getvalue(), "mem.gif"
    raise ValueError("gif za duzy na discorda")
