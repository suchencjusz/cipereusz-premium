"""Symbioza i alergia: co trzyma sie razem czesciej albo rzadziej, niz wyszloby z przypadku.

Slowa: co pada obok danego slowa i kto uzywa go ponad norme. Osoby: kto z kim bywa w tych samych rozmowach.
Zawsze porownujemy to, co bylo, z tym, ile powinno wyjsc przy samym przypadku.
"""

from __future__ import annotations

import io
import math
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from typing import Callable, Hashable, Iterable, Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .archive import ArchivedMessage
from .epidemic import drawable, shorten
from .text import _STOPWORDS, same_word
from .words import is_form, is_noise, per_million, tokens

DAY = 86400
# "obok" to ta sama wiadomosc albo tyle sasiednich na kanale, najwyzej 10 minut dalej
REACH, _REACH_SECONDS = 3, 600
# co zdarzylo sie tylko w jeden czy dwa dni, to jedna rozmowa, a nie zwyczaj
_MIN_DAYS = 3
# od tylu wystapien na milion slowo jest wypelniaczem (jest, tylko, pan)
_FILLER_PER_MILLION = 1000.0
# progi pewnosci: slow sprawdzamy tysiace, wiec latwiej o przypadek niz przy kilkunastu osobach
_WORD_SURPRISE, _PERSON_SURPRISE = 15.0, 8.0
# tyle ciszy na kanale zaczyna nowa rozmowe
_CONVERSATION_GAP = 900
_MAX_PEOPLE = 20
_MIN_TOGETHER = 8
_PAIR_SIGMAS = 3.0
LIMIT = 8


@dataclass(slots=True)
class Bond:
    """Slowo, osoba albo para osob: ile bylo i ile wyszloby z przypadku."""

    key: Hashable
    observed: int
    expected: float
    # im wiecej, tym trudniej zrzucic to na przypadek
    surprise: float

    @property
    def ratio(self) -> float:
        return self.observed / self.expected


def _compare(key: Hashable, observed: int, total: int, share: float) -> Bond:
    """observed z total trafilo w czesc, na ktora przypada share calego tekstu (test ilorazu wiarygodnosci)."""
    expected = total * share
    rest = total - observed
    surprise = 0.0
    if observed:
        surprise += 2 * observed * math.log(observed / expected)
    if rest:
        surprise += 2 * rest * math.log(rest / (total - expected))
    return Bond(key, observed, expected, surprise)


def _strongest(bonds: Iterable[Bond], limit: int = LIMIT) -> list[Bond]:
    """Najpewniejsze, a pokazane od najmocniejszego przyciagania do najmocniejszej alergii."""
    chosen = sorted(bonds, key=lambda bond: bond.surprise, reverse=True)[:limit]
    return sorted(chosen, key=lambda bond: bond.ratio, reverse=True)


# --- slowa ---------------------------------------------------------------------

@dataclass(slots=True)
class _Line:
    at: float
    author: int
    words: set[str]
    size: int
    near: bool = False


@dataclass(slots=True)
class WordSymbiosis:
    # ile wiadomosci zawiera to slowo
    messages: int
    together: list[Bond]
    apart: list[Bond]
    fans: list[Bond]
    avoiders: list[Bond]


class Neighbourhood:
    """Zbiera, co pada obok slowa. Liczy tylko czas od pierwszego do ostatniego uzycia, bo poza nim nikt go nie unikal."""

    def __init__(self, base: str) -> None:
        self.base = base
        self._hits: Counter[int] = Counter()
        self._hit_days: dict[int, set[int]] = defaultdict(set)
        self._near: Counter[str] = Counter()
        self._near_days: dict[str, set[int]] = defaultdict(set)
        self._near_size = 0
        self._words: Counter[str] = Counter()
        self._sizes: Counter[int] = Counter()
        # to samo z czasu po ostatnim uzyciu; doliczane dopiero, gdy slowo padnie znowu
        self._later_words: Counter[str] = Counter()
        self._later_sizes: Counter[int] = Counter()
        self._recent: dict[int, deque[_Line]] = defaultdict(lambda: deque(maxlen=REACH))
        # kanal -> (ile nastepnych wiadomosci jest jeszcze obok, kiedy padlo slowo)
        self._after: dict[int, tuple[int, float]] = {}

    def add(self, messages: Iterable[ArchivedMessage]) -> None:
        """Wiadomosci od najstarszej; mozna podawac po kawalku."""
        for message in messages:
            words = tokens(message.content)
            if not words:
                continue
            others = {word for word in words if not is_form(word, self.base)}
            line = _Line(message.at, message.author_id, others, len(words))
            recent = self._recent[message.channel_id]
            if any(is_form(word, self.base) for word in words):
                before = [earlier for earlier in recent if message.at - earlier.at <= _REACH_SECONDS]
                if not self._hits:
                    for earlier in before:
                        self._count(earlier)
                self._count(line)
                self._hits[line.author] += 1
                self._hit_days[line.author].add(int(line.at // DAY))
                self._after[message.channel_id] = (REACH, line.at)
                for close in (*before, line):
                    self._mark(close)
            elif self._hits:
                self._count(line)
                left, hit_at = self._after.get(message.channel_id, (0, 0.0))
                if left and line.at - hit_at <= _REACH_SECONDS:
                    self._after[message.channel_id] = (left - 1, hit_at)
                    self._mark(line)
            recent.append(line)

    def _count(self, line: _Line) -> None:
        self._later_words.update(line.words)
        self._later_sizes[line.author] += line.size

    def _mark(self, line: _Line) -> None:
        """Wiadomosc jest obok slowa."""
        self._words.update(self._later_words)
        self._sizes.update(self._later_sizes)
        self._later_words.clear()
        self._later_sizes.clear()
        if line.near:
            return
        line.near = True
        self._near.update(line.words)
        self._near_size += line.size
        for word in line.words:
            self._near_days[word].add(int(line.at // DAY))

    def result(self) -> WordSymbiosis | None:
        if not self._hits:
            return None
        total = self._sizes.total()
        words = [
            _compare(word, self._near[word], count, self._near_size / total)
            for word, count in self._words.items()
            if not is_noise(word) and word not in _STOPWORDS and per_million(word) < _FILLER_PER_MILLION
        ]
        words = sorted((bond for bond in words if bond.surprise >= _WORD_SURPRISE), key=lambda bond: -bond.surprise)
        together, apart = [], []
        for bond in words:
            if bond.ratio >= 2 and len(self._near_days[bond.key]) >= _MIN_DAYS:
                chosen = together
            elif bond.ratio <= 0.5:
                chosen = apart
            else:
                continue
            # kebab, kebaba i kebabem to jedno slowo, zostaje najpewniejsza forma
            if not any(same_word(bond.key, other.key) for other in chosen):
                chosen.append(bond)

        messages = self._hits.total()
        people = [_compare(who, self._hits[who], messages, size / total) for who, size in self._sizes.items()]
        people = [bond for bond in people if bond.surprise >= _PERSON_SURPRISE]
        return WordSymbiosis(
            messages, _strongest(together), _strongest(apart),
            fans=_strongest(bond for bond in people if bond.ratio >= 1.5 and len(self._hit_days[bond.key]) >= _MIN_DAYS),
            avoiders=_strongest(bond for bond in people if bond.ratio <= 0.5),
        )


# --- osoby ---------------------------------------------------------------------

@dataclass(slots=True)
class PeopleSymbiosis:
    conversations: int
    together: list[Bond]
    apart: list[Bond]


class Conversations:
    """Dzieli kanaly na rozmowy: kwadrans ciszy zaczyna nowa."""

    def __init__(self) -> None:
        # poczatek i kto pisal, tylko rozmowy co najmniej dwoch osob
        self._done: list[tuple[float, frozenset[int]]] = []
        # kanal -> poczatek, ostatnia wiadomosc, osoby
        self._open: dict[int, tuple[float, float, set[int]]] = {}

    def add(self, messages: Iterable[ArchivedMessage]) -> None:
        """Wiadomosci od najstarszej; mozna podawac po kawalku."""
        for message in messages:
            start, last, people = self._open.get(message.channel_id, (message.at, message.at, set()))
            if message.at - last > _CONVERSATION_GAP:
                self._close(start, people)
                start, people = message.at, set()
            people.add(message.author_id)
            self._open[message.channel_id] = (start, message.at, people)

    def _close(self, start: float, people: set[int]) -> None:
        if len(people) > 1:
            self._done.append((start, frozenset(people)))

    def result(self) -> PeopleSymbiosis:
        for start, _last, people in self._open.values():
            self._close(start, people)
        self._open.clear()
        return people_symbiosis(self._done)


def _group_odds(weights: np.ndarray, skipped: np.ndarray, largest: int) -> np.ndarray:
    """[wiersz, k]: suma iloczynow wag po wszystkich grupach k osob, bez osob pominietych w danym wierszu."""
    sums = np.zeros((len(skipped), largest + 1))
    sums[:, 0] = 1
    for person, weight in enumerate(weights):
        sums[:, 1:] += np.where(skipped[:, person], 0, weight)[:, None] * sums[:, :-1]
    return sums


def _chances(groups: Sequence[frozenset[int]], pairs: Sequence[tuple[int, int]]) -> dict[int, np.ndarray]:
    """Dla kazdej wielkosci rozmowy: szansa, ze przypadkiem trafi do niej dana para.

    Przypadek to losowanie, w ktorym kazda rozmowa ma tyle osob co naprawde, a kazda osoba srednio tyle
    rozmow co naprawde. Bez tego gaduly wychodzilyby w parze z kazdym.
    """
    joined = Counter(person for group in groups for person in group)
    people = sorted(joined)
    index = {person: number for number, person in enumerate(people)}
    sizes = Counter(map(len, groups))
    column, times = np.array(list(sizes)), np.array(list(sizes.values()))
    wanted = np.array([joined[person] for person in people], dtype=float)
    everyone = np.zeros((1, len(people)), dtype=bool)
    alone = np.eye(len(people), dtype=bool)
    weights = wanted / wanted.mean()
    for _ in range(40):
        inside = weights[:, None] * _group_odds(weights, alone, column.max())[:, column - 1]
        weights = weights * wanted / (inside / _group_odds(weights, everyone, column.max())[0, column] @ times)
        # kto jest w kazdej rozmowie, dostawalby wage bez konca
        weights = np.clip(weights / np.median(weights), 1e-4, 1e4)

    chances = np.zeros((len(pairs), len(column)))
    present = [row for row, pair in enumerate(pairs) if pair[0] in index and pair[1] in index]
    if present:
        first, second = (np.array([index[pairs[row][side]] for row in present]) for side in (0, 1))
        odds = _group_odds(weights, alone[first] | alone[second], column.max())[:, column - 2]
        whole = _group_odds(weights, everyone, column.max())[0, column]
        chances[present] = (weights[first] * weights[second])[:, None] * odds / whole
    return {int(size): chances[:, number] for number, size in enumerate(column)}


def people_symbiosis(conversations: Sequence[tuple[float, frozenset[int]]]) -> PeopleSymbiosis:
    """conversations: (poczatek, osoby), co najmniej dwie osoby w kazdej."""
    joined = Counter(person for _, group in conversations for person in group)
    regulars = sorted(person for person, _ in joined.most_common(_MAX_PEOPLE))
    pairs = list(combinations(regulars, 2))
    if not pairs:
        return PeopleSymbiosis(len(conversations), [], [])
    # miesiac z miesiacem, zeby ktos nowy nie "unikal" kogos, kto odszedl przed nim
    months: dict[int, list[tuple[float, frozenset[int]]]] = defaultdict(list)
    for start, group in conversations:
        months[int(start // (30 * DAY))].append((start, group))
    observed, expected, spread = (np.zeros(len(pairs)) for _ in range(3))
    for month in months.values():
        chances = _chances([group for _, group in month], pairs)
        # rozmowy z jednego dnia nie sa niezalezne, wiec rozrzut liczymy calymi dniami
        days: dict[int, np.ndarray] = defaultdict(lambda: np.zeros(len(pairs)))
        for start, group in month:
            together = np.array([first in group and second in group for first, second in pairs])
            observed += together
            expected += chances[len(group)]
            days[int(start // DAY)] += together - chances[len(group)]
        spread += sum(day ** 2 for day in days.values())
    bonds = []
    for pair, was, chance, noise in zip(pairs, observed, expected, spread):
        if max(was, chance) >= _MIN_TOGETHER and noise > 0:
            bonds.append(Bond(pair, int(was), float(chance), float(abs(was - chance) / math.sqrt(noise))))
    bonds = [bond for bond in bonds if bond.surprise >= _PAIR_SIGMAS]
    return PeopleSymbiosis(
        len(conversations),
        together=_strongest(bond for bond in bonds if bond.ratio >= 1.2),
        apart=_strongest(bond for bond in bonds if bond.ratio <= 1 / 1.2),
    )


# --- opis i wykres ---------------------------------------------------------------

def strength(bond: Bond) -> str:
    """Np. "6 razy częściej (12, z przypadku 2)"."""
    chance = f"{bond.expected:.{0 if bond.expected >= 10 else 1}f}".replace(".", ",")
    if not bond.observed:
        return f"ani razu (z przypadku {chance})"
    times, word = (bond.ratio, "częściej") if bond.ratio >= 1 else (1 / bond.ratio, "rzadziej")
    shown = f"{times:.{0 if times >= 10 else 1}f}".replace(".", ",").removesuffix(",0")
    return f"{shown}× {word} ({bond.observed}, z przypadku {chance})"


_FONT = Path(__file__).with_name("fonts") / "ComicNeue-Bold.ttf"
_BACKGROUND, _INK, _MUTED, _GRID, _AXIS = "#191919", "#efefef", "#9c9c9c", "#303030", "#6a6a6a"
_TOGETHER, _APART = "#338ced", "#e76624"
_WIDTH, _LEFT, _RIGHT, _NOTE = 1100, 280, 740, 765
_ROW = 34


def render(title: str, panels: Sequence[tuple[str, Sequence[Bond]]], label: Callable[[Bond], str]) -> bytes:
    """Slupki od srodka (tyle, ile z przypadku): w prawo czesciej, w lewo rzadziej. Skala logarytmiczna."""
    scale = 2
    fonts = {size: ImageFont.truetype(str(_FONT), size * scale) for size in (15, 18, 28)}
    height = 74 + sum(92 + len(bonds) * _ROW for _, bonds in panels)
    image = Image.new("RGB", (_WIDTH * scale, height * scale), _BACKGROUND)
    draw = ImageDraw.Draw(image)

    def text(x: float, y: float, value: str, size: int, color: str, anchor: str, width: float = _WIDTH) -> None:
        value = shorten(drawable(value, fonts[size]), width * scale, fonts[size])
        draw.text((x * scale, y * scale), value, font=fonts[size], fill=color, anchor=anchor)

    text(30, 38, title, 28, _INK, "lm", _WIDTH - 60)
    top = 74
    for heading, bonds in panels:
        text(30, top + 12, heading, 18, _INK, "lm", _WIDTH - 60)
        ratios = [math.log2(bond.ratio) for bond in bonds if bond.observed]
        # pelne potegi dwojki na obu koncach; "ani razu" siega do lewego brzegu
        low = math.floor(min([0.0, *ratios]))
        if any(not bond.observed for bond in bonds):
            low = min(low - 1, -2)
        high = math.ceil(max([0.0, *ratios]))
        if low == high:
            high = 1

        def x_of(power: float) -> float:
            return _LEFT + (power - low) / (high - low) * (_RIGHT - _LEFT)

        first, bottom = top + 32, top + 32 + len(bonds) * _ROW
        step = max(1, math.ceil((high - low) / 5))
        for power in range(low, high + 1):
            # podpis zera zawsze, reszta co step od niego
            if power % step:
                continue
            x = x_of(power)
            draw.line((x * scale, first * scale, x * scale, bottom * scale), fill=_AXIS if power == 0 else _GRID, width=scale)
            name = "przypadek" if power == 0 else f"{2 ** abs(power)}× {'częściej' if power > 0 else 'rzadziej'}"
            text(x, bottom + 16, name, 15, _MUTED, "mm")
        for number, bond in enumerate(bonds):
            y = first + (number + 0.5) * _ROW
            text(_LEFT - 20, y, label(bond), 18, _INK, "rm", _LEFT - 50)
            end, middle = x_of(math.log2(bond.ratio) if bond.observed else low), x_of(0)
            left, right = sorted((end, middle))
            draw.rounded_rectangle(
                [value * scale for value in (left, y - 8, max(right, left + 2), y + 8)], radius=4 * scale,
                fill=_TOGETHER if end > middle else _APART,
                corners=(end < middle, end > middle, end > middle, end < middle),
            )
            text(_NOTE, y, strength(bond), 15, _MUTED, "lm", _WIDTH - _NOTE - 10)
        top = bottom + 60
    output = io.BytesIO()
    image.resize((_WIDTH, height), Image.Resampling.LANCZOS).save(output, format="PNG")
    return output.getvalue()
