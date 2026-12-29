"""Masakrowanie obrazkow od reki i dziwadla rysowane z niczego: stwory i sny."""

from __future__ import annotations

import colorsys
import io
import math
import random
from typing import Callable

import numpy as np
from PIL import Image, ImageDraw

from .memes import _apply, _fit, _flat, _open
from .text import fold

_WIDTH = 800
# przy cienszych paskach efekty nie maja na czym pracowac
_MIN_SIDE = 64
_SIZE = 640
_INK = (12, 12, 12)


def _grid(height: int, width: int) -> tuple[np.ndarray, np.ndarray]:
    y, x = np.mgrid[0:height, 0:width].astype(np.float32)
    return y, x


def _sample(pixels: np.ndarray, y: np.ndarray, x: np.ndarray) -> Image.Image:
    """Obrazek zlozony z pikseli spod podanych wspolrzednych, poza brzegiem powtarza sie brzeg."""
    height, width = pixels.shape[:2]
    return Image.fromarray(pixels[np.clip(y, 0, height - 1).astype(np.intp), np.clip(x, 0, width - 1).astype(np.intp)])


# --- efekty --------------------------------------------------------------------


def _swirl(picture: Image.Image, rng: random.Random) -> Image.Image:
    width, height = picture.size
    y, x = _grid(height, width)
    center_y, center_x = height / 2, width / 2
    dy, dx = y - center_y, x - center_x
    near = np.clip(1 - np.hypot(dx, dy) / (min(width, height) * 0.62), 0, 1)
    angle = rng.choice((-1, 1)) * rng.uniform(4.5, 7) * near**2
    sin, cos = np.sin(angle), np.cos(angle)
    return _sample(np.asarray(picture), center_y + dx * sin + dy * cos, center_x + dx * cos - dy * sin)


def _melt(picture: Image.Image, rng: random.Random) -> Image.Image:
    width, height = picture.size

    def drips(count: int) -> np.ndarray:
        return np.interp(np.linspace(0, count, width), np.arange(count + 1), [rng.random() for _ in range(count + 1)])

    length = (drips(46) ** 2 * 0.75 + drips(13) * 0.35) * height * 0.62
    y, x = _grid(height, width)
    start = height * 0.22
    return _sample(np.asarray(picture), y - length * np.clip((y - start) / (height - start), 0, 1) ** 0.75, x)


def _fisheye(picture: Image.Image, rng: random.Random) -> Image.Image:
    width, height = picture.size
    y, x = _grid(height, width)
    center_y, center_x = height / 2, width / 2
    dy, dx = y - center_y, x - center_x
    distance = np.hypot(dx / center_x, dy / center_y)
    squeeze = np.where(distance < 1, 0.9 * distance**0.95 + 0.1 * distance, 1)
    return _sample(np.asarray(picture), center_y + dy * squeeze, center_x + dx * squeeze)


def _kaleidoscope(picture: Image.Image, rng: random.Random) -> Image.Image:
    width, height = picture.size
    y, x = _grid(height, width)
    dy, dx = y - height / 2, x - width / 2
    slice_angle = 2 * math.pi / rng.choice((6, 8, 10))
    angle = np.abs(np.arctan2(dy, dx) % slice_angle - slice_angle / 2) + rng.uniform(0, 2 * math.pi)
    radius = np.hypot(dx, dy) * 0.8
    y = height * rng.uniform(0.3, 0.7) + radius * np.sin(angle)
    x = width * rng.uniform(0.3, 0.7) + radius * np.cos(angle)
    # za brzegiem odbicie, a nie rozmazany ostatni piksel
    return _sample(
        np.asarray(picture),
        np.abs((y + height) % (2 * height) - height),
        np.abs((x + width) % (2 * width) - width),
    )


def _well(picture: Image.Image, rng: random.Random) -> Image.Image:
    """Obrazek w obrazku, coraz mniejszy i coraz bardziej obrocony."""
    width, height = picture.size
    turn = rng.choice((-1, 1)) * rng.randint(7, 15)
    result = picture.copy()
    for depth in range(1, 9):
        scale = 0.76**depth
        smaller = picture.resize((max(2, round(width * scale)), max(2, round(height * scale)))).convert("RGBA")
        smaller = smaller.rotate(turn * depth, expand=True, resample=Image.Resampling.BICUBIC)
        result.paste(smaller, ((width - smaller.width) // 2, (height - smaller.height) // 2), smaller)
    return result


def _eyes(picture: Image.Image, rng: random.Random) -> Image.Image:
    result = picture.copy()
    draw = ImageDraw.Draw(result)
    width, height = picture.size
    side = min(width, height)
    eyes: list[tuple[int, int, int]] = []
    for _ in range(900):
        radius = rng.randint(max(3, side // 36), max(4, side // 9))
        x, y = rng.randint(radius, width - radius), rng.randint(radius, height - radius)
        if any(math.hypot(x - a, y - b) <= radius + r + 2 for a, b, r in eyes):
            continue
        eyes.append((x, y, radius))
        _circle(draw, x, y, radius, "white", max(1, radius // 10))
        look = rng.uniform(0, 2 * math.pi)
        x, y = x + radius * 0.45 * math.cos(look), y + radius * 0.45 * math.sin(look)
        _circle(draw, x, y, radius * 0.42, _INK)
        _circle(draw, x - radius * 0.2, y - radius * 0.2, radius * 0.13, "white")
        if len(eyes) == 38:
            break
    return result


def _circle(draw: ImageDraw.ImageDraw, x: float, y: float, radius: float, fill: object, outline: int = 0) -> None:
    box = (x - radius, y - radius, x + radius, y + radius)
    draw.ellipse(box, fill=fill, outline=_INK if outline else None, width=outline)


def _sort(picture: Image.Image, rng: random.Random) -> Image.Image:
    """Kazda kolumna pocieta na ciemnych pikselach, a miedzy nimi ulozona od najjasniejszego."""
    pixels = np.asarray(picture).transpose(1, 0, 2).copy()
    light = np.asarray(picture.convert("L")).T.astype(int)
    dark = np.percentile(light, rng.uniform(15, 30))
    for column, levels in zip(pixels, light):
        cuts = [0, *np.flatnonzero(levels < dark), len(levels)]
        for start, end in zip(cuts, cuts[1:]):
            if end - start > 6:
                column[start:end] = column[start:end][np.argsort(-levels[start:end], kind="stable")]
    return Image.fromarray(pixels.transpose(1, 0, 2))


def _corrupt(picture: Image.Image, rng: random.Random) -> Image.Image:
    """Jpeg z podmienionymi bajtami: przesuniete pasy i zle kolory."""
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=35, subsampling=0)
    clean = buffer.getvalue()
    # dane obrazka zaczynaja sie za naglowkiem SOS
    start = clean.index(b"\xff\xda") + 14
    first = start + (len(clean) - start) // 10
    original = np.asarray(picture).astype(int)
    result = None
    for _ in range(30):
        data = bytearray(clean)
        for _ in range(14):
            position = rng.randrange(first, len(data) - 4)
            # 255 zaczyna znacznik, zepsuty konczylby obrazek
            if 255 not in data[position - 1:position + 2]:
                data[position] = rng.randrange(1, 255)
        try:
            broken = Image.open(io.BytesIO(data), formats=("JPEG",)).convert("RGB")
        except OSError:
            continue
        result = broken
        if np.abs(np.asarray(broken) - original).mean() > 38:
            break
    # w malym albo gladkim obrazku bywa za malo danych do zepsucia
    return result if result is not None else _apply(picture, "przester")


Effect = Callable[[Image.Image, random.Random], Image.Image]
EFFECTS: dict[str, Effect] = {
    "wir": _swirl,
    "topienie": _melt,
    "rybie-oko": _fisheye,
    "kalejdoskop": _kaleidoscope,
    "studnia": _well,
    "oczy": _eyes,
    "sortowanie": _sort,
    "zepsuty-plik": _corrupt,
    "smażenie": lambda picture, rng: _apply(picture, "smazony"),
    "spalenie": lambda picture, rng: _apply(picture, "spalony"),
    "przester": lambda picture, rng: _apply(picture, "przester"),
}


def _save(picture: Image.Image) -> bytes:
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=92, subsampling=0)
    return buffer.getvalue()


def wreck(data: bytes, effect: str, rng: random.Random) -> bytes:
    """Obrazek (z gifa pierwsza klatka) po efekcie, jako jpeg. Blad, gdy pliku nie da sie odczytac."""
    image = _open(data)
    image.thumbnail((2 * _WIDTH, 2 * _WIDTH))
    picture = _flat(image)
    width, height = _fit(picture.size, _WIDTH)
    picture = picture.resize((max(_MIN_SIDE, width), max(_MIN_SIDE, height)), Image.Resampling.LANCZOS)
    return _save(EFFECTS[effect](picture, rng))


# --- dziwadla ------------------------------------------------------------------


def dream(rng: random.Random) -> bytes:
    """Mala siec neuronowa z losowymi wagami zamienia polozenie piksela na kolor."""
    noise = np.random.default_rng(rng.randrange(2**32))

    def weights(inputs: int, outputs: int, scale: float) -> np.ndarray:
        return noise.normal(scale=scale, size=(inputs, outputs)).astype(np.float32)

    side = _SIZE // 2
    y, x = (axis / side * 2 - 1 for axis in _grid(side, side))
    if rng.random() < 0.5:
        x = np.abs(x)
    values = np.stack([x * 1.4, y * 1.4, np.hypot(x, y) * 1.6, np.ones_like(x)], -1).reshape(-1, 4)
    for layer in range(5):
        values = np.tanh(values @ weights(values.shape[1], 14, 0.62 if layer else 1.1))
    values = np.sin(values @ weights(14, 3, 1.5) + noise.uniform(0, 6, 3).astype(np.float32))
    pixels = ((values.reshape(side, side, 3) + 1) / 2 * 255).astype(np.uint8)
    return _save(Image.fromarray(pixels).resize((_SIZE, _SIZE), Image.Resampling.BICUBIC))


def creature(word: str) -> bytes:
    """Symetryczny stwor z oczami i zebami; to samo slowo to zawsze ten sam stwor."""
    rng = random.Random(fold(word).strip())
    noise = np.random.default_rng(rng.randrange(2**32))
    half = _SIZE // 2
    hue = rng.random()

    def color(shift: float, saturation: float, value: float) -> np.ndarray:
        return np.array(colorsys.hsv_to_rgb((hue + shift) % 1, saturation, value), np.float32) * 255

    # cialo to zlane ze soba kule, odbite w pionowej osi
    y, x = (axis / _SIZE * 2 - 1 for axis in _grid(_SIZE, _SIZE))
    body = 0.09 / (x**2 + y**2 + 0.02)
    for _ in range(9):
        ball_x, ball_y, radius = noise.uniform(0, 0.5), noise.uniform(-0.55, 0.6), noise.uniform(0.12, 0.27)
        body += radius**2 / ((np.abs(x) - ball_x) ** 2 + (y - ball_y) ** 2 + 0.004)
    grain = Image.fromarray(noise.integers(0, 255, (40, 20), dtype=np.uint8))
    skin = np.asarray(grain.resize((half, _SIZE), Image.Resampling.BICUBIC)).astype(np.float32) / 255
    skin = np.concatenate([skin[:, ::-1], skin], 1)
    body += (skin - 0.5) * 1.1

    edge = 1.9
    depth = np.clip((body - edge) / 2.5, 0, 1)[..., None]
    pixels = color(0.12, 0.85, 0.6) * (1 - depth) + color(0, 0.75, 0.95) * depth
    pixels = np.where((np.sin(skin * 26) > 0.72)[..., None], color(0.33, 0.7, 0.95), pixels)
    pixels = np.where((body < edge + 0.22)[..., None], 12, pixels)
    background = color(0.5, 0.35, 0.22) * (1.3 - 0.6 * np.hypot(x, y))[..., None]
    picture = Image.fromarray(np.where((body > edge)[..., None], pixels, background).clip(0, 255).astype(np.uint8))

    draw = ImageDraw.Draw(picture)
    # miejsca na oczy: prawa polowa ciala, nie za nisko, lewa jest odbiciem
    places = np.argwhere(body[:round(_SIZE * 0.62), half:] > edge + 0.7)
    eyes: list[tuple[int, int, int]] = []
    for _ in range(rng.randint(2, 5) if len(places) else 0):
        for _ in range(40):
            eye_y, eye_x = (int(value) for value in places[rng.randrange(len(places))])
            radius = rng.randint(14, 44)
            if eye_x > radius and all(math.hypot(eye_x - a, eye_y - b) > radius + r for a, b, r in eyes):
                eyes.append((eye_x, eye_y, radius))
                break
    for eye_x, eye_y, radius in eyes:
        pupil = radius * 0.45
        for center in (half + eye_x, half - eye_x):
            _circle(draw, center, eye_y, radius, "white", 4)
            draw.ellipse((center - pupil, eye_y - pupil * 1.4, center + pupil, eye_y + pupil * 1.4), fill=_INK)

    mouth = max((eye_y for _, eye_y, _ in eyes), default=half) + 70
    width = rng.randint(60, 130)
    draw.chord((half - width, mouth - 45, half + width, mouth + 55), 0, 180, fill=(30, 5, 15), outline=_INK, width=4)
    count = rng.randint(4, 8)
    tooth = width * 1.72 / count
    for index in range(count):
        left = half - width * 0.86 + index * tooth
        draw.polygon([(left, mouth + 6), (left + tooth, mouth + 6), (left + tooth / 2, mouth + 30)], fill="white")
    return _save(picture)
