"""Bot naukowiec: losowane proby zamiast wrazen, czyli czy mem naprawde cos zmienia, czy to przypadek.

Proby ida parami: w jednej bot wrzuca swoje, w drugiej siedzi cicho, a kolejnosc losuje moneta. Gdyby zaczepka nic
nie dawala, w kazdej parze rownie dobrze mogloby wyjsc na odwrot. Test odwraca wiec pary na slepo tysiace razy
i liczy, jak czesto sam przypadek daje roznice co najmniej tak duza jak zmierzona.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np

from .voicelog import BREAK_GAP, Visit

DAY = 86400
# tyle czasu po kazdej probie liczy sie do wyniku
WINDOW = 3600
MIN_DAYS = 14
# gdy przez dwa tygodnie zebralo sie za malo par, badanie trwa najwyzej tyle
MAX_DAYS = 28
MIN_PAIRS = 10
# przerwa miedzy badaniami, zeby losowe zaczepki wrocily do normy
BREAK_DAYS = 7
P_CLEAR = 0.05
_FLIPS = 20_000

# co bot robi: (kto, w pracy naukowej, w tytule)
ACTIONS = {"mem": ("po memie ode mnie", "wrzucam mema", "wpływ mema"),
           "obrazek": ("po obrazku ode mnie", "wrzucam obrazek", "wpływ obrazka")}
# co mierzy: (hipoteza, tytul, jednostka wyniku)
EFFECTS = {
    "glosowy": ("więcej osób wchodzi na głosowy", "wchodzenie na głosowy", "wejść osób na głosowy"),
    "wiadomosci": ("piszecie więcej wiadomości", "liczbę wiadomości", "wiadomości"),
    "osoby": ("więcej osób się odzywa", "liczbę piszących", "piszących osób"),
}
# zamknieta lista: tylko to, co bot umie zrobic i zmierzyc. bez zaczepek tekstem, bo z nich uczy sie ewolucja charakteru
HYPOTHESES = (
    ("mem", "glosowy"), ("obrazek", "wiadomosci"), ("mem", "osoby"),
    ("obrazek", "glosowy"), ("mem", "wiadomosci"), ("obrazek", "osoby"),
)


@dataclass(slots=True)
class Trial:
    at: float
    treated: bool
    # czy zaczepka naprawde poszla; nieudane zostaja w swojej grupie, bo wyrzucanie ich psuje losowanie
    sent: bool


@dataclass(slots=True)
class Result:
    pairs: int
    sent: int
    treated: float
    control: float
    p_value: float

    @property
    def verdict(self) -> str:
        if self.pairs < MIN_PAIRS or self.sent < self.pairs / 2:
            return "za mało danych"
        if self.p_value >= P_CLEAR:
            return "nie potwierdzono"
        return "potwierdzono" if self.treated > self.control else "jest odwrotnie"


@dataclass(slots=True)
class Study:
    id: int
    action: str
    effect: str
    started: float
    ended: float | None = None
    result: Result | None = None

    @property
    def hypothesis(self) -> str:
        return f"{ACTIONS[self.action][0]} {EFFECTS[self.effect][0]}"

    @property
    def title(self) -> str:
        return f"{ACTIONS[self.action][2]} na {EFFECTS[self.effect][1]}"


def next_hypothesis(past: Iterable[Study], available: Sequence[tuple[str, str]]) -> tuple[str, str] | None:
    """Pierwsza niezbadana, a gdy zbadane sa wszystkie, ta badana najdawniej."""
    last = {(study.action, study.effect): study.started for study in past}
    return min(available, key=lambda pair: last.get(pair, 0.0), default=None)


def next_treated(trials: Sequence[Trial], rng: random.Random) -> bool:
    """Pierwsza proba z pary to rzut moneta, druga jest odwrotna."""
    return not trials[-1].treated if len(trials) % 2 else rng.random() < 0.5


def is_over(study: Study, trials: Sequence[Trial], now: float) -> bool:
    """Koniec zalezy od czasu i liczby prob, nigdy od wyniku: inaczej mozna by czekac, az przypadek sie usmiechnie."""
    days = (now - study.started) / DAY
    return days >= MAX_DAYS or (days >= MIN_DAYS and len(trials) // 2 >= MIN_PAIRS)


def joined(visits: Iterable[Visit], at: float) -> int:
    """Ile osob weszlo na glosowy w oknie po at; kto juz siedzial albo tylko go rozlaczylo, sie nie liczy."""
    before, after = set(), set()
    for visit in visits:
        if visit.afk:
            continue
        if visit.start <= at and visit.end > at - BREAK_GAP:
            before.add(visit.user_id)
        elif at < visit.start <= at + WINDOW:
            after.add(visit.user_id)
    return len(after - before)


def analyze(trials: Sequence[Trial], values: Sequence[float], seed: int = 0) -> Result:
    """values: wynik kazdej proby w tej samej kolejnosci. Niedokonczona para odpada."""
    pairs = len(trials) // 2
    treated, control = [], []
    for index in range(pairs * 2):
        (treated if trials[index].treated else control).append(values[index])
    sent = sum(trial.sent for trial in trials[:pairs * 2])
    if not pairs:
        return Result(0, 0, 0.0, 0.0, 1.0)
    differences = np.array(treated, dtype=float) - np.array(control, dtype=float)
    signs = np.random.default_rng(seed).choice((-1.0, 1.0), size=(_FLIPS, pairs))
    hits = int((np.abs(signs @ differences) >= abs(differences.sum()) - 1e-9).sum())
    return Result(pairs, sent, float(np.mean(treated)), float(np.mean(control)), (hits + 1) / (_FLIPS + 1))
