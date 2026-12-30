"""Rownolegly serwer: kopie ludzi z archiwum, ktore same przezywaja sztuczne dni.

Bez modelu jezykowego. Kopia nie pisze zdan, tylko zdarzenia: osoba, chwila, kanal, temat.
To proces Hawkesa: kazdy zaczyna sam z siebie o swoich porach, a kazda wiadomosc na chwile podnosi szanse,
ze na tym samym kanale odezwa sie inni. Kto kogo i jak szybko pobudza, dopasowuje algorytm EM.
Kazde sztuczne zdarzenie pamieta, czyje wiadomosci do niego doprowadzily, wiec swiat bez jednej osoby
to te same dni bez niej i bez wszystkiego, co z jej wiadomosci wyniklo.
"""

from __future__ import annotations

import io
import math
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .archive import ArchivedMessage
from .double import DAY_START, day_of
from .epidemic import drawable, shorten
from .text import _STOPWORDS
from .words import COMMON_PER_MILLION, is_noise, per_million, tokens

# uczymy sie z ostatniego pol roku, a nowsze dni licza sie mocniej
DAYS = 180
_HALF_LIFE = 45
TEST_DAYS = 30
MIN_DAYS = 60
MIN_MESSAGES = 500
# przy limicie zostaja najnowsze wiadomosci
MAX_MESSAGES = 100_000
# mniej piszacy trafiaja razem do "reszty"
MAX_PEOPLE, MIN_PERSON = 30, 50
RUNS = 1000
# na bardzo gadatliwym serwerze przebiegow jest mniej, zeby nie zapchac pamieci
_MAX_EVENTS = 1_500_000
OTHERS = 0

# reakcja przychodzi srednio po 45 s, 6 min albo po godzinie; ile ktorej, wychodzi z danych
_TAUS = np.array([45.0, 360.0, 3600.0])
_ROUNDS = 60
# tyle wiadomosci bez odpowiedzi doliczamy kazdej parze, zeby jeden przypadek nie robil z nikogo prowodyra
_CAUTION = 10.0
# srednio mniej niz jedna reakcja na wiadomosc, inaczej rozmowa nigdy by sie nie skonczyla
_MAX_BRANCHING = 0.95
_DAY = 86400

# temat to charakterystyczne slowo z odmianami; wiadomosci bez takiego slowa ciagna temat rozmowy
_TOPIC_SECONDS = 600
_CONVERSATION_GAP = 900
MAX_TOPICS = 40
# "po kim": poprzednia wiadomosc na kanale, najwyzej tyle wczesniej
_REPLY_SECONDS = 600
# sprawdzian zaliczony, gdy zgodnosc to co najmniej tyle z tego, co dalby idealny symulator
PASS = 0.85
COUNT_MARGIN = 0.25


# --- dane z archiwum -------------------------------------------------------------

class Collector:
    """Zbiera wiadomosci po kawalku. places: id z archiwum -> kanal, na ktorym je liczyc (watek to jego kanal)."""

    def __init__(self, places: Mapping[int, int]) -> None:
        self._places = places
        self.rows: list[tuple[float, int, int, tuple[str, ...]]] = []

    def add(self, messages: Iterable[ArchivedMessage]) -> None:
        for message in messages:
            words = tuple(sys.intern(word) for word in tokens(message.content) if not is_noise(word))
            self.rows.append((message.at, message.author_id, self._places[message.channel_id], words))
        del self.rows[:-MAX_MESSAGES]


@dataclass(slots=True)
class Events:
    """Wiadomosci albo sztuczne zdarzenia, kolumnami; osoby, kanaly i tematy to numery."""

    # sekundy; w sztucznych dniach od poczatku dnia
    at: np.ndarray
    who: np.ndarray
    place: np.ndarray
    # 0 = bez tematu
    topic: np.ndarray
    # date.toordinal(), a w sztucznych numer przebiegu
    day: np.ndarray
    # godzina od poczatku dnia czatu
    hour: np.ndarray
    # bit na kazda osobe, bez ktorej tego zdarzenia by nie bylo; tylko w sztucznych
    roots: np.ndarray | None = None

    def __len__(self) -> int:
        return len(self.at)

    def pick(self, mask: np.ndarray) -> Events:
        return Events(*(
            None if column is None else column[mask]
            for column in (self.at, self.who, self.place, self.topic, self.day, self.hour, self.roots)
        ))


def _same_family(first: str, second: str) -> bool:
    """Odmiany jednego slowa: kebab i kebabem, wojna i wojny."""
    needed = max(4, min(len(first), len(second)) - 1)
    return first[:needed] == second[:needed] and abs(len(first) - len(second)) <= 3


def find_topics(rows: Sequence[tuple[float, int, int, tuple[str, ...]]], banned: set[str]) -> tuple[list[str], dict[str, int]]:
    """Nazwy tematow (numer 0 to brak) i slowo -> numer tematu.

    Temat pada czesciej niz w normalnej polszczyznie i skupia sie w rozmowach; wypelniacz ("nwm") jest wszedzie po trochu.
    """
    counts: Counter[str] = Counter()
    for *_, found in rows:
        counts.update(found)
    heads: dict[str, list[str]] = defaultdict(list)
    family: dict[str, str] = {}
    for word, _ in counts.most_common():
        if len(word) < 4 or word in _STOPWORDS:
            continue
        head = next((other for other in heads[word[:4]] if _same_family(word, other)), None)
        if head is None:
            heads[word[:4]].append(word)
        family[word] = head or word

    used: Counter[str] = Counter()
    talks: Counter[str] = Counter()
    people: dict[str, set[int]] = defaultdict(set)
    days: dict[str, set[int]] = defaultdict(set)
    # kanal -> ostatnia wiadomosc i slowa, ktore juz padly w tej rozmowie
    open_talks: dict[int, tuple[float, set[str]]] = {}
    for at, author, place, found in rows:
        last, seen = open_talks.get(place, (-math.inf, set()))
        if at - last > _CONVERSATION_GAP:
            seen = set()
        for word in {family[word] for word in found if word in family}:
            used[word] += 1
            talks[word] += word not in seen
            seen.add(word)
            people[word].add(author)
            days[word].add(int(at // _DAY))
        open_talks[place] = (at, seen)

    total = max(1, sum(counts.values()))
    scores = {}
    for word, count in used.items():
        if count < 10 or len(people[word]) < 2 or len(days[word]) < 4 or count < 1.3 * talks[word]:
            continue
        common = per_million(word)
        if common >= COMMON_PER_MILLION or any(word.startswith(name) for name in banned if len(name) >= 4):
            continue
        lift = math.log2((1e6 * count / total + 1) / (common + 1))
        if lift >= 2:
            scores[word] = lift * math.log(count)
    names = sorted(scores, key=lambda word: (-scores[word], word))[:MAX_TOPICS]
    numbers = {word: number for number, word in enumerate(names, 1)}
    return ["", *names], {word: numbers[head] for word, head in family.items() if head in numbers}


def to_events(
    rows: Sequence[tuple[float, int, int, tuple[str, ...]]], people: Sequence[int], places: Sequence[int],
    topic_words: Mapping[str, int], tz: tzinfo,
) -> tuple[Events, np.ndarray, np.ndarray]:
    """Zdarzenia, a do tego: temat rozmowy przed wiadomoscia i temat z jej wlasnych slow (0 = brak)."""
    person_number = {person: number for number, person in enumerate(people)}
    place_number = {place: number for number, place in enumerate(places)}
    context: dict[int, tuple[float, int]] = {}
    columns: list[tuple] = []
    for at, author, place, found in rows:
        last, before = context.get(place, (-math.inf, 0))
        if at - last > _TOPIC_SECONDS:
            before = 0
        own = next((topic_words[word] for word in found if word in topic_words), 0)
        context[place] = (at, own or before)
        hour = (datetime.fromtimestamp(at, tz).hour - DAY_START) % 24
        columns.append((
            at, person_number.get(author, OTHERS), place_number[place], own or before, day_of(at, tz), hour, before, own,
        ))
    table = np.array(columns)
    whole = table[:, 1:].astype(np.int64)
    return Events(table[:, 0], *(whole[:, column] for column in range(5))), whole[:, 5], whole[:, 6]


# --- uczenie ----------------------------------------------------------------------

@dataclass(slots=True)
class Model:
    # ile wiadomosci na godzine osoba zaczyna sama z siebie: [osoba, dzien roboczy/weekend, godzina]
    base: np.ndarray
    # gdzie je zaczyna: [osoba, kanal], wiersze sumuja sie do 1
    base_place: np.ndarray
    # ile wiadomosci osoby wywoluje srednio jedna wiadomosc innej: [kto, po kim, tempo]
    pull: np.ndarray
    # ile razy chetniej niz przecietnie osoba reaguje na tym kanale; 0, gdy tam nie bywa: [osoba, kanal]
    presence: np.ndarray
    # szansa na nowy temat, gdy rozmowa go nie ma, i na zmiane, gdy juz ma
    starts: np.ndarray
    switches: np.ndarray
    # o czym osoba mowi: [osoba, temat], wiersze sumuja sie do 1 (albo zera, gdy tematow nie ma)
    tastes: np.ndarray
    # ile wiadomosci osoby przypada na reakcje po kazdej innej: [kto, po kim]
    credit: np.ndarray


def _is_weekend(days: np.ndarray) -> np.ndarray:
    # toordinal() % 7: niedziela to 0, sobota 6
    return np.isin(days % 7, (0, 6)).astype(np.int64)


def _echoes(events: Events, people: int, places: int) -> np.ndarray:
    """Dla kazdej wiadomosci: jak mocno trzymaja jeszcze wczesniejsze na tym kanale, [wiadomosc, po kim, tempo]."""
    result = np.empty((len(events), people, len(_TAUS)), dtype=np.float32)
    state = np.zeros((places, people, len(_TAUS)))
    last = [-math.inf] * places
    rates = 1 / _TAUS
    for number, (at, who, place) in enumerate(zip(events.at.tolist(), events.who.tolist(), events.place.tolist())):
        here = state[place]
        here *= np.exp((last[place] - at) * rates)
        result[number] = here * rates
        here[who] += 1
        last[place] = at
    return result


def _shares(counts: np.ndarray, toward: np.ndarray, prior: float) -> np.ndarray:
    """Udzialy w wierszach, przy malych liczbach sciagniete do ogolnych."""
    mixed = counts + prior * toward / max(1e-12, toward.sum())
    return mixed / np.maximum(1e-12, mixed.sum(axis=1, keepdims=True))


def fit(
    events: Events, before: np.ndarray, own: np.ndarray, echoes: np.ndarray, first_day: int, end_day: int,
    people: int, places: int, topics: int,
) -> Model:
    """Model z dni od first_day do end_day (bez niego); events to tylko wiadomosci z tych dni."""
    weights = 0.5 ** ((end_day - events.day) / _HALF_LIFE)
    calendar = np.arange(first_day, end_day)
    kinds = np.bincount(_is_weekend(calendar), 0.5 ** ((end_day - calendar) / _HALF_LIFE), minlength=2)
    slots = _is_weekend(events.day) * 24 + events.hour

    written = np.zeros((people, places))
    np.add.at(written, (events.who, events.place), weights)
    presence = np.ones((people, places))

    # od poczatku pol na pol: sam z siebie albo reakcja
    pull = np.full((people, people, len(_TAUS)), 0.5 / (people * len(_TAUS)))
    everyone = np.bincount(slots, weights, minlength=48)
    base = np.zeros((people, 48))
    base_place = np.zeros((people, places))
    credit = np.zeros((people, people))
    for person in range(people):
        mine = events.who == person
        if not mine.any():
            pull[person] = 0
            continue
        weight, slot, place = weights[mine], slots[mine], events.place[mine]
        heard = echoes[mine]
        alone = weight / 2
        for _ in range(_ROUNDS):
            shape = _shares(np.bincount(slot, alone, minlength=48)[None], everyone, 5.0)[0]
            hourly = alone.sum() * shape / np.repeat(np.maximum(1e-9, kinds), 24)
            # miejsce startu tez sie liczy: na kanale, na ktorym nikt nie zaczyna, wiadomosc jest raczej reakcja
            where = _shares(np.bincount(place, alone, minlength=places)[None], written[person], 2.0)[0]
            spontaneous = hourly[slot] * where[place] / 3600
            parts = heard * pull[person] * presence[person, place][:, None, None]
            whole = np.maximum(1e-30, spontaneous + parts.sum(axis=(1, 2)))
            alone = weight * spontaneous / whole
            caused = np.tensordot(weight / whole, parts, axes=1)
            pull[person] = caused / ((written @ presence[person])[:, None] + _CAUTION)
            # reakcje na kanale do tylu, ile by ich bylo, gdyby osoba byla wszedzie taka sama
            reactions = np.bincount(place, weight - alone, minlength=places)
            presence[person] = (reactions + _CAUTION) / (pull[person].sum(axis=1) @ written + _CAUTION)
        base[person], base_place[person] = hourly, where
        credit[person] = caused.sum(axis=1)
    for place in range(places):
        strength = np.abs(np.linalg.eigvals(pull.sum(axis=2) * presence[:, place][:, None])).max()
        if strength > _MAX_BRANCHING:
            presence[:, place] *= _MAX_BRANCHING / strength

    def rate(asked: np.ndarray, happened: np.ndarray) -> np.ndarray:
        """Czestosc na osobe, przy malych liczbach sciagnieta do sredniej."""
        overall = (asked & happened).sum() / max(1, asked.sum())
        hits = np.bincount(events.who[asked & happened], minlength=people)
        return (hits + 10 * overall) / (np.bincount(events.who[asked], minlength=people) + 10)

    said = np.zeros((people, topics))
    np.add.at(said, (events.who, own), 1)
    said[:, 0] = 0
    return Model(
        base.reshape(people, 2, 24), base_place, pull, presence,
        rate(before == 0, own > 0), rate(before > 0, (own > 0) & (own != before)),
        _shares(said, said.sum(axis=0), 3.0), credit,
    )


# --- sztuczne dni --------------------------------------------------------------------

def _draw(table: np.ndarray, rows: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Dla kazdego rows losuje kolumne z szansami z tego wiersza (wiersze sumuja sie do 1)."""
    edges = (np.cumsum(table, axis=1) + np.arange(len(table))[:, None]).ravel()
    found = np.searchsorted(edges, rows + rng.random(len(rows)), side="right") - rows * table.shape[1]
    return np.clip(found, 0, table.shape[1] - 1)


def simulate(model: Model, weekends: np.ndarray, rng: np.random.Generator) -> Events:
    """Po jednym sztucznym dniu na kazda pozycje weekends (0 roboczy, 1 weekend)."""
    people, places = model.base_place.shape
    paces = len(_TAUS)
    has_topics = bool(model.tastes.any())

    def new_topics(who: np.ndarray, chance: np.ndarray) -> np.ndarray:
        """Nowy temat albo 0."""
        if not has_topics:
            return np.zeros(len(who), dtype=np.int64)
        return np.where(rng.random(len(who)) < chance[who], _draw(model.tastes, who, rng), 0)

    # sami z siebie
    counts = rng.poisson(model.base[:, weekends].transpose(1, 0, 2))
    day, who, hour = (np.repeat(column, counts.ravel()) for column in np.indices(counts.shape).reshape(3, -1))
    at = (hour + rng.random(len(hour))) * 3600
    place = _draw(model.base_place, who, rng) if len(who) else who
    waves = [(at, who, place, new_topics(who, model.starts), day, np.int64(1) << who)]

    # reakcje, reakcje na reakcje i tak dalej; wiersz tabeli to kanal i osoba, po ktorej ktos sie odzywa
    means = np.einsum("ijb,ic->cjib", model.pull, model.presence).reshape(places * people, people * paces)
    totals = means.sum(axis=1)
    choices = means / np.maximum(1e-12, totals)[:, None]
    while len(waves[-1][0]):
        at, who, place, topic, day, roots = waves[-1]
        source = place * people + who
        parent = np.repeat(np.arange(len(at)), rng.poisson(totals[source]))
        if not len(parent):
            break
        who, pace = np.divmod(_draw(choices, source[parent], rng), paces)
        delay = rng.exponential(_TAUS[pace])
        kept = at[parent] + delay < _DAY
        parent, who, delay = parent[kept], who[kept], delay[kept]
        going = np.where(delay <= _TOPIC_SECONDS, topic[parent], 0)
        fresh = np.where(going > 0, new_topics(who, model.switches), new_topics(who, model.starts))
        waves.append((
            at[parent] + delay, who, place[parent], np.where(fresh > 0, fresh, going), day[parent],
            roots[parent] | (np.int64(1) << who),
        ))
    at, who, place, topic, day, roots = (np.concatenate(columns) for columns in zip(*waves))
    order = np.lexsort((at, day))
    at = at[order]
    return Events(at, who[order], place[order], topic[order], day[order], (at // 3600).astype(np.int64), roots[order])


# --- sprawdzian ------------------------------------------------------------------------

@dataclass(slots=True)
class Check:
    """Jak symulacja trafila w miesiac, ktorego nie widziala. Udzialy: 1 to idealna zgodnosc."""

    kind: str
    score: float
    # to samo dla zgadywania "bedzie jak w poprzednim miesiacu"
    naive: float
    passed: bool


def _pairs(events: Events, people: int) -> np.ndarray:
    """Kto po kim: ile razy osoba (kolumna) odezwala sie zaraz po innej (wiersz)."""
    order = np.lexsort((events.at, events.place, events.day))
    who, place, day, at = (column[order] for column in (events.who, events.place, events.day, events.at))
    near = (
        (who[1:] != who[:-1]) & (place[1:] == place[:-1]) & (day[1:] == day[:-1]) & (at[1:] - at[:-1] <= _REPLY_SECONDS)
    )
    return np.bincount(who[:-1][near] * people + who[1:][near], minlength=people * people)


def _overlap(first: np.ndarray, second: np.ndarray) -> float:
    """Wspolna czesc dwoch rozkladow, od 0 do 1."""
    if not first.sum() or not second.sum():
        return 0.0
    return float(np.minimum(first / first.sum(), second / second.sum()).sum())


def compare(real: Events, earlier: Events, model: Model, first_day: int, rng: np.random.Generator) -> tuple[list[Check], int, int]:
    """Sprawdziany oraz ile wiadomosci bylo i ile wyszlo symulacji."""
    people, places = model.base_place.shape
    topics = model.tastes.shape[1]
    calendar = np.arange(first_day, first_day + TEST_DAYS)
    months = max(4, min(20, int(_MAX_EVENTS / 3 / max(1, len(earlier)))))
    made = simulate(model, np.tile(_is_weekend(calendar), months), rng)
    one = made.pick(made.day < TEST_DAYS)
    expected = len(made) / months

    def off(guess: float) -> float:
        return max(0.0, 1 - abs(guess - len(real)) / max(1, len(real)))

    checks = [Check("count", off(expected), off(len(earlier)), off(expected) >= 1 - COUNT_MARGIN)]
    measures = {
        "people": lambda events: np.bincount(events.who, minlength=people),
        "hours": lambda events: np.bincount(events.hour, minlength=24),
        "places": lambda events: np.bincount(events.place, minlength=places),
        "after": lambda events: _pairs(events, people),
        "topics": lambda events: np.bincount(events.topic, minlength=topics)[1:],
    }
    for kind, measure in measures.items():
        actual = measure(real)
        if not actual.sum():
            continue
        typical = measure(made)
        score = _overlap(actual, typical)
        # jeden miesiac to loteria, wiec nawet idealny symulator nie dalby 100%
        ideal = _overlap(measure(one), typical)
        checks.append(Check(kind, score, _overlap(actual, measure(earlier)), score >= PASS * ideal))
    return checks, len(real), round(expected)


# --- calosc -------------------------------------------------------------------------------

@dataclass(slots=True)
class World:
    """Srednio na dzien, ze wszystkich przebiegow."""

    people: np.ndarray
    hours: np.ndarray
    topics: np.ndarray
    # ile wiadomosci w kazdym przebiegu
    totals: np.ndarray


@dataclass(slots=True)
class Copy:
    """Czego bot nauczyl sie o jednej osobie."""

    messages: int
    # godziny czasu lokalnego
    hours: Counter[int]
    # numer kanalu albo tematu i liczba wiadomosci
    places: list[tuple[int, int]]
    topics: list[tuple[int, int]]
    # po kim sie odzywa i jaka to czesc jej wiadomosci
    after: list[tuple[int, float]]
    # mediana sekund od czyjejs wiadomosci; None, gdy prawie nikomu nie odpowiada
    seconds: float | None


@dataclass(slots=True)
class Study:
    # numer -> id; pod OTHERS sa razem wszyscy, ktorzy pisza za malo na wlasna kopie
    people: list[int]
    places: list[int]
    topics: list[str]
    days: int
    messages: int
    model: Model
    checks: list[Check]
    real_month: int
    simulated_month: int
    runs: int
    everyone: World
    # osoba -> swiat bez niej
    without: dict[int, World]
    copies: dict[int, Copy]

    def a_day(self, weekend: bool, rng: np.random.Generator) -> Events:
        return simulate(self.model, np.array([int(weekend)]), rng)


def _world(events: Events, runs: int, people: int, topics: int) -> World:
    return World(
        np.bincount(events.who, minlength=people) / runs,
        np.bincount(events.hour, minlength=24) / runs,
        np.bincount(events.topic, minlength=topics) / runs,
        np.bincount(events.day, minlength=runs),
    )


def _copy(person: int, events: Events, own: np.ndarray, credit: np.ndarray) -> Copy:
    mine = events.who == person
    order = np.lexsort((events.at, events.place))
    who, place, at = events.who[order], events.place[order], events.at[order]
    gaps = at[1:] - at[:-1]
    answers = gaps[(who[1:] == person) & (who[:-1] != person) & (place[1:] == place[:-1]) & (gaps <= _CONVERSATION_GAP)]
    others = dict(enumerate(credit[person].tolist()))
    # czyli jaka czesc reakcji na innych; wlasne wiadomosci pod rzad nie sa reakcja
    del others[person]
    whole = sum(others.values())
    after = [(other, value / whole) for other, value in others.items() if other != OTHERS and value > 0.05 * whole]
    said = own[mine]
    return Copy(
        int(mine.sum()),
        Counter(((events.hour[mine] + DAY_START) % 24).tolist()),
        Counter(events.place[mine].tolist()).most_common(3),
        Counter(said[said > 0].tolist()).most_common(3),
        sorted(after, key=lambda item: -item[1])[:3],
        float(np.median(answers)) if len(answers) >= 10 else None,
    )


def study(
    rows: Sequence[tuple[float, int, int, tuple[str, ...]]], today: int, tz: tzinfo, banned: set[str], seed: int = 0
) -> Study | str:
    """Wszystko naraz: uczenie, sprawdzian i swiaty bez kazdej z osob. today: dzien, ktory jeszcze trwa."""
    rows = [row for row in rows if day_of(row[0], tz) < today]
    first_day = day_of(rows[0][0], tz) if rows else today
    if today - first_day < MIN_DAYS or len(rows) < MIN_MESSAGES:
        return (
            f"za mało archiwum: {len(rows)} wiadomości z {today - first_day} dni, "
            f"a potrzeba {MIN_MESSAGES} z co najmniej {MIN_DAYS} dni"
        )
    rng = np.random.default_rng(seed)
    test_day = today - TEST_DAYS
    old = [row for row in rows if day_of(row[0], tz) < test_day]
    if len(old) < MIN_MESSAGES / 2 or len(old) == len(rows):
        return f"nie mam na czym zrobić sprawdzianu: za mało pisaliście przed ostatnimi {TEST_DAYS} dniami albo w ich trakcie"
    active = Counter(author for _, author, _, _ in rows)
    people = [OTHERS, *(author for author, count in active.most_common(MAX_PEOPLE) if count >= MIN_PERSON)]
    places = sorted({place for _, _, place, _ in rows})

    def learn(chosen: Sequence, end_day: int, topic_words: Mapping[str, int], topics: int) -> tuple[Events, np.ndarray, Model]:
        events, before, own = to_events(chosen, people, places, topic_words, tz)
        echoes = _echoes(events, len(people), len(places))
        model = fit(events, before, own, echoes, first_day, end_day, len(people), len(places), topics)
        return events, own, model

    # do sprawdzianu nawet tematy wybieramy bez ostatniego miesiaca
    names, topic_words = find_topics(old, banned)
    past, _, model = learn(old, test_day, topic_words, len(names))
    real, _, _ = to_events(rows[len(old):], people, places, topic_words, tz)
    checks, real_month, simulated_month = compare(real, past.pick(past.day >= test_day - TEST_DAYS), model, test_day, rng)

    names, topic_words = find_topics(rows, banned)
    events, own, model = learn(rows, today, topic_words, len(names))
    runs = int(min(RUNS, max(100, _MAX_EVENTS / (len(rows) / (today - first_day)))))
    # dwa dni z siedmiu to weekend
    made = simulate(model, (np.arange(runs) % 7 >= 5).astype(np.int64), rng)
    without = {
        person: _world(made.pick((made.roots >> number) & 1 == 0), runs, len(people), len(names))
        for number, person in enumerate(people) if number != OTHERS
    }
    return Study(
        people, places, names, today - first_day, len(rows), model, checks, real_month, simulated_month, runs,
        _world(made, runs, len(people), len(names)), without,
        {person: _copy(number, events, own, model.credit) for number, person in enumerate(people) if number != OTHERS},
    )


def losses(before: np.ndarray, after: np.ndarray, least: float, skip: Iterable[int] = ()) -> list[tuple[int, float]]:
    """Numer i jaka czesc znika, od najwiekszej straty; least: tyle na dzien musi byc przedtem."""
    skipped = {OTHERS, *skip}
    found = [
        (number, float(1 - after[number] / value)) for number, value in enumerate(before)
        if number not in skipped and value >= least
    ]
    return sorted(found, key=lambda item: -item[1])


def longest_talk(events: Events) -> Events:
    """Najwiecej wiadomosci na jednym kanale bez kwadransa ciszy; events to jeden dzien."""
    order = np.lexsort((events.at, events.place))
    at, place = events.at[order], events.place[order]
    talk = np.concatenate(([0], np.cumsum((place[1:] != place[:-1]) | (at[1:] - at[:-1] > _CONVERSATION_GAP))))
    return events.pick(order[talk == np.bincount(talk).argmax()])


# --- rysunki ---------------------------------------------------------------------------------

_FONT = Path(__file__).with_name("fonts") / "ComicNeue-Bold.ttf"
_BACKGROUND, _INK, _MUTED, _GRID, _AXIS = "#191919", "#efefef", "#9c9c9c", "#303030", "#6a6a6a"
_COLORS = ("#338ced", "#e76624", "#1baf7a")
_WIDTH, _SCALE = 1100, 2
_MAX_ROWS = 15


class _Canvas:
    def __init__(self, height: int) -> None:
        self.height = height
        self.image = Image.new("RGB", (_WIDTH * _SCALE, height * _SCALE), _BACKGROUND)
        self.draw = ImageDraw.Draw(self.image)
        self._fonts = {size: ImageFont.truetype(str(_FONT), size * _SCALE) for size in (16, 18, 28)}

    def text(self, x: float, y: float, value: str, size: int, color: str, anchor: str, width: float = _WIDTH) -> float:
        """Zwraca szerokosc napisu."""
        font = self._fonts[size]
        value = shorten(drawable(value, font), width * _SCALE, font)
        self.draw.text((x * _SCALE, y * _SCALE), value, font=font, fill=color, anchor=anchor)
        return font.getlength(value) / _SCALE

    def line(self, points: Sequence[tuple[float, float]], color: str, width: float = 1) -> None:
        self.draw.line([(x * _SCALE, y * _SCALE) for x, y in points], fill=color, width=round(width * _SCALE), joint="curve")

    def dot(self, x: float, y: float, radius: float, color: str) -> None:
        for size, fill in ((radius + 1, _BACKGROUND), (radius, color)):
            self.draw.ellipse([value * _SCALE for value in (x - size, y - size, x + size, y + size)], fill=fill)

    def png(self) -> bytes:
        output = io.BytesIO()
        self.image.resize((_WIDTH, self.height), Image.Resampling.LANCZOS).save(output, format="PNG")
        return output.getvalue()


def _channel(name: str) -> str:
    # po usunieciu emoji zostaje z niej czesto sam myslnik, np. "🎮-gierki"
    return f"#{name.lstrip('-_| ') or '?'}"


def render_day(events: Events, people: Sequence[str], places: Sequence[str]) -> bytes:
    """Sztuczny dzien: wiersz na osobe, kropka na wiadomosc, kolor to kanal."""
    counts = Counter(events.who.tolist())
    rows = [who for who, _ in counts.most_common(_MAX_ROWS)]
    busiest = [place for place, _ in Counter(events.place.tolist()).most_common(len(_COLORS))]
    left, right, top, step = 210, 1010, 118, 36
    bottom = top + step * len(rows)
    canvas = _Canvas(bottom + 50)
    canvas.text(30, 38, "równoległy serwer: wymyślony dzień", 28, _INK, "lm")
    x = 36.0
    legend = [(_COLORS[index], _channel(places[place])) for index, place in enumerate(busiest)]
    if len(set(events.place.tolist())) > len(busiest):
        legend.append((_MUTED, "inne kanały"))
    for color, label in legend:
        canvas.dot(x, 80, 6, color)
        x += canvas.text(x + 14, 80, label, 16, _MUTED, "lm", 220) + 44
    for hour in range(0, 25, 3):
        at = left + hour / 24 * (right - left)
        canvas.line([(at, top), (at, bottom)], _GRID)
        canvas.text(at, bottom + 20, f"{(hour + DAY_START) % 24}:00", 16, _MUTED, "mm")
    for number, who in enumerate(rows):
        y = top + (number + 0.5) * step
        canvas.text(left - 20, y, people[who], 18, _INK, "rm", left - 50)
        canvas.text(right + 20, y, str(counts[who]), 16, _MUTED, "lm")
        mine = events.who == who
        for at, place in zip(events.at[mine].tolist(), events.place[mine].tolist()):
            color = _COLORS[busiest.index(place)] if place in busiest else _MUTED
            canvas.dot(left + at / _DAY * (right - left), y, 5, color)
    return canvas.png()


def render_without(name: str, before: World, after: World, people: Sequence[str], hurt: Sequence[tuple[int, float]]) -> bytes:
    """U gory ruch w ciagu dnia z osoba i bez niej, pod spodem kto ile mniej pisze."""
    hurt = hurt[:10]
    left, right, top, bottom = 80, 1060, 120, 330
    rows_top, step, bar_left, bar_right = 430, 36, 230, 780
    canvas = _Canvas(rows_top + step * len(hurt) + 20 if hurt else bottom + 50)
    canvas.text(30, 38, f"serwer bez: {name}", 28, _INK, "lm", _WIDTH - 60)
    x = 30.0
    for color, label in ((_COLORS[0], "tak jak jest"), (_COLORS[1], f"bez: {name}")):
        canvas.line([(x, 80), (x + 22, 80)], color, 3)
        x += canvas.text(x + 30, 80, label, 16, _MUTED, "lm", 400) + 60
    canvas.text(right, 80, "wiadomości na godzinę, średnio", 16, _MUTED, "rm")
    highest = max(float(before.hours.max()), 1e-9)
    # okragla podzialka: 1, 2 albo 5 razy potega dziesiatki
    power = 10 ** math.floor(math.log10(highest / 3))
    tick = next(size * power for size in (1, 2, 5, 10) if size * power * 5 >= highest)

    def spot(hour: int, value: float) -> tuple[float, float]:
        return left + hour / 23 * (right - left), bottom - value / highest * (bottom - top)

    for number in range(int(highest / tick) + 1):
        y = spot(0, number * tick)[1]
        canvas.line([(left, y), (right, y)], _GRID if number else _AXIS)
        canvas.text(left - 12, y, f"{number * tick:g}".replace(".", ","), 16, _MUTED, "rm")
    for hour in range(0, 24, 3):
        canvas.text(spot(hour, 0)[0], bottom + 20, f"{(hour + DAY_START) % 24}:00", 16, _MUTED, "mm")
    for world, color in ((before, _COLORS[0]), (after, _COLORS[1])):
        canvas.line([spot(hour, value) for hour, value in enumerate(world.hours.tolist())], color, 2)
    if hurt:
        canvas.text(30, rows_top - 28, "o ile mniej piszą inni", 18, _INK, "lm")
    for number, (who, share) in enumerate(hurt):
        y = rows_top + (number + 0.5) * step
        canvas.text(bar_left - 20, y, people[who], 18, _INK, "rm", bar_left - 50)
        canvas.line([(bar_left, y - step / 2), (bar_left, y + step / 2)], _AXIS)
        end = bar_left + max(2, share * (bar_right - bar_left))
        canvas.draw.rounded_rectangle(
            [value * _SCALE for value in (bar_left, y - 9, end, y + 9)], 4 * _SCALE, fill=_COLORS[1],
            corners=(False, True, True, False),
        )
        note = f"−{share:.0%} (z {before.people[who]:.1f} na {after.people[who]:.1f} dziennie)".replace(".", ",")
        canvas.text(end + 12, y, note, 16, _MUTED, "lm")
    return canvas.png()
