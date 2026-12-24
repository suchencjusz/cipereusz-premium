"""Sejsmograf serwera: ruch na czacie liczony tak, jak sejsmolodzy licza trzesienia ziemi.

Amplituda to odchylenie liczby wiadomosci w 10 minut od normy dla tej godziny, a magnituda jej logarytm
(jak u Richtera). Skala jest ustawiona na archiwum: wstrzas 5 zdarza sie srednio raz na miesiac.

- male i duze wstrzasy: wspolczynnik b z prawa Gutenberga-Richtera, liczony estymatorem Akiego
- wygasanie po wybuchu: prawo Omoriego, nadwyzka ~ 1 / (1 + t)^p
- zwiazek z Ziemia: test na przesunieciach o cale doby. Pora dnia czatu i serie trzesien zostaja nietkniete,
  psuje sie tylko ich wzajemne ulozenie, wiec widac, ile zbieznosci daje sam przypadek
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from PIL import Image, ImageDraw, ImageFont

SLOT = 600
SLOTS_PER_DAY = 86400 // SLOT
HISTORY_DAYS = 365
MIN_DAYS = 30
# tyle odchylen od normy to juz wstrzas, ponizej jest szum
TREMOR = 3.0
BIG = 5.0
# sam z siebie bot odzywa sie przy wstrzasie, jaki zdarza sie raz na tyle dni, i nie czesciej niz co ALARM_GAP_DAYS
ALARM_EVERY_DAYS = 120
ALARM_GAP_DAYS = 60
# wstrzas glowny: najsilniejszy w promieniu trzech godzin; slabsze obok to wstrzasy wtorne
AFTERSHOCK_SLOTS = 18
# po trzesieniu Ziemi czat ma tyle czasu, zeby sie "zatrzasc"
EARTH_SLOTS = 3
_MIN_TREMORS = 30
_MIN_MAINSHOCKS = 5

USGS_URL = (
    "https://earthquake.usgs.gov/fdsnws/event/1/query"
    "?format=csv&eventtype=earthquake&minmagnitude=4.5&orderby=time-asc&starttime={start:%Y-%m-%dT%H:%M:%S}"
)


@dataclass(slots=True, frozen=True)
class Quake:
    at: float
    magnitude: float
    place: str


@dataclass(slots=True, frozen=True)
class Tremor:
    slot: int
    magnitude: float
    messages: int
    norm: float
    # kanal, na ktorym bylo najwiecej wiadomosci
    channel_id: int

    @property
    def at(self) -> int:
        return self.slot * SLOT


@dataclass(slots=True, frozen=True)
class Decay:
    p: float
    # jaka czesc nadwyzki zostaje po 30 i 60 minutach
    after_30: float
    after_60: float
    mainshocks: int


@dataclass(slots=True, frozen=True)
class Coupling:
    hits: int
    mainshocks: int
    # ile trafien daje srednio samo przesuwanie
    expected: float
    # jaka czesc przesuniec daje co najmniej tyle trafien
    p_value: float


@dataclass(slots=True, frozen=True)
class Study:
    """Wszystko, co wynika z archiwum: normy, skala i zwyczaje wstrzasow."""

    start: int
    days: int
    norms: tuple[float, ...]
    # amplituda wstrzasu o magnitudzie 5
    monthly: float
    # od tej magnitudy bot pisze sam
    alarm: float
    b: float | None
    decay: Decay | None
    mainshocks: tuple[int, ...]
    tz: tzinfo

    def norm(self, slot: int) -> float:
        return self.norms[_hour(slot, self.tz)]

    def tremor(self, slot: int, channels: Mapping[int, int]) -> Tremor | None:
        messages, norm = sum(channels.values()), self.norm(slot)
        strength = _amplitude(messages, norm)
        if strength < TREMOR:
            return None
        return Tremor(slot, _magnitude(strength, self.monthly), messages, norm, max(channels, key=lambda channel: channels[channel]))

    def tremors(self, windows: Mapping[int, Mapping[int, int]]) -> list[Tremor]:
        found = (self.tremor(slot, channels) for slot, channels in sorted(windows.items()))
        return [tremor for tremor in found if tremor is not None]


def _hour(slot: int, tz: tzinfo) -> int:
    return datetime.fromtimestamp(slot * SLOT, tz).hour


def _amplitude(messages: float, norm: float) -> float:
    """O ile odchylen ruch jest nad norma; +1, zeby jedna wiadomosc w martwej godzinie nie byla katastrofa."""
    return (messages - norm) / math.sqrt(norm + 1)


def _magnitude(strength: float, monthly: float) -> float:
    return BIG + math.log10(strength / monthly)


def study(windows: Mapping[int, Mapping[int, int]], start: int, end: int, tz: tzinfo) -> Study | None:
    """Okna od start do end (bez end). None, gdy historia jest za krotka albo nic sie w niej nie trzeslo."""
    days = (end - start) // SLOTS_PER_DAY
    if days < MIN_DAYS:
        return None
    # pelne doby, bo test zwiazku z Ziemia przesuwa o doby
    start = end - days * SLOTS_PER_DAY
    totals = [sum(windows.get(slot, {}).values()) for slot in range(start, end)]
    hours = [_hour(slot, tz) for slot in range(start, end)]
    sums, counts = [0] * 24, [0] * 24
    for total, hour in zip(totals, hours):
        sums[hour] += total
        counts[hour] += 1
    norms = tuple(total / count for total, count in zip(sums, counts))
    strengths = [_amplitude(total, norms[hour]) for total, hour in zip(totals, hours)]
    main = _mainshocks(strengths)
    months = round(days / 30)
    if len(main) < months:
        return None
    monthly = strengths[main[months - 1]]
    rare = strengths[main[max(1, round(days / ALARM_EVERY_DAYS)) - 1]]
    excess = [total - norms[hour] for total, hour in zip(totals, hours)]
    strong = [index for index in main if strengths[index] >= monthly / math.sqrt(10)]
    return Study(
        start, days, norms, monthly, _magnitude(rare, monthly), _b_value(strengths), _decay(excess, strong),
        tuple(start + index for index in main), tz,
    )


def _mainshocks(strengths: Sequence[float]) -> list[int]:
    """Numery okien ze wstrzasami glownymi, od najsilniejszego."""
    taken = bytearray(len(strengths))
    main = []
    candidates = [index for index, strength in enumerate(strengths) if strength >= TREMOR]
    for index in sorted(candidates, key=lambda i: -strengths[i]):
        if taken[index]:
            continue
        main.append(index)
        for near in range(max(0, index - AFTERSHOCK_SLOTS), min(len(taken), index + AFTERSHOCK_SLOTS + 1)):
            taken[near] = 1
    return main


def _b_value(strengths: Iterable[float]) -> float | None:
    """Wstrzasow o stopien silniejszych jest 10^b razy mniej (Aki 1965)."""
    above = [math.log10(strength / TREMOR) for strength in strengths if strength >= TREMOR]
    if len(above) < _MIN_TREMORS or not sum(above):
        return None
    return math.log10(math.e) * len(above) / sum(above)


def _decay(excess: Sequence[float], mainshocks: Iterable[int]) -> Decay | None:
    """Srednia nadwyzka po silnych wstrzasach i najlepiej pasujace p (najmniejsze kwadraty)."""
    full = [index for index in mainshocks if index + AFTERSHOCK_SLOTS < len(excess)]
    if len(full) < _MIN_MAINSHOCKS:
        return None
    curve = [sum(excess[index + lag] for index in full) / len(full) for lag in range(AFTERSHOCK_SLOTS + 1)]

    def error(p: float) -> float:
        # sam szczyt pomijamy: wybralismy go, bo byl najwyzszy, wiec zawyzalby tempo spadku
        shape = [(1 + lag) ** -p for lag in range(1, AFTERSHOCK_SLOTS + 1)]
        height = max(0.0, sum(y * s for y, s in zip(curve[1:], shape)) / sum(s * s for s in shape))
        return sum((y - height * s) ** 2 for y, s in zip(curve[1:], shape))

    p = min((step / 20 for step in range(81)), key=error)
    return Decay(p, max(0.0, curve[3] / curve[0]), max(0.0, curve[6] / curve[0]), len(full))


# --- Ziemia --------------------------------------------------------------------


def parse_quakes(text: str) -> list[Quake]:
    return [
        Quake(datetime.fromisoformat(row["time"]).timestamp(), float(row["mag"]), row["place"] or "?")
        for row in csv.DictReader(io.StringIO(text)) if row.get("time") and row.get("mag")
    ]


def coupling(result: Study, quakes: Iterable[Quake]) -> Coupling | None:
    """Czy glowne wstrzasy czatu czesciej niz przypadkiem przychodza do 30 minut po trzesieniu Ziemi."""
    if len(result.mainshocks) < _MIN_MAINSHOCKS:
        return None
    size = result.days * SLOTS_PER_DAY
    shaken = bytearray(size)
    for quake in quakes:
        slot = int(quake.at // SLOT) - result.start
        for after in range(slot + 1, slot + EARTH_SLOTS + 1):
            if 0 <= after < size:
                shaken[after] = 1
    main = [slot - result.start for slot in result.mainshocks]
    scores = [
        sum(shaken[(index + shift * SLOTS_PER_DAY) % size] for index in main) for shift in range(result.days)
    ]
    shifted = scores[1:]
    as_good = sum(score >= scores[0] for score in shifted)
    return Coupling(scores[0], len(main), sum(shifted) / len(shifted), (1 + as_good) / len(scores))


# --- opis ----------------------------------------------------------------------

EXPLANATION = (
    "co 10 minut liczę wiadomości i porównuję z tym, ile zwykle pada o tej godzinie. dużo więcej niż zwykle = wstrząs.\n"
    "**magnituda**: siła wstrząsu; o 1 więcej to 10 razy większe odchylenie, a 5 zdarza się tu mniej więcej raz na miesiąc\n"
    "**epicentrum**: kanał, na którym pisano wtedy najwięcej\n"
    "**górny wykres**: wstrząsy czatu, **dolny**: prawdziwe trzęsienia ziemi na całym świecie w tym samym czasie"
)

def number(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def describe_b(b: float | None) -> str:
    if b is None:
        return "za mało wstrząsów, żeby policzyć"
    return f"na 1 wstrząs o stopień silniejszy przypada {number(10 ** b)} słabszych (na Ziemi około 10)"


def describe_decay(decay: Decay | None) -> str:
    if decay is None:
        return "za mało silnych wstrząsów, żeby policzyć"
    return (
        f"po 30 minutach zostaje {decay.after_30:.0%} nadwyżki, po godzinie {decay.after_60:.0%}; "
        f"p = {number(decay.p)} (na Ziemi około 1, więcej = gaśnie szybciej)"
    )


def describe_coupling(found: Coupling | None) -> str:
    if found is None:
        return "za mało wstrząsów, żeby sprawdzić"
    chance = f"{max(1, round(found.p_value * 100))}%"
    verdict = (
        "ciekawe, ale co dwudziesty taki test wychodzi tak przez przypadek" if found.p_value < 0.05
        else "czyli nie widać związku"
    )
    return (
        f"{found.hits} z {found.mainshocks} głównych wstrząsów czatu przyszło do 30 minut po trzęsieniu Ziemi, "
        f"sam traf dałby około {found.expected:.0f}. szansa na taki wynik bez żadnego związku: {chance}, {verdict}"
    )


# --- wykres --------------------------------------------------------------------

_FONT = Path(__file__).with_name("fonts") / "ComicNeue-Bold.ttf"
_BACKGROUND, _INK, _MUTED, _GRID, _AXIS = "#191919", "#efefef", "#9c9c9c", "#303030", "#474747"
_CHAT, _EARTH = "#338ced", "#e76624"
_WIDTH, _HEIGHT = 1100, 720
_LEFT, _RIGHT = 60, 1070
_PANELS = ((110, 340), (430, 660))


def render(tremors: Sequence[Tremor], quakes: Sequence[Quake] | None, end: int, tz: tzinfo) -> bytes:
    """Doba do okna end (bez niego): u gory wstrzasy czatu, na dole Ziemi. quakes=None: USGS nie odpowiada."""
    scale = 2
    image = Image.new("RGB", (_WIDTH * scale, _HEIGHT * scale), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    fonts = {size: ImageFont.truetype(str(_FONT), size * scale) for size in (16, 18, 28)}
    start = (end - SLOTS_PER_DAY) * SLOT

    def x_of(at: float) -> float:
        return _LEFT + (at - start) / 86400 * (_RIGHT - _LEFT)

    def text(x: float, y: float, value: str, size: int, color: str, anchor: str) -> None:
        draw.text((x * scale, y * scale), value, font=fonts[size], fill=color, anchor=anchor)

    def line(x1: float, y1: float, x2: float, y2: float, color: str, width: float = 1) -> None:
        draw.line((x1 * scale, y1 * scale, x2 * scale, y2 * scale), fill=color, width=round(width * scale))

    def panel(top: int, bottom: int, title: str, points: list[tuple[float, float]], color: str, empty: str) -> None:
        # dol skali pod najslabszym wstrzasem, zeby kazdy mial widoczny slupek
        low = min([3, *(math.ceil(magnitude) - 1 for _, magnitude in points)])
        high = max([6, *(math.floor(magnitude) + 1 for _, magnitude in points)])

        def y_of(magnitude: float) -> float:
            return bottom - (magnitude - low) / (high - low) * (bottom - top)

        text(_LEFT, top - 28, title, 18, _INK, "lm")
        for magnitude in range(low, high + 1):
            line(_LEFT, y_of(magnitude), _RIGHT, y_of(magnitude), _AXIS if magnitude == low else _GRID)
            text(_LEFT - 12, y_of(magnitude), str(magnitude), 16, _MUTED, "rm")
        for hour_slot in range(end - SLOTS_PER_DAY, end + 1):
            moment = datetime.fromtimestamp(hour_slot * SLOT, tz)
            if moment.minute == 0 and moment.hour % 3 == 0:
                x = x_of(hour_slot * SLOT)
                line(x, bottom, x, bottom + 5, _AXIS)
                text(x, bottom + 18, f"{moment:%H:%M}", 16, _MUTED, "mm")
        if not points:
            text((_LEFT + _RIGHT) / 2, (top + bottom) / 2, empty, 18, _MUTED, "mm")
            return
        for at, magnitude in points:
            x, y = x_of(at), y_of(magnitude)
            line(x, bottom, x, y, color, 2)
        for at, magnitude in points:
            x, y = x_of(at), y_of(magnitude)
            draw.ellipse([value * scale for value in (x - 6, y - 6, x + 6, y + 6)], fill=_BACKGROUND)
            draw.ellipse([value * scale for value in (x - 4, y - 4, x + 4, y + 4)], fill=color)
        at, magnitude = max(points, key=lambda point: point[1])
        x = min(max(x_of(at), _LEFT + 20), _RIGHT - 20)
        text(x, y_of(magnitude) - 18, number(magnitude), 18, _INK, "mm")

    text(_LEFT, 38, "sejsmograf, ostatnia doba", 28, _INK, "lm")
    panel(*_PANELS[0], "czat: magnituda wstrząsów (5 = raz na miesiąc)",
          [(tremor.at + SLOT / 2, tremor.magnitude) for tremor in tremors], _CHAT, "spokój, ani jednego wstrząsu")
    panel(*_PANELS[1], "Ziemia: magnituda trzęsień od 4,5 (USGS)",
          [(quake.at, quake.magnitude) for quake in quakes or ()], _EARTH,
          "USGS nie odpowiada" if quakes is None else "spokój, ani jednego trzęsienia")
    output = io.BytesIO()
    image.resize((_WIDTH, _HEIGHT), Image.Resampling.LANCZOS).save(output, format="PNG")
    return output.getvalue()
