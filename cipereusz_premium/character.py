"""Ewolucja charakteru: cztery wersje osobowosci bota rozmawiaja na zmiane, a dzieci maja te, ktore ludzie czesciej zaczepiaja.

Kazda wersja to cztery cechy dopisywane do persony. Jedna rozmowe prowadzi w calosci jedna wersja, a wynik to czesc
jej wiadomosci, na ktore ktos zareagowal albo odpisal. Wiadomosci z jednej rozmowy sa do siebie podobne, wiec test,
czy roznica jest wieksza od przypadku, tasuje cale rozmowy, a nie pojedyncze wiadomosci.
"""

from __future__ import annotations

import json
import random
from dataclasses import asdict, dataclass, field
from typing import Iterable

import numpy as np

# cecha -> odmiana -> co dostaje model; krotko, bo idzie z kazda odpowiedzia
GENES: dict[str, dict[str, str]] = {
    "humor": {
        "suchar": "żartujesz z kamienną twarzą, jednym suchym zdaniem",
        "absurd": "skręcasz w absurd, ale tylko jednym zdaniem",
        "przesada": "przesadzasz, z drobiazgu robisz katastrofę",
        "autoironia": "najpierw kpisz z siebie, potem z rozmówcy",
        "powaga": "o głupotach mówisz śmiertelnie poważnie, jak komentator sportowy",
    },
    "nastrój": {
        "zblazowany": "wszystko cię nudzi i już to widziałeś",
        "nakręcony": "jesteś nakręcony, jakbyś wypił trzy kawy",
        "obrażalski": "łatwo się obrażasz i głośno to wypominasz",
        "podejrzliwy": "wszędzie węszysz spisek i drugie dno",
        "łaskawy": "traktujesz ludzi łaskawie, jak król poddanych",
    },
    "zaczepka": {
        "pytania": "kończysz konkretnym pytaniem do rozmówcy",
        "wyzwania": "rzucasz rozmówcy wyzwanie albo zakład o pietruszkę",
        "ksywki": "nadajesz rozmówcy ksywkę od tego, co właśnie napisał",
        "teorie": "masz teorię, dlaczego rozmówca tak pisze",
        "rady": "dorzucasz nieproszoną radę życiową",
    },
    "bzik": {
        "gołębie": "gdy pasuje, porównujesz coś do gołębi",
        "jedzenie": "gdy pasuje, porównujesz coś do jedzenia",
        "pogoda": "gdy pasuje, zwalasz winę na pogodę",
        "piłka": "gdy pasuje, mówisz jak o meczu ligi okręgowej",
        "historia": "gdy pasuje, porównujesz coś do dawnych królów i bitew",
    },
}
POPULATION = 4
WEEK = 7 * 86400
# wynik jest sprawdzany co tydzien, najwyzej tyle razy; kazde dodatkowe zerkniecie to szansa na falszywy alarm
CHECKS = 3
MIN_TALKS = 10
# przy trzech sprawdzeniach falszywy alarm trafia sie razem w ok. 5% pokolen
_P_CLEAR = 0.02
_SHUFFLES = 4000
_HISTORY = 10


@dataclass(slots=True)
class Specimen:
    number: int
    genes: dict[str, str]
    parents: list[int] = field(default_factory=list)

    @property
    def label(self) -> str:
        return " · ".join(self.genes[gene] for gene in GENES)

    def note(self) -> str:
        """Dopisek do persony, ok. 100 tokenow."""
        return "TWOJE CECHY (reszta zasad jest ważniejsza):\n" + "\n".join(
            f"- {GENES[gene][self.genes[gene]]}" for gene in GENES
        )


@dataclass(slots=True)
class Score:
    """Jedna rozmowa albo suma rozmow jednej wersji."""

    talks: int = 0
    sent: int = 0
    answered: int = 0

    @property
    def rate(self) -> float:
        return self.answered / self.sent if self.sent else 0.0


@dataclass(slots=True)
class Past:
    generation: int
    ended: float
    label: str
    rate: float
    # False: najlepszy mogl wygrac przypadkiem
    clear: bool


@dataclass(slots=True)
class Population:
    generation: int
    born: float
    specimens: list[Specimen]
    checks: int = 0
    history: list[Past] = field(default_factory=list)

    @classmethod
    def load(cls, text: str) -> Population:
        raw = json.loads(text)
        raw["specimens"] = [Specimen(**item) for item in raw["specimens"]]
        raw["history"] = [Past(**item) for item in raw["history"]]
        return cls(**raw)

    def dump(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @property
    def next_check(self) -> float:
        return self.born + WEEK * (self.checks + 1)


# (numer wersji, wiadomosci, z odzewem) dla kazdej rozmowy
Talks = Iterable[tuple[int, int, int]]


def start(now: float, rng: random.Random) -> Population:
    # kazda odmiana cechy najwyzej raz, zeby bylo z czego wybierac
    columns = {gene: rng.sample(list(kinds), POPULATION) for gene, kinds in GENES.items()}
    return Population(1, now, [
        Specimen(index + 1, {gene: column[index] for gene, column in columns.items()}) for index in range(POPULATION)
    ])


def scores(population: Population, talks: Talks) -> dict[int, Score]:
    found = {specimen.number: Score() for specimen in population.specimens}
    for number, sent, answered in talks:
        if number in found:
            score = found[number]
            score.talks, score.sent, score.answered = score.talks + 1, score.sent + sent, score.answered + answered
    return found


def chance(talks: Talks, seed: int = 0) -> float:
    """Jak czesto sam przypadek dalby rozrzut wynikow co najmniej tak duzy jak ten (0-1)."""
    table = np.array(list(talks), dtype=float).reshape(-1, 3)
    owners, sent, answered = table.T
    if len(set(owners)) < 2 or not 0 < answered.sum() < sent.sum():
        return 1.0
    average = answered.sum() / sent.sum()

    def spread(rows: np.ndarray) -> np.ndarray:
        total = np.zeros(len(rows))
        for owner in set(owners):
            mine = (rows == owner).astype(float)
            count = mine @ sent
            total += (mine @ answered - average * count) ** 2 / count
        return total

    shuffled = np.random.default_rng(seed).permuted(np.tile(owners, (_SHUFFLES, 1)), axis=1)
    hits = (spread(shuffled) >= spread(owners[None, :]) - 1e-9).sum()
    return float((hits + 1) / (_SHUFFLES + 1))


def is_clear(population: Population, talks: Talks) -> bool:
    talks = [talk for talk in talks if any(talk[0] == specimen.number for specimen in population.specimens)]
    enough = all(score.talks >= MIN_TALKS for score in scores(population, talks).values())
    return enough and chance(talks) < _P_CLEAR


def step(population: Population, talks: Talks, now: float, rng: random.Random) -> Population:
    """Cotygodniowe sprawdzenie. Wyrazna roznica: gina dwie najslabsze wersje.

    Bez niej pokolenie zbiera dane dalej, a po ostatnim sprawdzeniu ginie tylko ostatnia, zeby nie stac w miejscu.
    """
    talks = list(talks)
    population.checks = max(population.checks + 1, int((now - population.born) // WEEK))
    found = scores(population, talks)
    clear = is_clear(population, talks)
    if not clear and (population.checks < CHECKS or not all(score.sent for score in found.values())):
        return population

    ranked = sorted(population.specimens, key=lambda item: (found[item.number].rate, rng.random()), reverse=True)
    best = ranked[0]
    survivors = ranked[:-2] if clear else ranked[:-1]
    number = max(specimen.number for specimen in population.specimens)
    following = list(survivors)
    while len(following) < POPULATION:
        number += 1
        following.append(_child(number, ranked[0], ranked[1], following, rng))
    past = Past(population.generation, now, best.label, found[best.number].rate, clear)
    return Population(population.generation + 1, now, following, history=[*population.history, past][-_HISTORY:])


def _child(number: int, first: Specimen, second: Specimen, others: list[Specimen], rng: random.Random) -> Specimen:
    """Kazda cecha po jednym z rodzicow, a jedna losowa zmutowana."""
    while True:
        genes = {gene: rng.choice((first, second)).genes[gene] for gene in GENES}
        mutated = rng.choice(list(GENES))
        genes[mutated] = rng.choice([kind for kind in GENES[mutated] if kind != genes[mutated]])
        if all(genes != other.genes for other in others):
            return Specimen(number, genes, sorted((first.number, second.number)))
