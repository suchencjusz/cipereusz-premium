"""Epidemia slowa: kto uzyl go pierwszy i jak przeszlo na kolejne osoby i kanaly.

Nic nie jest symulowane, wszystko to kolejnosc prawdziwych wiadomosci z archiwum.
"""

from __future__ import annotations

import io
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from PIL import Image, ImageDraw, ImageFont

from .archive import ArchivedMessage
from .words import is_form, tokens

# "po kim" podajemy tylko, gdy tamten uzyl slowa na tym samym kanale najwyzej dobe wczesniej
_CONTACT_SECONDS = 86400
# tyle ciszy i epidemia wygasla
QUIET_DAYS = 60


@dataclass(slots=True)
class Infection:
    """Pierwsze uzycie slowa przez osobe."""

    first: ArchivedMessage
    # ostatnie wczesniejsze uzycie przez kogos innego na tym samym kanale, z ostatniej doby
    after: ArchivedMessage | None
    times: list[float] = field(default_factory=list)


@dataclass(slots=True)
class Outbreak:
    """Pierwsze uzycie slowa na kanale."""

    first: ArchivedMessage
    # skad ta osoba znala slowo: jej ostatnie wczesniejsze uzycie na innym kanale
    source: ArchivedMessage | None
    times: list[float] = field(default_factory=list)


@dataclass(slots=True)
class Epidemic:
    # w kolejnosci zarazania
    people: list[Infection]
    channels: list[Outbreak]
    last: ArchivedMessage
    # ile wiadomosci zawiera to slowo
    messages: int

    @property
    def zero(self) -> ArchivedMessage:
        return self.people[0].first

    @property
    def half_seconds(self) -> float:
        """Po jakim czasie slowa uzywala juz polowa osob, ktore w ogole go uzyly."""
        return self.people[(len(self.people) - 1) // 2].first.at - self.zero.at


def containing(messages: Iterable[ArchivedMessage], base: str) -> list[ArchivedMessage]:
    """Wiadomosci ze slowem albo jego odmiana; base po tokens()."""
    return [message for message in messages if any(is_form(word, base) for word in tokens(message.content))]


def trace(messages: Sequence[ArchivedMessage]) -> Epidemic | None:
    """messages: tylko wiadomosci ze slowem, od najstarszej."""
    if not messages:
        return None
    people: dict[int, Infection] = {}
    channels: dict[int, Outbreak] = {}
    by_channel: dict[int, ArchivedMessage] = {}
    by_person: dict[int, ArchivedMessage] = {}
    for message in messages:
        if message.author_id not in people:
            # to pierwsze uzycie tej osoby, wiec poprzednie na kanale jest na pewno czyjes inne
            after = by_channel.get(message.channel_id)
            if after is not None and message.at - after.at > _CONTACT_SECONDS:
                after = None
            people[message.author_id] = Infection(message, after)
        if message.channel_id not in channels:
            channels[message.channel_id] = Outbreak(message, by_person.get(message.author_id))
        people[message.author_id].times.append(message.at)
        channels[message.channel_id].times.append(message.at)
        by_channel[message.channel_id] = by_person[message.author_id] = message
    return Epidemic(list(people.values()), list(channels.values()), messages[-1], len(messages))


def duration(seconds: float) -> str:
    if seconds < 60:
        return "chwilę"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.0f} godz."
    return f"{seconds / 86400:.0f} dni"


# --- wykres --------------------------------------------------------------------

_FONT = Path(__file__).with_name("fonts") / "ComicNeue-Bold.ttf"
_BACKGROUND, _INK, _MUTED, _GRID, _AXIS = "#191919", "#efefef", "#9c9c9c", "#303030", "#474747"
# jasny kolor to pierwsze uzycie, przygaszony to nastepne
_PEOPLE, _CHANNELS = ("#338ced", "#275480"), ("#e76624", "#8a4522")
_WIDTH, _LEFT, _RIGHT = 1100, 220, 1070
_ROW = 48
MAX_PEOPLE, MAX_CHANNELS = 12, 8


def drawable(value: str, font: ImageFont.FreeTypeFont) -> str:
    """Bez emoji i znakow, ktorych nie ma w foncie, bo wyszlyby z nich puste kwadraty."""
    missing = bytes(font.getmask("\uffff"))
    value = "".join(
        char for char in unicodedata.normalize("NFKC", value)
        if char == " " or (char.isprintable() and bytes(font.getmask(char)) != missing)
    )
    return " ".join(value.split()) or "?"


def shorten(value: str, width: float, font: ImageFont.FreeTypeFont) -> str:
    """Ucina z wielokropkiem, gdy tekst nie miesci sie w width pikselach."""
    if font.getlength(value) <= width:
        return value
    while value and font.getlength(value + "…") > width:
        value = value[:-1]
    return value + "…"


def render(
    found: Epidemic, word: str, names: Mapping[int, str], channel_names: Mapping[int, str], now: float, tz: tzinfo
) -> bytes:
    """Osoby i kanaly w kolejnosci zarazania: duza kropka to pierwsze uzycie, male to nastepne."""
    scale = 2
    fonts = {size: ImageFont.truetype(str(_FONT), size * scale) for size in (15, 16, 18, 28)}
    end = max(now, found.last.at)
    # co najmniej godzina, zeby swieze slowo nie dzielilo przez zero
    start = min(found.zero.at, end - 3600)

    def clean(value: str) -> str:
        return drawable(value, fonts[18])

    def fit(value: str, width: float, size: int) -> str:
        return shorten(value, width * scale, fonts[size])

    def person(message: ArchivedMessage) -> str:
        return clean(names.get(message.author_id, message.author))

    def place(message: ArchivedMessage) -> str:
        # po usunieciu emoji zostaje z niej czesto sam myslnik, np. "🎮-gierki"
        return f"#{clean(channel_names.get(message.channel_id, '?')).lstrip('-_| ') or '?'}"

    def person_note(case: Infection) -> str:
        if case.after is None:
            return place(case.first)
        return f"{place(case.first)}, {duration(case.first.at - case.after.at)} po: {person(case.after)}"

    def channel_note(case: Outbreak) -> str:
        origin = f", wcześniej na {place(case.source)}" if case.source is not None else ""
        return f"{person(case.first)}{origin}"

    panels = (
        ("osoby: kto kiedy użył pierwszy raz i na jakim kanale", _PEOPLE, len(found.people),
         [(person(case.first), person_note(case), case.times) for case in found.people[:MAX_PEOPLE]]),
        ("kanały: kto kiedy użył na nich pierwszy raz", _CHANNELS, len(found.channels),
         [(place(case.first), channel_note(case), case.times) for case in found.channels[:MAX_CHANNELS]]),
    )
    # tytul, a na panel: naglowek, wiersze i os z zapasem
    height = 70 + sum(100 + len(rows) * _ROW for *_, rows in panels)
    image = Image.new("RGB", (_WIDTH * scale, height * scale), _BACKGROUND)
    draw = ImageDraw.Draw(image)

    def text(x: float, y: float, value: str, size: int, color: str, anchor: str) -> None:
        draw.text((x * scale, y * scale), value, font=fonts[size], fill=color, anchor=anchor)

    def line(x1: float, y1: float, x2: float, y2: float, color: str, width: float = 1) -> None:
        draw.line((x1 * scale, y1 * scale, x2 * scale, y2 * scale), fill=color, width=round(width * scale))

    def dot(x: float, y: float, radius: float, color: str) -> None:
        draw.ellipse([value * scale for value in (x - radius, y - radius, x + radius, y + radius)], fill=color)

    def x_of(at: float) -> float:
        return _LEFT + (at - start) / (end - start) * (_RIGHT - _LEFT)

    text(30, 38, fit(f"epidemia słowa: {word}", _WIDTH - 60, 28), 28, _INK, "lm")
    label = "%d.%m %H:%M" if end - start < 5 * 86400 else "%d.%m.%Y"
    top = 70
    for title, (bright, dim), total, rows in panels:
        hidden = f" (pierwsze {len(rows)} z {total})" if total > len(rows) else ""
        text(30, top + 14, title + hidden, 18, _INK, "lm")
        bottom = top + 34 + len(rows) * _ROW
        for step in range(6):
            at = start + (end - start) * step / 5
            x = x_of(at)
            line(x, top + 34, x, bottom, _GRID)
            text(min(x, _RIGHT - 20), bottom + 18, f"{datetime.fromtimestamp(at, tz):{label}}", 16, _MUTED, "mm")
        line(_LEFT, bottom, _RIGHT, bottom, _AXIS)
        for index, (name, note, times) in enumerate(rows):
            y = top + 34 + index * _ROW + 32
            text(_LEFT - 20, y, fit(name, _LEFT - 50, 18), 18, _INK, "rm")
            line(x_of(times[0]), y, x_of(times[-1]), y, dim, 2)
            for x in {round(x_of(at)) for at in times[1:]}:
                dot(x, y, 3, dim)
            first = x_of(times[0])
            dot(first, y, 8, _BACKGROUND)
            dot(first, y, 6, bright)
            note = fit(note, _RIGHT - _LEFT, 15)
            width = fonts[15].getlength(note) / scale
            text(min(first - 5, _RIGHT - width), y - 18, note, 15, _MUTED, "lm")
        top = bottom + 66
    output = io.BytesIO()
    image.resize((_WIDTH, height), Image.Resampling.LANCZOS).save(output, format="PNG")
    return output.getvalue()
