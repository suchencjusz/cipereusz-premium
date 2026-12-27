"""Mapa wedrowek: z ktorego kanalu na ktory ludzie przeskakuja i o jakiej porze.

Wedrowka to wiadomosci jednej osoby bez przerwy dluzszej niz GAP. Przeskok to zmiana kanalu w jej trakcie,
a kazdy kierunek liczy sie raz na wedrowke, zeby ktos piszacy na dwoch kanalach naraz nie zrobil calej mapy sam.
"""

from __future__ import annotations

import io
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Iterable, Mapping

from PIL import Image, ImageDraw, ImageFont

from .archive import ArchivedMessage
from .epidemic import drawable, shorten

DAYS = 90
GAP = 900
# ponizej tylu przeskokow mapa pokazywalaby przypadek
MIN_JUMPS = 20
MAX_CHANNELS, MAX_ROUTES = 8, 12
# tyle szlakow jest opisanych slownie i wyroznionych na rysunku
TOP = 3

Route = tuple[int, int]


@dataclass(slots=True)
class Journeys:
    # szlak (skad, dokad) -> godzina czasu lokalnego -> ile przeskokow
    routes: dict[Route, Counter[int]]

    @property
    def total(self) -> int:
        return sum(hours.total() for hours in self.routes.values())

    @property
    def hours(self) -> Counter[int]:
        return sum(self.routes.values(), Counter())

    @property
    def ranking(self) -> list[tuple[Route, int]]:
        """Od najczestszego szlaku."""
        counts = ((route, hours.total()) for route, hours in self.routes.items())
        return sorted(counts, key=lambda item: (-item[1], item[0]))


class Walker:
    """Zbiera przeskoki. places: id z archiwum -> kanal, na ktorym je liczyc (watek to jego kanal)."""

    def __init__(self, places: Mapping[int, int], tz: tzinfo, person: int | None = None) -> None:
        self._places, self._tz, self._person = places, tz, person
        self._routes: dict[Route, Counter[int]] = defaultdict(Counter)
        # osoba -> ostatnia wiadomosc, jej kanal i szlaki policzone juz w tej wedrowce
        self._walks: dict[int, tuple[float, int, set[Route]]] = {}

    def add(self, messages: Iterable[ArchivedMessage]) -> None:
        """Wiadomosci od najstarszej; mozna podawac po kawalku."""
        for message in messages:
            if self._person is not None and message.author_id != self._person:
                continue
            place = self._places[message.channel_id]
            last, before, done = self._walks.get(message.author_id, (message.at, place, set()))
            if message.at - last > GAP:
                before, done = place, set()
            route = (before, place)
            if before != place and route not in done:
                done.add(route)
                self._routes[route][datetime.fromtimestamp(message.at, self._tz).hour] += 1
            self._walks[message.author_id] = (message.at, place, done)

    def result(self) -> Journeys:
        return Journeys(dict(self._routes))


def peak(hours: Mapping[int, int]) -> str:
    """Dwie godziny z rzedu, w ktorych bylo najwiecej, np. 21–23."""
    start = max(range(24), key=lambda hour: hours.get(hour, 0) + hours.get((hour + 1) % 24, 0))
    return f"{start}–{(start + 2) % 24}"


# --- rysunek -------------------------------------------------------------------

_FONT = Path(__file__).with_name("fonts") / "ComicNeue-Bold.ttf"
_BACKGROUND, _INK, _MUTED, _AXIS = "#191919", "#efefef", "#9c9c9c", "#474747"
_TOP_ROUTE, _ROUTE, _BAR = "#e76624", "#275480", "#338ced"
_WIDTH, _HEIGHT = 1100, 1010
_CENTER, _RADIUS = (550, 400), 250
_LEFT, _RIGHT, _BARS_TOP, _BOTTOM = 50, 1050, 830, 960


def _shown(found: Journeys) -> tuple[list[int], list[tuple[Route, int]]]:
    """Najruchliwsze kanaly i szlaki miedzy nimi; kanal bez narysowanego szlaku odpada."""
    traffic: Counter[int] = Counter()
    for (start, end), count in found.ranking:
        traffic[start] += count
        traffic[end] += count
    busiest = {place for place, _ in traffic.most_common(MAX_CHANNELS)}
    routes = [(route, count) for route, count in found.ranking if busiest.issuperset(route)][:MAX_ROUTES]
    used = {place for route, _ in routes for place in route}
    return [place for place, _ in traffic.most_common() if place in used], routes


def render(title: str, found: Journeys, names: Mapping[int, str]) -> bytes:
    """Kanaly w kolku, strzalki tym grubsze, im wiecej przeskokow, a pod spodem slupki godzin."""
    scale = 2
    fonts = {size: ImageFont.truetype(str(_FONT), size * scale) for size in (16, 18, 20, 28)}
    image = Image.new("RGB", (_WIDTH * scale, _HEIGHT * scale), _BACKGROUND)
    draw = ImageDraw.Draw(image)

    def text(x: float, y: float, value: str, size: int, color: str, anchor: str, outline: int = 0) -> None:
        draw.text(
            (x * scale, y * scale), value, font=fonts[size], fill=color, anchor=anchor,
            stroke_width=outline * scale, stroke_fill=_BACKGROUND,
        )

    def dot(x: float, y: float, radius: float, color: str) -> None:
        draw.ellipse([value * scale for value in (x - radius, y - radius, x + radius, y + radius)], fill=color)

    def label(place: int) -> str:
        # po usunieciu emoji zostaje z niej czesto sam myslnik, np. "🎮-gierki"
        name = f"#{drawable(names.get(place, '?'), fonts[20]).lstrip('-_| ') or '?'}"
        return shorten(name, 230 * scale, fonts[20])

    text(30, 38, shorten(drawable(title, fonts[28]), (_WIDTH - 60) * scale, fonts[28]), 28, _INK, "lm")
    channels, routes = _shown(found)
    if len(routes) < len(found.routes):
        text(30, 70, f"najczęstsze szlaki: {len(routes)} z {len(found.routes)}", 16, _MUTED, "lm")
    points = {}
    for index, place in enumerate(channels):
        angle = 2 * math.pi * index / len(channels) - math.pi / 2
        points[place] = (_CENTER[0] + _RADIUS * math.cos(angle), _CENTER[1] + _RADIUS * math.sin(angle))

    numbers = []
    most = routes[0][1]
    # od najslabszych, zeby najwazniejsze byly na wierzchu
    for index, ((start, end), count) in reversed(list(enumerate(routes))):
        color = _TOP_ROUTE if index < TOP else _ROUTE
        width = 2 + 9 * count / most
        (x1, y1), (x2, y2) = points[start], points[end]
        length = math.hypot(x2 - x1, y2 - y1)
        ux, uy = (x2 - x1) / length, (y2 - y1) / length
        # wygiecie zawsze w te sama strone wzgledem kierunku, wiec powrot idzie osobnym lukiem
        bend = 0.2 * length
        cx, cy = (x1 + x2) / 2 - uy * bend, (y1 + y2) / 2 + ux * bend

        def curve(t: float) -> tuple[float, float]:
            return tuple(
                (1 - t) ** 2 * a + 2 * (1 - t) * t * b + t ** 2 * c for a, b, c in ((x1, cx, x2), (y1, cy, y2))
            )

        # grot konczy sie tuz przed kropka kanalu, a linia u podstawy grotu
        head = 12 + width
        steps = [curve(step / 100) for step in range(101)]
        line = [point for point in steps if math.dist(point, (x2, y2)) >= 16 + head * 0.6]
        tip = next(point for point in reversed(steps) if math.dist(point, (x2, y2)) >= 16)
        # wstega zamiast draw.line, bo gruba linia z krotkich odcinkow ma poszarpane brzegi
        left, right = [], []
        for (ax, ay), (bx, by) in zip(line, line[1:]):
            half = width / 2 / math.dist((ax, ay), (bx, by))
            nx, ny = (ay - by) * half, (bx - ax) * half
            left.append(((ax + nx) * scale, (ay + ny) * scale))
            right.append(((ax - nx) * scale, (ay - ny) * scale))
        draw.polygon(left + right[::-1], fill=color)
        tx, ty = tip[0] - line[-1][0], tip[1] - line[-1][1]
        size = math.hypot(tx, ty)
        tx, ty = tx / size, ty / size
        base = tip[0] - tx * head, tip[1] - ty * head
        draw.polygon([
            (tip[0] * scale, tip[1] * scale),
            ((base[0] - ty * head * 0.6) * scale, (base[1] + tx * head * 0.6) * scale),
            ((base[0] + ty * head * 0.6) * scale, (base[1] - tx * head * 0.6) * scale),
        ], fill=color)
        # blizej poczatku niz srodka, bo w srodku kola przecina sie najwiecej lukow
        numbers.append((*curve(0.36), str(count), _INK if index < TOP else _MUTED))
    for x, y, value, color in numbers:
        text(x, y, value, 18, color, "mm", outline=3)
    for place, (x, y) in points.items():
        dot(x, y, 11, _INK)
        side = (x - _CENTER[0]) / _RADIUS
        if abs(side) < 0.1:
            text(x, y + (-28 if y < _CENTER[1] else 28), label(place), 20, _INK, "mm", outline=3)
        else:
            text(x + math.copysign(22, side), y, label(place), 20, _INK, "lm" if side > 0 else "rm", outline=3)

    hours = found.hours
    text(_LEFT, _BARS_TOP - 50, "o której przeskakujecie", 18, _INK, "lm")
    highest, step = max(hours.values()), (_RIGHT - _LEFT) / 24
    for hour in range(24):
        x, count = _LEFT + (hour + 0.5) * step, hours[hour]
        if count:
            top = _BOTTOM - max(3, count / highest * (_BOTTOM - _BARS_TOP))
            draw.rounded_rectangle(
                [value * scale for value in (x - 14, top, x + 14, _BOTTOM)], 3 * scale, fill=_BAR,
                corners=(True, True, False, False),
            )
            text(x, top - 13, str(count), 16, _MUTED, "mm")
        text(x, _BOTTOM + 20, str(hour), 16, _MUTED, "mm")
    draw.line([value * scale for value in (_LEFT, _BOTTOM, _RIGHT, _BOTTOM)], fill=_AXIS, width=scale)
    output = io.BytesIO()
    image.resize((_WIDTH, _HEIGHT), Image.Resampling.LANCZOS).save(output, format="PNG")
    return output.getvalue()
