"""Ewolucja obrazkow: szesc obrazkow z serwera, a dzieci maja te, ktore dostaly najwiecej reakcji.

Obrazek z najwieksza liczba glosow przechodzi dalej bez zmian razem z drugim najlepszym, z par najlepszych powstaja
skrzyzowane i zmutowane dzieci, a ostatnie miejsce (poza finalem) dostaje nowy obrazek z archiwum, zeby bylo z czego krzyzowac.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from .memes import _apply, _flat, _open

POPULATION = 6
SURVIVORS = 2
# tyle glosowan, potem koniec i zwyciezca
GENERATIONS = 5
SIZE = 512
_COLUMNS = 3
_GAP = 10
_MUTATION_CHANCE = 0.7
_INK = (20, 20, 24)
_FONT = Path(__file__).with_name("fonts") / "Anton-Regular.ttf"


@dataclass(slots=True)
class Creature:
    file: str
    about: str
    # numer obrazka z archiwum -> jaka czesc z niego pochodzi, razem 1
    blood: dict[int, float]


@dataclass(slots=True)
class Ranked:
    creature: Creature
    # numer w swoim pokoleniu, od 1
    number: int
    votes: int


# --- krzyzowanie: b wchodzi do a -----------------------------------------------


def _blobs(a: Image.Image, b: Image.Image, rng: random.Random) -> Image.Image:
    noise = Image.frombytes("L", (5, 5), rng.randbytes(25)).resize(a.size, Image.Resampling.BICUBIC)
    # ostra, ale nie poszarpana granica plam
    return Image.composite(b, a, ImageOps.autocontrast(noise).point([max(0, min(255, (v - 118) * 13)) for v in range(256)]))


def _colors(a: Image.Image, b: Image.Image, rng: random.Random) -> Image.Image:
    """Ksztalty z a, kolory z b."""
    light = a.convert("YCbCr").getchannel(0)
    _, blue, red = b.filter(ImageFilter.BoxBlur(12)).convert("YCbCr").split()
    return Image.merge("YCbCr", (light, blue, red)).convert("RGB")


def _stripes(a: Image.Image, b: Image.Image, rng: random.Random) -> Image.Image:
    mask = Image.new("L", a.size, 0)
    draw = ImageDraw.Draw(mask)
    width = SIZE // rng.choice((6, 8, 10))
    for start in range(0, SIZE, 2 * width):
        draw.rectangle((start, 0, start + width - 1, SIZE), fill=255)
    return Image.composite(b, a, mask if rng.random() < 0.5 else mask.transpose(Image.Transpose.ROTATE_90))


def _window(a: Image.Image, b: Image.Image, rng: random.Random) -> Image.Image:
    """Cale b w owalu na srodku a."""
    size = round(SIZE * rng.uniform(0.5, 0.68))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((4, 4, size - 4, size - 4), fill=255)
    child, corner = a.copy(), (SIZE - size) // 2
    child.paste(b.resize((size, size)), (corner, corner), mask.filter(ImageFilter.BoxBlur(3)))
    return child


def _shadows(a: Image.Image, b: Image.Image, rng: random.Random) -> Image.Image:
    """b przeswituje przez ciemne miejsca a."""
    mask = ImageOps.equalize(a.convert("L")).point([max(0, min(255, (140 - v) * 6)) for v in range(256)])
    return Image.composite(b, a, mask)


# --- mutacje -------------------------------------------------------------------


def _mirror(picture: Image.Image, rng: random.Random) -> Image.Image:
    if rng.random() < 0.5:
        picture = ImageOps.mirror(picture)
    half = picture.crop((0, 0, SIZE // 2, SIZE))
    picture.paste(ImageOps.mirror(half), (SIZE // 2, 0))
    return picture


def _zoom(picture: Image.Image, rng: random.Random) -> Image.Image:
    side = SIZE * rng.uniform(0.45, 0.65)
    x, y = (rng.uniform(0.2, 0.8) * (SIZE - side) for _ in range(2))
    return picture.resize(picture.size, Image.Resampling.BICUBIC, box=(x, y, x + side, y + side))


def _hue(picture: Image.Image, rng: random.Random) -> Image.Image:
    shift = rng.randint(60, 196)
    hue, saturation, value = picture.convert("HSV").split()
    return Image.merge("HSV", (hue.point([(v + shift) % 256 for v in range(256)]), saturation, value)).convert("RGB")


def _waves(picture: Image.Image, rng: random.Random) -> Image.Image:
    lines = np.arange(SIZE)
    shifts = np.round(SIZE / 18 * np.sin(lines * 2 * math.pi * rng.uniform(2, 5) / SIZE)).astype(int)
    columns = (lines[None, :] + shifts[:, None]) % SIZE
    return Image.fromarray(np.asarray(picture)[lines[:, None], columns])


def _pixels(picture: Image.Image, rng: random.Random) -> Image.Image:
    side = rng.choice((32, 48, 64))
    return picture.resize((side, side), Image.Resampling.BOX).resize(picture.size, Image.Resampling.NEAREST)


def _tiles(picture: Image.Image, rng: random.Random) -> Image.Image:
    half = SIZE // 2
    tile = picture.resize((half, half))
    for corner in ((0, 0), (half, 0), (0, half), (half, half)):
        picture.paste(tile, corner)
    return picture


Change = Callable[[Image.Image, random.Random], Image.Image]
_CROSSES = (_blobs, _colors, _stripes, _window, _shadows)
_MUTATIONS: dict[str, Change] = {
    "lustro": _mirror,
    "zbliżenie": _zoom,
    "inne kolory": _hue,
    "negatyw": lambda picture, rng: ImageOps.invert(picture),
    "do góry nogami": lambda picture, rng: ImageOps.flip(picture),
    "fale": _waves,
    "piksele": _pixels,
    "klonowanie": _tiles,
    "smażenie": lambda picture, rng: _apply(picture, "smazony"),
    "przester": lambda picture, rng: _apply(picture, "przester"),
}


# --- pokolenia -----------------------------------------------------------------


def _load(directory: Path, creature: Creature) -> Image.Image:
    return Image.open(directory / creature.file).convert("RGB")


def _save(directory: Path, generation: int, number: int, picture: Image.Image) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    file = f"{generation}-{number}.jpg"
    picture.save(directory / file, "JPEG", quality=92)
    return file


def adopt(directory: Path, generation: int, number: int, picture_id: int, source: Path) -> Creature:
    """Obrazek z archiwum jako nowy osobnik: kwadrat z pierwszej klatki. Blad, gdy pliku nie da sie odczytac."""
    image = _open(source.read_bytes())
    # najpierw mniejszy, bo jpeg czyta sie wtedy kilka razy szybciej
    image.thumbnail((2 * SIZE, 2 * SIZE))
    square = ImageOps.fit(_flat(image), (SIZE, SIZE))
    return Creature(_save(directory, generation, number, square), "nowy z archiwum", {picture_id: 1.0})


def rank(voted: Iterable[Ranked], rng: random.Random) -> list[Ranked]:
    """Od najlepszego; przy remisie decyduje los."""
    return sorted(voted, key=lambda item: (-item.votes, rng.random()))


def _parents(ranked: list[Ranked], rng: random.Random) -> tuple[Ranked, Ranked]:
    liked = [item for item in ranked if item.votes]
    first = rng.choices(liked, [item.votes for item in liked])[0]
    # gdy glosy dostal tylko jeden, partnera wybiera los
    others = [item for item in liked if item is not first] or [item for item in ranked if item is not first] or [first]
    return first, rng.choices(others, [item.votes or 1 for item in others])[0]


def breed(directory: Path, generation: int, ranked: list[Ranked], count: int, rng: random.Random) -> list[Creature]:
    """Pokolenie numer generation: najlepsi bez zmian i ich dzieci, razem count. Ktos musi miec glos."""
    creatures = [
        Creature(item.creature.file, f"przeżył jako {item.number}, głosy: {item.votes}", item.creature.blood)
        for item in ranked[:SURVIVORS] if item.votes
    ]
    while len(creatures) < count:
        mother, father = _parents(ranked, rng)
        child = rng.choice(_CROSSES)(_load(directory, mother.creature), _load(directory, father.creature), rng)
        about = f"dziecko {mother.number} i {father.number}"
        # dziecko jednego rodzica bez mutacji byloby jego kopia
        if mother is father or rng.random() < _MUTATION_CHANCE:
            name = rng.choice(list(_MUTATIONS))
            child = _MUTATIONS[name](child, rng)
            about += f", mutacja: {name}"
        blood: dict[int, float] = {}
        for parent in (mother, father):
            for picture_id, share in parent.creature.blood.items():
                blood[picture_id] = blood.get(picture_id, 0) + share / 2
        creatures.append(Creature(_save(directory, generation, len(creatures) + 1, child), about, blood))
    return creatures


# --- rysunek -------------------------------------------------------------------


def _label(sheet: Image.Image, corner: tuple[int, int], text: str, size: int) -> None:
    font = ImageFont.truetype(str(_FONT), size)
    x, y = corner
    width = max(size * 1.5, font.getlength(text) + size * 0.7)
    draw = ImageDraw.Draw(sheet)
    draw.rectangle((x, y, x + width, y + size * 1.5), fill=_INK)
    draw.text((x + width / 2, y + size * 0.75), text, font=font, fill="white", anchor="mm")


def sheet(directory: Path, creatures: list[Creature]) -> Image.Image:
    """Cale pokolenie na jednym obrazku, z numerami do glosowania."""
    rows = math.ceil(len(creatures) / _COLUMNS)
    step = SIZE + _GAP
    result = Image.new("RGB", (_COLUMNS * step + _GAP, rows * step + _GAP), _INK)
    for index, creature in enumerate(creatures):
        corner = _GAP + index % _COLUMNS * step, _GAP + index // _COLUMNS * step
        result.paste(_load(directory, creature), corner)
        _label(result, corner, str(index + 1), 64)
    return result


def podium(directory: Path, winner: Creature, champions: list[tuple[int, Creature]]) -> Image.Image:
    """Zwyciezca, a obok najlepsi z poprzednich pokolen, podpisani numerem pokolenia."""
    small = 240
    big = (GENERATIONS - 1) * (small + _GAP) - _GAP
    result = Image.new("RGB", (big + small + 3 * _GAP, big + 2 * _GAP), _INK)
    result.paste(_load(directory, winner).resize((big, big), Image.Resampling.LANCZOS), (_GAP, _GAP))
    for index, (generation, creature) in enumerate(champions):
        corner = big + 2 * _GAP, _GAP + index * (small + _GAP)
        result.paste(_load(directory, creature).resize((small, small)), corner)
        _label(result, corner, f"pokolenie {generation}", 24)
    return result
