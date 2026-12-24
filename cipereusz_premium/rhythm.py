"""Rytm serwera (ameba) i detonator: decyzje z archiwum zamiast rzutu kostka.

Ameba: sluzowce uczą sie okresowych zdarzen i reaguja, gdy jedno nie przyjdzie
(Saigusa i in., PRL 2008). Recenzja pokazala, ze u ludzi wystarcza prosta regula:
co tydzien o tej porze cos sie dzialo, a dzis nie.

Detonator: statystyka R sejsmologow (van der Elst i Brodsky, JGR 2010) mowi, czy zdarzenie
cos wyzwolilo. R = t2 / (t1 + t2), gdzie t1 to cisza przed zaczepka, a t2 czas do pierwszej
wiadomosci po niej. Gdy zaczepka nic nie zmienia, R wynosi srednio 0,5; im mniej, tym bardziej budzi.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import Iterable, Mapping, Sequence

# --- rytm ----------------------------------------------------------------------

WEEKS = 8
NEEDED = 6
# godzina "zywa": tyle wiadomosci w oknie trzech godzin i tyle osob w jednej z nich
ACTIVE_MESSAGES = 8
ACTIVE_PEOPLE = 3
# zwykly wieczor co dzien to nie rytm tygodniowy
DAILY_MAX = 0.4
WEEKDAYS = ("poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota", "niedziela")


@dataclass(slots=True, frozen=True)
class Slot:
    weekday: int
    hour: int
    weeks: int

    @property
    def name(self) -> str:
        return f"{WEEKDAYS[self.weekday]} {self.hour:02d}:00"


class Activity:
    """Godziny czasu lokalnego, w ktorych cos sie dzialo."""

    def __init__(
        self, hours: Mapping[int, tuple[int, int]], voice_hours: Iterable[int], tz: tzinfo
    ) -> None:
        self.messages: dict[tuple[date, int], tuple[int, int]] = {}
        for hour, (count, people) in hours.items():
            moment = datetime.fromtimestamp(hour * 3600, tz)
            key = (moment.date(), moment.hour)
            old_count, old_people = self.messages.get(key, (0, 0))
            self.messages[key] = (old_count + count, max(old_people, people))
        self.voice = {
            (moment.date(), moment.hour)
            for moment in (datetime.fromtimestamp(hour * 3600, tz) for hour in voice_hours)
        }

    def busy(self, day: date, hour: int) -> bool:
        """Sama ta godzina, bez sasiednich."""
        count, people = self.messages.get((day, hour), (0, 0))
        return (day, hour) in self.voice or (count >= ACTIVE_MESSAGES / 2 and people >= ACTIVE_PEOPLE)

    def alive(self, day: date, hour: int) -> bool:
        """Okno godzina-1 .. godzina+1 tego dnia."""
        window = [(day, h) for h in range(max(0, hour - 1), min(23, hour + 1) + 1)]
        if any(key in self.voice for key in window):
            return True
        counts = [self.messages.get(key, (0, 0)) for key in window]
        return sum(count for count, _ in counts) >= ACTIVE_MESSAGES and max(people for _, people in counts) >= ACTIVE_PEOPLE


def find_slots(activity: Activity, today: date) -> list[Slot]:
    """Pory, w ktore co tydzien cos sie dzieje: co najmniej 6 z ostatnich 8 tygodni, a w inne dni rzadko."""
    found: list[Slot] = []
    days = [today - timedelta(days=offset) for offset in range(1, WEEKS * 7 + 1)]
    for weekday in range(7):
        same = [day for day in days if day.weekday() == weekday]
        other = [day for day in days if day.weekday() != weekday]
        best: tuple[int, int, int] | None = None
        for hour in range(24):
            weeks = sum(activity.alive(day, hour) for day in same)
            if weeks < NEEDED:
                continue
            if sum(activity.alive(day, hour) for day in other) > DAILY_MAX * len(other):
                continue
            # okno lapie tez sasiednie godziny, wiec przy remisie wygrywa ta, w ktorej dzialo sie najwiecej
            score = (weeks, sum(activity.busy(day, hour) for day in same), -hour)
            if best is None or score > best:
                best = score
        if best is not None:
            found.append(Slot(weekday, -best[2], best[0]))
    return found


def missed_slot(activity: Activity, now: datetime) -> Slot | None:
    """Pora, ktora wlasnie minela bez niczego (sprawdzane w godzinie po koncu okna)."""
    for slot in find_slots(activity, now.date()):
        if slot.weekday == now.weekday() and now.hour == slot.hour + 2 and not activity.alive(now.date(), slot.hour):
            return slot
    return None


# --- detonator -----------------------------------------------------------------

KINDS = ("mem", "obrazek", "zaczepka", "pytanie")
# zaczepka bez odpowiedzi przez tyle czasu liczy sie jak nieudana
CAP_SECONDS = 6 * 3600
_MIN_TRIES = 3
_EXPLORE = 0.25


def r_values(pokes: Iterable[tuple[str, float, float, float | None]], now: float) -> dict[str, list[float]]:
    values: dict[str, list[float]] = {kind: [] for kind in KINDS}
    for kind, at, before, answered in pokes:
        before_gap = at - before
        if before_gap <= 0 or kind not in values:
            continue
        if answered is None:
            if now - at < CAP_SECONDS:
                continue
            after_gap = CAP_SECONDS
        else:
            after_gap = min(max(0.0, answered - at), CAP_SECONDS)
        values[kind].append(after_gap / (before_gap + after_gap))
    return values


def mean_r(values: Sequence[float]) -> float:
    """Srednia z dwiema udawanymi zaczepkami po 0,5, zeby jedna nie przesadzala o wszystkim."""
    return (sum(values) + 1.0) / (len(values) + 2)


def choose(values: Mapping[str, Sequence[float]], available: Sequence[str], rng: random.Random | None = None) -> str:
    """Najpierw kazdy rodzaj kilka razy, potem zwykle ten, ktory najlepiej budzi, a czasem losowy."""
    rng = rng or random.Random()
    untried = [kind for kind in available if len(values.get(kind, ())) < _MIN_TRIES]
    if untried:
        fewest = min(len(values.get(kind, ())) for kind in untried)
        return rng.choice([kind for kind in untried if len(values.get(kind, ())) == fewest])
    if rng.random() < _EXPLORE:
        return rng.choice(list(available))
    return min(available, key=lambda kind: mean_r(values.get(kind, ())))


def verdict(values: Sequence[float]) -> str:
    if len(values) < _MIN_TRIES:
        return "za mało prób"
    score = mean_r(values)
    return "budzi" if score < 0.4 else "usypia" if score > 0.6 else "nic nie zmienia"
