"""Sobowtor serwera: prognoza nastepnego dnia na czacie i jej rozliczenie z prawda.

Bez modelu jezykowego. Kazda prognoza to odpowiedz, ktora najczesciej bylaby trafiona w poprzednich dniach;
nowsze dni i ten sam dzien tygodnia licza sie mocniej, a "szansa" to wazony odsetek takich trafien.
Prognoza na dany dzien widzi tylko dni przed nim, wiec dni sprzed wlaczenia tez da sie uczciwie rozegrac.
Dla porownania liczy sie najprostsza metoda: "bedzie jak poprzednio".
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from typing import Any, Callable, Iterable, Sequence

from . import words
from .archive import ArchivedMessage, Entry

# doba czatu zaczyna sie o piatej, zeby nocne gadanie nalezalo do poprzedniego dnia
DAY_START = 5
HISTORY_DAYS = 150
# tyle dni z wiadomosciami musi byc przed dniem, ktory przewidujemy
MIN_DAYS = 14
BACKFILL_DAYS = 30
_HALF_LIFE = 28
_SAME_WEEKDAY = 2.0
# liczba wiadomosci jest trafiona przy takiej pomylce
COUNT_MARGIN = 0.25
# slowo "wraca", gdy nie padlo przez co najmniej tyle dni
QUIET_DAYS = 7
WORDS = 3
_MIN_WORD_DAYS = 4
# tyle "przecietnych" dni ciszy dolicza sie kazdemu slowu: wybieramy najlepsze z tysiecy, wiec bez tego szanse sa zawyzone
_PRIOR_DAYS = 60

KINDS = ("first", "peak", "count", "top", "words")


@dataclass(slots=True)
class Day:
    """Jeden dzien czatu; day to date.toordinal()."""

    day: int
    first: int
    peak: int
    count: int
    top: int
    words: set[str] = field(default_factory=set)


@dataclass(slots=True)
class Score:
    days: int
    hits: int
    # ile trafien obiecywaly szanse
    expected: float
    # None: tej prognozy nie da sie zrobic metoda "jak poprzednio"
    naive: int | None


def day_of(at: float, tz: tzinfo) -> int:
    return (datetime.fromtimestamp(at, tz) - timedelta(hours=DAY_START)).toordinal()


def start_of(day: int, tz: tzinfo) -> float:
    return datetime.combine(date.fromordinal(day), datetime.min.time(), tz).replace(hour=DAY_START).timestamp()


def summarize(messages: Iterable[ArchivedMessage], tz: tzinfo) -> list[Day]:
    """Wiadomosci od najstarszej -> dni, w ktorych ktos pisal."""
    grouped: dict[int, list[ArchivedMessage]] = {}
    for message in messages:
        grouped.setdefault(day_of(message.at, tz), []).append(message)
    days = []
    for number, rows in sorted(grouped.items()):
        hours = Counter(datetime.fromtimestamp(row.at, tz).hour for row in rows)
        authors = Counter(row.author_id for row in rows)
        found = {word for row in rows for word in words.tokens(row.content) if not words.is_noise(word)}
        days.append(Day(number, rows[0].author_id, _winner(hours), len(rows), _winner(authors), found))
    return days


def _winner(counts: Counter[int]) -> int:
    return counts.most_common(1)[0][0]


def is_hit(kind: str, guess: Any, actual: Any) -> bool:
    if kind == "peak":
        distance = abs(guess - actual) % 24
        return min(distance, 24 - distance) <= 1
    if kind == "count":
        return abs(guess - actual) <= COUNT_MARGIN * actual
    if kind == "words":
        return bool(set(guess) & set(actual))
    return guess == actual


def forecast(days: Sequence[Day], target: int, skip_word: Callable[[str], bool]) -> dict[str, dict[str, Any]] | None:
    """Prognoza na dzien target, tylko z dni przed nim. None, gdy historia jest za krotka."""
    past = [day for day in days if target - HISTORY_DAYS <= day.day < target]
    if len(past) < MIN_DAYS:
        return None
    weights = [
        0.5 ** ((target - day.day) / _HALF_LIFE) * (_SAME_WEEKDAY if (target - day.day) % 7 == 0 else 1.0) for day in past
    ]
    guess: dict[str, Any] = {}
    chance: dict[str, float] = {}
    for kind in ("first", "peak", "count", "top"):
        actual = [getattr(day, kind) for day in past]

        def share(candidate: int) -> float:
            return sum(weight for weight, value in zip(weights, actual) if is_hit(kind, candidate, value)) / sum(weights)

        guess[kind] = max(sorted(set(actual)), key=share)
        chance[kind] = share(guess[kind])
    returning = _returning(past, target, skip_word)
    if returning:
        guess["words"] = [word for word, _ in returning]
        missed = 1.0
        for _, probability in returning:
            missed *= 1 - probability
        chance["words"] = 1 - missed
    last = past[-1]
    return {
        "guess": guess,
        "chance": chance,
        "naive": {kind: getattr(last, kind) for kind in ("first", "peak", "count", "top")},
    }


def _returning(past: Sequence[Day], target: int, skip_word: Callable[[str], bool]) -> list[tuple[str, float]]:
    """Uspione slowa z najwieksza szansa powrotu: powroty podzielone przez dni, w ktorych mogly wrocic."""
    used: dict[str, list[int]] = {}
    for day in past:
        for word in day.words:
            used.setdefault(word, []).append(day.day)
    found: list[tuple[str, int, int]] = []
    for word, numbers in used.items():
        if len(numbers) < _MIN_WORD_DAYS or target - numbers[-1] < QUIET_DAYS or skip_word(word):
            continue
        gaps = [later - earlier for earlier, later in zip(numbers, numbers[1:]) if later - earlier >= QUIET_DAYS]
        waiting = sum(gap - QUIET_DAYS + 1 for gap in gaps) + target - numbers[-1] - QUIET_DAYS
        found.append((word, len(gaps), waiting))
    if not found:
        return []
    average = sum(returns for _, returns, _ in found) / max(1, sum(waiting for _, _, waiting in found))
    rated = [
        (word, min(1.0, (returns + average * _PRIOR_DAYS) / (waiting + _PRIOR_DAYS))) for word, returns, waiting in found
    ]
    return sorted(rated, key=lambda item: (-item[1], item[0]))[:WORDS]


def settle(made: dict[str, dict[str, Any]], actual: Day) -> dict[str, dict[str, Any]]:
    was = {kind: getattr(actual, kind) for kind in made["guess"]}
    if "words" in was:
        was["words"] = [word for word in made["guess"]["words"] if word in actual.words]
    return {
        "was": was,
        "hit": {kind: is_hit(kind, value, was[kind]) for kind, value in made["guess"].items()},
        "naive": {kind: is_hit(kind, value, was[kind]) for kind, value in made["naive"].items()},
    }


def play(
    days: Sequence[Day], saved: dict[int, Entry], today: int, now: float, skip_word: Callable[[str], bool]
) -> list[Entry]:
    """Brakujace prognozy do dzisiaj wlacznie i rozliczenia skonczonych dni. Zapisanych prognoz nie zmienia."""
    by_day = {day.day: day for day in days}
    changed = []
    for number in range(today - BACKFILL_DAYS, today + 1):
        entry = saved.get(number)
        if entry is not None and entry.truth is not None:
            continue
        actual = by_day.get(number) if number < today else None
        if entry is None:
            made = forecast(days, number, skip_word)
            if made is None:
                continue
            entry = Entry(number, now, made)
        elif actual is None:
            continue
        # dzien bez wiadomosci czeka: moze to bot spal, a wiadomosci dociagnie /admin pobierz
        changed.append(Entry(number, entry.made, entry.forecast, settle(entry.forecast, actual) if actual else None))
    return changed


# --- statystyka prognoz ----------------------------------------------------------


def scores(entries: Iterable[Entry]) -> dict[str, Score]:
    settled = [entry for entry in entries if entry.truth is not None]
    result = {}
    for kind in KINDS:
        rows = [entry for entry in settled if kind in entry.truth["hit"]]
        if rows:
            result[kind] = Score(
                len(rows),
                sum(entry.truth["hit"][kind] for entry in rows),
                sum(entry.forecast["chance"][kind] for entry in rows),
                None if kind == "words" else sum(entry.truth["naive"][kind] for entry in rows),
            )
    return result


def predictable(entries: Iterable[Entry], at_least: int = 3) -> list[tuple[int, int, int]]:
    """Od najbardziej przewidywalnej osoby: (id, ile razy bot ja zgadl, ile razy byla pierwsza albo najglosniejsza)."""
    guessed: Counter[int] = Counter()
    total: Counter[int] = Counter()
    for entry in entries:
        for kind in ("first", "top") if entry.truth is not None else ():
            person = entry.truth["was"][kind]
            total[person] += 1
            guessed[person] += entry.truth["hit"][kind]
    people = [(person, guessed[person], count) for person, count in total.items() if count >= at_least]
    return sorted(people, key=lambda item: (-item[1] / item[2], -item[2], item[0]))


def extremes(entries: Iterable[Entry]) -> tuple[tuple[Entry, str] | None, tuple[Entry, str] | None]:
    """Wpadka przy najwiekszej szansie i trafienie przy najmniejszej."""
    rows = [(entry, kind) for entry in entries if entry.truth is not None for kind in entry.truth["hit"]]

    def chance(row: tuple[Entry, str]) -> float:
        return row[0].forecast["chance"][row[1]]

    return (
        max((row for row in rows if not row[0].truth["hit"][row[1]]), key=chance, default=None),
        min((row for row in rows if row[0].truth["hit"][row[1]]), key=chance, default=None),
    )
