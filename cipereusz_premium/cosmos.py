"""Czarna dziura: kanaly maja mase z liczby wiadomosci, a ludzie kraza wokol nich wedlug prawa grawitacji.

Najglosniejszy kanal stoi w srodku, reszta obiega go po wspolnym kole. Kazda osoba startuje na orbicie kanalu,
na ktorym pisze najwiecej, a potem jej predkosc zmienia sie tak, jak jej aktywnosc: kto pisze duzo wiecej niz
wczesniej, hamuje i wpada do kanalu, a kto prawie ucichl, przekracza predkosc ucieczki i odlatuje.
Dalej liczy juz tylko grawitacja wszystkich kanalow naraz.
"""

from __future__ import annotations

import io
import math
import random
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .archive import Traffic
from .memes import clean_meme_text

DAYS = 30
MIN_DAYS = 7
ORBITS, FALLS, LEAVES = "krąży", "wpada", "odlatuje"

_MAX_CHANNELS = 7
_MAX_AT_CENTER, _MAX_AT_SATELLITE = 8, 3
_MIN_MESSAGES = 10
# zmiana (teraz - wczesniej) / (teraz + wczesniej); 0,5 to trzy razy wiecej albo trzy razy mniej wiadomosci
_BIG_CHANGE = 0.5

SIZE = 720
_LEGEND = 44
_CENTER = SIZE / 2
_RING = 268.0
# masa srodkowego kanalu to 1; granice dla reszty, zeby jej orbity miescily sie na obrazku i byly stabilne
_MIN_MASS, _MAX_MASS = 0.06, 0.15
_SOFTENING = 4.0
# najdalsza orbita przy bocznym kanale, jako czesc promienia, w ktorym jego grawitacja wygrywa ze srodkiem
_REACH = 0.36

FRAMES = 110
_FRAME_MS = 60
_LAST_FRAME_MS = 1500
_STEPS = 20
# o taki kat kanaly obiegaja srodek przez caly gif
_TURN = math.radians(110)
_DT = _TURN * _RING**1.5 / (FRAMES * _STEPS)

Point = tuple[float, float]


@dataclass(slots=True, frozen=True)
class Channel:
    id: int
    name: str
    messages: int


@dataclass(slots=True, frozen=True)
class Person:
    name: str
    # numer kanalu na liscie Sky.channels
    home: int
    older: int
    recent: int

    @property
    def fate(self) -> str:
        change = (self.recent - self.older) / (self.recent + self.older)
        return FALLS if change >= _BIG_CHANGE else LEAVES if change <= -_BIG_CHANGE else ORBITS


@dataclass(slots=True, frozen=True)
class Sky:
    # od najciezszego
    channels: tuple[Channel, ...]
    # od najaktywniejszej
    people: tuple[Person, ...]


@dataclass(slots=True, frozen=True)
class Film:
    """Polozenia w kolejnych klatkach; None, gdy kanal juz kogos polknal."""

    holes: list[list[Point]]
    people: list[list[Point | None]]


def _clean(name: str, limit: int) -> str:
    # NFKC zamienia ozdobne litery na zwykle, bo font zna tylko zwykle; "┃" i podobne to ozdobniki z nazw kanalow
    kept = "".join(char for char in unicodedata.normalize("NFKC", name) if not "\u2500" <= char <= "\u257f")
    text = clean_meme_text(kept)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def build(rows: Iterable[Traffic], names: Mapping[int, str]) -> Sky | None:
    """names: kanaly, ktore wolno pokazac. None, gdy nikt nie pisal dosc duzo."""
    rows = [row for row in rows if row.channel_id in names]
    masses: dict[int, int] = defaultdict(int)
    by_person: dict[int, list[Traffic]] = defaultdict(list)
    for row in rows:
        masses[row.channel_id] += row.older + row.recent
        by_person[row.author_id].append(row)
    heaviest = sorted(masses, key=lambda channel: -masses[channel])[:_MAX_CHANNELS]
    numbers = {channel: index for index, channel in enumerate(heaviest)}

    people = []
    for theirs in by_person.values():
        known = [row for row in theirs if row.channel_id in numbers]
        older, recent = sum(row.older for row in theirs), sum(row.recent for row in theirs)
        if known and older + recent >= _MIN_MESSAGES:
            home = max(known, key=lambda row: row.older + row.recent)
            people.append(Person(_clean(home.author, 14) or "ktoś", numbers[home.channel_id], older, recent))
    people.sort(key=lambda person: -(person.older + person.recent))
    shown: list[Person] = []
    crowd = [0] * len(heaviest)
    for person in people:
        if crowd[person.home] < (_MAX_AT_SATELLITE if person.home else _MAX_AT_CENTER):
            crowd[person.home] += 1
            shown.append(person)
    if not shown:
        return None
    return Sky(tuple(Channel(id, _clean(names[id], 18) or "kanał", masses[id]) for id in heaviest), tuple(shown))


# --- symulacja -----------------------------------------------------------------


def _masses(sky: Sky) -> list[float]:
    biggest = sky.channels[0].messages
    return [1.0] + [min(_MAX_MASS, max(_MIN_MASS, channel.messages / biggest)) for channel in sky.channels[1:]]


def _horizon(mass: float) -> float:
    """Promien czarnej dziury na obrazku; kto wpada, znika pod nim."""
    return 26 * mass ** (1 / 3) if mass == 1 else 15 * mass ** (1 / 3)


def _hill(mass: float) -> float:
    return _RING * (mass / 3) ** (1 / 3)


def _holes_at(count: int, time: float) -> list[Point]:
    spin = time / _RING**1.5
    angles = (spin + 2 * math.pi * index / max(1, count - 1) - 0.6 for index in range(count - 1))
    return [(_CENTER, _CENTER)] + [
        (_CENTER + _RING * math.cos(angle), _CENTER + _RING * math.sin(angle)) for angle in angles
    ]


def _pull(x: float, y: float, holes: list[Point], masses: list[float]) -> Point:
    ax = ay = 0.0
    for (hx, hy), mass in zip(holes, masses):
        dx, dy = hx - x, hy - y
        strength = mass / (dx * dx + dy * dy + _SOFTENING**2) ** 1.5
        ax += dx * strength
        ay += dy * strength
    return ax, ay


def simulate(sky: Sky) -> Film:
    masses = _masses(sky)
    count = len(masses)
    holes = _holes_at(count, 0)
    omega = _RING**-1.5
    rng = random.Random(len(sky.people))

    # im aktywniejsza osoba, tym ciasniejsza orbita
    crowds: dict[int, list[int]] = defaultdict(list)
    for index, person in enumerate(sky.people):
        crowds[person.home].append(index)
    state: list[list[float] | None] = [None] * len(sky.people)
    for home, members in crowds.items():
        hill = _hill(masses[home])
        # przy bocznych kanalach pod prad: takie orbity srodek zaburza najslabiej
        way = -1 if home else 1
        near, far = (50.0, 98.0) if home == 0 else (0.24 * hill, _REACH * hill)
        first = rng.uniform(0, 2 * math.pi)
        for slot, index in enumerate(members):
            radius = near + (far - near) * slot / max(1, len(members) - 1)
            angle = first + 2 * math.pi * slot / len(members)
            speed = math.sqrt(masses[home] * radius**2 / (radius**2 + _SOFTENING**2) ** 1.5)
            hx, hy = holes[home]
            state[index] = [
                hx + radius * math.cos(angle), hy + radius * math.sin(angle),
                -way * speed * math.sin(angle) - (omega * (hy - _CENTER) if home else 0),
                way * speed * math.cos(angle) + (omega * (hx - _CENTER) if home else 0),
            ]

    # zmiana predkosci rozlozona w czasie, zeby nie wszyscy ruszyli naraz
    movers = [index for index, person in enumerate(sky.people) if person.fate != ORBITS]
    rng.shuffle(movers)
    kicks = {
        index: FRAMES * _STEPS * (0.12 + 0.4 * order / max(1, len(movers) - 1)) for order, index in enumerate(movers)
    }

    film = Film([], [])
    for step in range(FRAMES * _STEPS):
        if step % _STEPS == 0:
            film.holes.append(holes)
            film.people.append([(body[0], body[1]) if body else None for body in state])
        middle, following = _holes_at(count, (step + 0.5) * _DT), _holes_at(count, (step + 1) * _DT)
        for index, body in enumerate(state):
            if body is None:
                continue
            person = sky.people[index]
            if step >= kicks.get(index, math.inf) and _kick(body, person, holes, masses):
                del kicks[index]
            # calkowanie "drift-kick-drift", nie gubi energii na orbitach
            body[0] += body[2] * _DT / 2
            body[1] += body[3] * _DT / 2
            ax, ay = _pull(body[0], body[1], middle, masses)
            body[2] += ax * _DT
            body[3] += ay * _DT
            body[0] += body[2] * _DT / 2
            body[1] += body[3] * _DT / 2
            if person.fate == FALLS and math.dist(body[:2], following[person.home]) < _horizon(masses[person.home]):
                state[index] = None
        holes = following
    return film


def _kick(body: list[float], person: Person, holes: list[Point], masses: list[float]) -> bool:
    """Zmienia predkosc osoby. False: jeszcze nie teraz, bo lecialaby przez srodek ukladu."""
    x, y, vx, vy = body
    hx, hy = holes[person.home]
    omega = _RING**-1.5 if person.home else 0.0
    home_vx, home_vy = -omega * (hy - _CENTER), omega * (hx - _CENTER)
    if person.fate == FALLS:
        body[2:] = home_vx + 0.4 * (vx - home_vx), home_vy + 0.4 * (vy - home_vy)
        return True
    if (x - hx) * (hx - _CENTER) + (y - hy) * (hy - _CENTER) < 0:
        return False
    escape = math.sqrt(sum(2 * mass / math.dist((x, y), hole) for hole, mass in zip(holes, masses)))
    # kierunek: troche dalej po orbicie, troche na zewnatrz
    speed, distance = math.hypot(vx, vy), math.dist((x, y), (_CENTER, _CENTER))
    dx, dy = vx / speed + (x - _CENTER) / distance, vy / speed + (y - _CENTER) / distance
    length = math.hypot(dx, dy)
    body[2:] = 1.25 * escape * dx / length, 1.25 * escape * dy / length
    return True


# --- rysunek -------------------------------------------------------------------

_FONT = Path(__file__).with_name("fonts") / "ComicNeue-Bold.ttf"
_SPACE = (9, 9, 20)
_INK = (239, 239, 239)
_DISC = (255, 150, 50)
_COLORS = {ORBITS: (120, 180, 255), FALLS: (90, 225, 130), LEAVES: (255, 95, 95)}
_SCALE = 2
_TRAIL = 12


def _mix(color: tuple[int, int, int], part: float) -> tuple[int, int, int]:
    """Kolor zgaszony do tla; part=1 to pelny."""
    return tuple(round(low + (high - low) * part) for low, high in zip(_SPACE, color))


def _hole_sprite(horizon: float) -> Image.Image:
    """Czarny srodek, jasny pierscien i poswiata dysku, w podwojnej skali."""
    reach = round(horizon * 2.6 * _SCALE)
    sprite = Image.new("RGBA", (2 * reach, 2 * reach), (*_DISC, 0))

    def circle(radius: float) -> tuple[float, float, float, float]:
        radius *= horizon * _SCALE
        return reach - radius, reach - radius, reach + radius, reach + radius

    glow = Image.new("L", sprite.size, 0)
    ImageDraw.Draw(glow).ellipse(circle(1.6), fill=170)
    sprite.putalpha(glow.filter(ImageFilter.GaussianBlur(horizon * 0.35 * _SCALE)))
    draw = ImageDraw.Draw(sprite)
    draw.ellipse(circle(1.12), fill=(255, 225, 170, 255))
    draw.ellipse(circle(1), fill=(0, 0, 0, 255))
    return sprite


def _background(font: ImageFont.FreeTypeFont) -> Image.Image:
    image = Image.new("RGB", (SIZE * _SCALE, (SIZE + _LEGEND) * _SCALE), _SPACE)
    draw = ImageDraw.Draw(image)
    rng = random.Random(7)
    for _ in range(150):
        x, y, size = rng.uniform(0, SIZE * _SCALE), rng.uniform(0, SIZE * _SCALE), rng.choice((1, 1, 2))
        draw.ellipse((x, y, x + size, y + size), fill=_mix(_INK, rng.uniform(0.2, 0.6)))
    y = (SIZE + _LEGEND / 2) * _SCALE
    for index, (fate, about) in enumerate((
        (FALLS, "pisze dużo więcej"), (ORBITS, "bez zmian"), (LEAVES, "pisze dużo mniej"),
    )):
        x = (24 + index * SIZE / 3) * _SCALE
        draw.ellipse((x - 12, y - 12, x + 12, y + 12), fill=_COLORS[fate])
        draw.text((x + 24, y), about, font=font, fill=_INK, anchor="lm")
    return image


def _palette() -> Image.Image:
    """Jedna paleta na caly gif: bez migotania kolorow i mniejszy plik."""
    shades = [(0, 0, 0), (255, 225, 170), (255, 255, 255)]
    for color in (_INK, _DISC, *_COLORS.values()):
        shades += [_mix(color, step / 15) for step in range(16)]
    palette = Image.new("P", (1, 1))
    palette.putpalette([value for shade in shades for value in shade])
    return palette


def render(sky: Sky) -> bytes:
    """Gif z symulacji."""
    film = simulate(sky)
    fonts = [ImageFont.truetype(str(_FONT), size * _SCALE) for size in (17, 21)]
    masses = _masses(sky)
    sprites = [_hole_sprite(_horizon(mass)) for mass in masses]
    background, palette = _background(fonts[0]), _palette()
    swallowed = {
        index: next((frame for frame, people in enumerate(film.people) if people[index] is None), None)
        for index in range(len(sky.people))
    }

    frames = []
    for number, (holes, people) in enumerate(zip(film.holes, film.people)):
        image = background.copy()
        draw = ImageDraw.Draw(image)

        def text(x: float, y: float, value: str, font: ImageFont.FreeTypeFont, color: tuple[int, int, int]) -> None:
            draw.text((x * _SCALE, y * _SCALE), value, font=font, fill=color, anchor="mm", stroke_width=4, stroke_fill=_SPACE)

        for (x, y), sprite in zip(holes, sprites):
            image.paste(sprite, (round(x * _SCALE) - sprite.width // 2, round(y * _SCALE) - sprite.height // 2), sprite)
        for index, person in enumerate(sky.people):
            color = _COLORS[person.fate]
            trail = [frame[index] for frame in film.people[max(0, number - _TRAIL):number + 1]]
            for age, (start, end) in enumerate(zip(trail, trail[1:])):
                if start is not None and end is not None:
                    points = tuple(value * _SCALE for value in (*start, *end))
                    draw.line(points, fill=_mix(color, 0.7 * (age + 1) / len(trail)), width=2 * _SCALE)
            gone = swallowed[index]
            if gone is not None and 0 <= number - gone < 8:
                # blysk w chwili wpadniecia
                (x, y), radius = holes[person.home], _horizon(masses[person.home]) * (0.8 + 0.4 * (number - gone))
                draw.ellipse(
                    [value * _SCALE for value in (x - radius, y - radius, x + radius, y + radius)],
                    outline=_mix(color, 1 - (number - gone) / 8), width=2 * _SCALE,
                )
        for person, place in zip(sky.people, people):
            if place is not None:
                x, y = place
                draw.ellipse([value * _SCALE for value in (x - 5, y - 5, x + 5, y + 5)], fill=_COLORS[person.fate])
        for person, place in zip(sky.people, people):
            if place is not None:
                # podpis po zewnetrznej stronie orbity, zeby nie zaslanial kanalu
                side = -15 if place[1] < holes[person.home][1] else 17
                text(place[0], place[1] + side, person.name, fonts[0], _COLORS[person.fate])
        for index, ((x, y), channel) in enumerate(zip(holes, sky.channels)):
            below = _REACH * _hill(masses[index]) + 38 if index else _horizon(masses[0]) + 16
            text(x, y + below, f"#{channel.name}", fonts[1], _INK)
        # legenda na wierzchu, bo odlatujacy przecinaja dolny brzeg
        legend = (0, SIZE * _SCALE, image.width, image.height)
        image.paste(background.crop(legend), legend)
        frames.append(image.reduce(_SCALE).quantize(palette=palette, dither=Image.Dither.NONE))

    output = io.BytesIO()
    durations = [_FRAME_MS] * (len(frames) - 1) + [_LAST_FRAME_MS]
    frames[0].save(output, "GIF", save_all=True, append_images=frames[1:], duration=durations, loop=0)
    return output.getvalue()
