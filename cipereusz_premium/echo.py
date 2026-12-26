"""Echo trojki: czy posiadowka na glosowym nakreca nastepne, czy zabawa po niej gasnie.

Liczy, ile nastepnych posiadowek zaczelo sie w ciagu doby po koncu kazdej, i porownuje to z norma.
Norma to te same dni z przetasowanymi tygodniami: piatki zostaja piatkami, a godziny godzinami, psuje sie
tylko to, ktory czwartek stal obok ktorego piatku. Bez tego kazdy piatek wygladalby jak wybuch.
Tasowanie idzie w grupach po okolo 6 tygodni, zeby martwy miesiac i zywy miesiac nie udawaly echa.
Dwie posiadowki tego samego dnia zostaja razem, wiec echo widac dopiero miedzy dniami.
"""

from __future__ import annotations

import io
import random
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Iterable, Sequence

from PIL import Image, ImageDraw, ImageFont

from .rhythm import WEEKDAYS

HISTORY_DAYS = 365
MIN_WEEKS = 4
MIN_SESSIONS = 15
# tyle posiadowek musi miec dzien tygodnia, zeby cos o nim mowic
MIN_WEEKDAY = 5
# doba zaczyna sie o 6 rano, wiec posiadowka od 1 w nocy w sobote to jeszcze piatek
DAY_START = 6
_BLOCK_WEEKS = 6
_SHUFFLES = 1000
_CHANCE = 0.05

# poczatek i koniec (bez niego) w godzinach czasu lokalnego, liczonych od DAY_START
Session = tuple[int, int]


@dataclass(slots=True, frozen=True)
class Echo:
    sessions: int
    # ile nastepnych w ciagu doby: srednio naprawde i srednio po przetasowaniu
    after: float
    norm: float
    # szansa, ze sam przypadek odchyli wynik od normy co najmniej tak mocno
    chance: float

    @property
    def verdict(self) -> str:
        if self.chance >= _CHANCE:
            return "bez zmian"
        return "nakręca" if self.after > self.norm else "gaśnie"


@dataclass(slots=True, frozen=True)
class Study:
    weeks: int
    total: Echo
    # od poniedzialku; None, gdy w dany dzien bylo za malo posiadowek
    weekdays: tuple[Echo | None, ...]

    @property
    def standout(self) -> int | None:
        """Dzien, ktory najmocniej odstaje od normy; szansa razy 7, bo wybieramy z siedmiu."""
        sure = [day for day, echo in enumerate(self.weekdays) if echo is not None and echo.chance * 7 < _CHANCE]
        return max(sure, key=lambda day: abs(self.weekdays[day].after - self.weekdays[day].norm), default=None)


@dataclass(slots=True, frozen=True)
class TooLittle:
    weeks: int
    sessions: int


def find_sessions(hours: Iterable[int], tz: tzinfo) -> list[Session]:
    """Posiadowki z godzin utc (sekundy // 3600); jedna pusta godzina w srodku to przerwa na kebaba, a nie koniec."""
    local = set()
    for hour in hours:
        moment = datetime.fromtimestamp(hour * 3600, tz).replace(tzinfo=None) - timedelta(hours=DAY_START)
        local.add(moment.toordinal() * 24 + moment.hour)
    found: list[Session] = []
    for hour in sorted(local):
        if found and hour <= found[-1][1] + 1:
            found[-1] = (found[-1][0], hour + 1)
        else:
            found.append((hour, hour + 1))
    return found


def _weekday(day: int) -> int:
    return (day - 1) % 7


def _followers(days: Sequence[Sequence[Session]]) -> list[tuple[int, int]]:
    """Suma nastepnych i liczba posiadowek dla kazdego dnia grupy (numer modulo 7), bez ostatniego dnia."""
    starts = [index * 24 + start for index, day in enumerate(days) for start, _ in day]
    result = [[0, 0] for _ in range(7)]
    for index, day in enumerate(days[:-1]):
        for _, end in day:
            end += index * 24
            result[index % 7][0] += bisect_left(starts, end + 24) - bisect_left(starts, end)
            result[index % 7][1] += 1
    return [(followers, count) for followers, count in result]


def _shuffled(days: Sequence[Sequence[Session]], weeks: int, rng: random.Random) -> list[Sequence[Session]]:
    mixed = list(days)
    blocks = max(1, round(weeks / _BLOCK_WEEKS))
    edges = [weeks * block // blocks for block in range(blocks + 1)]
    for first, last in zip(edges, edges[1:]):
        for weekday in range(7):
            places = slice(first * 7 + weekday, last * 7, 7)
            same = mixed[places]
            rng.shuffle(same)
            mixed[places] = same
    return mixed


def _echo(sessions: int, after: float, shuffled: Sequence[float]) -> Echo:
    # margines na bledy zaokraglen: rowny wynik ma sie liczyc jako rowny
    above = sum(value >= after - 1e-9 for value in shuffled)
    below = sum(value <= after + 1e-9 for value in shuffled)
    chance = min(1.0, 2 * (1 + min(above, below)) / (len(shuffled) + 1))
    return Echo(sessions, after, sum(shuffled) / len(shuffled), chance)


def study(hours: Iterable[int], now: datetime) -> Study | TooLittle:
    """Pelne tygodnie do wczoraj; now w czasie lokalnym ze strefa."""
    sessions = find_sessions(hours, now.tzinfo)
    if not sessions:
        return TooLittle(0, 0)
    today = (now.replace(tzinfo=None) - timedelta(hours=DAY_START)).toordinal()
    # pierwszy dzien odpada, bo zapis zaczal sie w jego trakcie
    weeks = max(0, (today - sessions[0][0] // 24 - 1) // 7)
    first = today - weeks * 7
    days: list[list[Session]] = [[] for _ in range(weeks * 7)]
    for start, end in sessions:
        day = start // 24
        if first <= day < today:
            days[day - first].append((start - day * 24, end - day * 24))
    counted = sum(len(day) for day in days[:-1])
    if weeks < MIN_WEEKS or counted < MIN_SESSIONS:
        return TooLittle(weeks, len(sessions) if weeks < MIN_WEEKS else counted)

    def mean(rows: Iterable[tuple[int, int]]) -> float:
        followers, count = map(sum, zip(*rows))
        return followers / count if count else 0.0

    rng = random.Random(first)
    real = _followers(days)
    mixed = [_followers(_shuffled(days, weeks, rng)) for _ in range(_SHUFFLES)]
    weekdays: list[Echo | None] = [None] * 7
    for index, (_, count) in enumerate(real):
        if count >= MIN_WEEKDAY:
            weekdays[_weekday(first + index)] = _echo(count, mean([real[index]]), [mean([rows[index]]) for rows in mixed])
    return Study(weeks, _echo(counted, mean(real), [mean(rows) for rows in mixed]), tuple(weekdays))


# --- opis ----------------------------------------------------------------------

EXPLANATION = (
    "**posiadówka**: co najmniej 3 osoby na jednym kanale głosowym\n"
    "po każdej liczę, ile następnych zaczęło się w ciągu doby, i porównuję z waszą normą dla tego dnia i godziny"
)
_VERDICTS = {
    "nakręca": "posiadówki się nakręcają: po jednej następna przychodzi częściej niż zwykle",
    "gaśnie": "zabawa gaśnie: po posiadówce następna przychodzi rzadziej niż zwykle",
    "bez zmian": "nie widać echa: po posiadówce jest tak jak zwykle, a jeśli coś się zmienia, to za słabo, żeby to było widać w tych danych",
}
_AFTER = ("poniedziałku", "wtorku", "środzie", "czwartku", "piątku", "sobocie", "niedzieli")


def number(value: float) -> str:
    return f"{value:.2f}".replace(".", ",")


def describe_missing(missing: TooLittle) -> str:
    return (
        f"za mało danych, żeby coś stwierdzić. pełne tygodnie: {missing.weeks} (potrzeba {MIN_WEEKS}), "
        f"posiadówki 3+ osób: {missing.sessions} (potrzeba {MIN_SESSIONS}). "
        "godziny na głosowym zapisuję na bieżąco i wstecz się ich nie da odtworzyć, więc trzeba poczekać"
    )


def describe(result: Study) -> str:
    total = result.total
    lines = [
        _VERDICTS[total.verdict],
        f"następnych w ciągu doby: średnio {number(total.after)}, norma {number(total.norm)}",
        f"szansa, że to przypadek: {max(1, round(total.chance * 100))}%",
    ]
    day = result.standout
    if day is not None:
        echo = result.weekdays[day]
        lines.append(f"najmocniej odstaje doba po {_AFTER[day]}: średnio {number(echo.after)}, norma {number(echo.norm)}")
    return "\n".join(lines)


# --- wykres --------------------------------------------------------------------

_FONT = Path(__file__).with_name("fonts") / "ComicNeue-Bold.ttf"
_BACKGROUND, _INK, _MUTED, _GRID, _AXIS, _BAR = "#191919", "#efefef", "#9c9c9c", "#303030", "#474747", "#338ced"
_WIDTH, _HEIGHT = 1100, 560
_LEFT, _RIGHT, _TOP, _BOTTOM = 70, 1070, 130, 460


def render(result: Study) -> bytes:
    """Slupek to srednia liczba nastepnych posiadowek, kreska to norma."""
    scale = 2
    image = Image.new("RGB", (_WIDTH * scale, _HEIGHT * scale), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    fonts = {size: ImageFont.truetype(str(_FONT), size * scale) for size in (16, 18, 28)}

    def text(x: float, y: float, value: str, size: int, color: str, anchor: str = "mm") -> None:
        draw.text((x * scale, y * scale), value, font=fonts[size], fill=color, anchor=anchor)

    def line(x1: float, y1: float, x2: float, y2: float, color: str, width: int = 1) -> None:
        draw.line((x1 * scale, y1 * scale, x2 * scale, y2 * scale), fill=color, width=width * scale)

    known = [echo for echo in result.weekdays if echo is not None]
    highest = max([0.4, *(max(echo.after, echo.norm) for echo in known)])
    step = next(step for step in (0.1, 0.2, 0.5, 1, 2, 5) if highest / step <= 5)
    top = (int(highest / step) + 1) * step

    def y_of(value: float) -> float:
        return _BOTTOM - value / top * (_BOTTOM - _TOP)

    text(_LEFT, 38, "echo trójki: ile następnych posiadówek w ciągu doby", 28, _INK, "lm")
    draw.rounded_rectangle([value * scale for value in (_LEFT, 74, _LEFT + 16, 90)], 3 * scale, fill=_BAR)
    text(_LEFT + 26, 82, "naprawdę (średnio)", 18, _INK, "lm")
    line(_LEFT + 220, 82, _LEFT + 250, 82, _INK, 3)
    text(_LEFT + 260, 82, "norma dla tego dnia i godziny", 18, _INK, "lm")
    for tick in range(round(top / step) + 1):
        value = tick * step
        line(_LEFT, y_of(value), _RIGHT, y_of(value), _GRID if tick else _AXIS)
        text(_LEFT - 12, y_of(value), f"{value:.1f}".replace(".", ","), 16, _MUTED, "rm")
    width = (_RIGHT - _LEFT) / 7
    for day, echo in enumerate(result.weekdays):
        x = _LEFT + (day + 0.5) * width
        text(x, _BOTTOM + 24, WEEKDAYS[day], 18, _INK)
        if echo is None:
            text(x, _BOTTOM - 20, "za mało danych", 16, _MUTED)
            continue
        text(x, _BOTTOM + 48, f"posiadówki: {echo.sessions}", 16, _MUTED)
        high = y_of(echo.after)
        if echo.after:
            draw.rounded_rectangle(
                [value * scale for value in (x - 24, high, x + 24, _BOTTOM)], 4 * scale, fill=_BAR,
                corners=(True, True, False, False),
            )
        # obwodka w kolorze tla, zeby kreska normy nie zlewala sie ze slupkiem
        line(x - 38, y_of(echo.norm), x + 38, y_of(echo.norm), _BACKGROUND, 7)
        line(x - 36, y_of(echo.norm), x + 36, y_of(echo.norm), _INK, 3)
        text(x, min(high, y_of(echo.norm)) - 16, number(echo.after), 18, _INK)
    output = io.BytesIO()
    image.resize((_WIDTH, _HEIGHT), Image.Resampling.LANCZOS).save(output, format="PNG")
    return output.getvalue()
