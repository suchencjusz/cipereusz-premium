"""Seans ze zmarlym czatem: dzien z archiwum najbardziej podobny do dzisiejszego i to, co stalo sie potem.

Bez modelu jezykowego, same obliczenia. Dzis od 5:00 do teraz porownujemy z tym samym kawalkiem kazdego
dawnego dnia w trzech cechach: ruch godzina po godzinie, kto pisal i jakie slowa padaly. Kazda cecha ma inna
skale, wiec liczy sie to, o ile odchylen dzien wystaje ponad przecietny, a wynik to srednia z trzech.
"""

from __future__ import annotations

import math
import statistics
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Mapping, Sequence

from .archive import ArchivedMessage
from .text import _STOPWORDS
from .words import COMMON_PER_MILLION, is_noise, per_million, tokens

# noc nalezy jeszcze do poprzedniego dnia
DAY_START_HOUR = 5
AFTER_HOURS = 12
MIN_MESSAGES = 10
MIN_DAYS = 10
NEAREST = 5
# wybuch: godzina, w ktorej padlo co najmniej tyle wiadomosci i tyle razy wiecej niz zwykle
BURST_MESSAGES = 15
BURST_TIMES = 3


@dataclass(slots=True)
class Day:
    # chwila odpowiadajaca "teraz": ta sama godzina na zegarze, tylko dawnego dnia
    cut: float
    before: list[ArchivedMessage]
    after: list[ArchivedMessage]
    hours: Counter[int]
    people: Counter[int]
    words: Counter[str]
    # wiadomosci w kolejnych godzinach po cut
    later: list[int]


@dataclass(slots=True)
class Seance:
    today: Day
    match: Day
    # z ilu dni wybieralismy
    searched: int
    shared_words: list[str]
    shared_people: int
    later_words: list[str]
    # ile wiadomosci pada zwykle w kolejnych godzinach po tej porze
    norms: list[float]
    burst: int | None
    nearest_bursts: int
    all_bursts: int

    @property
    def loudest(self) -> int:
        return max(range(AFTER_HOURS), key=lambda hour: self.match.later[hour])


def _topic_words(messages: Sequence[ArchivedMessage]) -> Counter[str]:
    return Counter(
        word for message in messages for word in tokens(message.content)
        if not is_noise(word) and word not in _STOPWORDS and per_million(word) < COMMON_PER_MILLION
    )


def _day(messages: Sequence[ArchivedMessage], times: Sequence[float], day: date, now: datetime) -> Day:
    start = datetime.combine(day, time(DAY_START_HOUR), now.tzinfo).timestamp()
    cut_day = day + timedelta(days=now.hour < DAY_START_HOUR)
    cut = datetime.combine(cut_day, now.time(), now.tzinfo).timestamp()
    first, middle, last = (bisect_left(times, at) for at in (start, cut, cut + AFTER_HOURS * 3600))
    before, after = list(messages[first:middle]), list(messages[middle:last])
    later = Counter(int((message.at - cut) // 3600) for message in after)
    return Day(
        cut, before, after,
        Counter(int((message.at - start) // 3600) for message in before),
        Counter(message.author_id for message in before),
        _topic_words(before),
        [later[hour] for hour in range(AFTER_HOURS)],
    )


def _overlap(first: Counter[int], second: Counter[int]) -> float:
    """Czesc wspolna dwoch wykresow ruchu: 1 to ten sam ksztalt i ta sama wysokosc."""
    return (first & second).total() / max(1, (first | second).total())


def _cosine(first: Mapping, second: Mapping) -> float:
    length = math.hypot(*first.values()) * math.hypot(*second.values())
    return sum(value * second.get(key, 0) for key, value in first.items()) / length if length else 0.0


def _standard(values: Sequence[float]) -> list[float]:
    mean, spread = statistics.fmean(values), statistics.pstdev(values)
    return [(value - mean) / spread if spread else 0.0 for value in values]


def _burst(day: Day, norms: Sequence[float]) -> int | None:
    """Pierwsza godzina wybuchu po cut albo None."""
    return next(
        (h for h, count in enumerate(day.later) if count >= max(BURST_MESSAGES, BURST_TIMES * norms[h])), None
    )


def hold(messages: Sequence[ArchivedMessage], now: datetime) -> Seance | None:
    """messages od najstarszej, now w strefie serwera. None, gdy dzis albo w archiwum jest za malo rozmow."""
    times = [message.at for message in messages]
    today_date = (now - timedelta(hours=DAY_START_HOUR)).date()
    today = _day(messages, times, today_date, now)
    if len(today.before) < MIN_MESSAGES:
        return None
    today_start = datetime.combine(today_date, time(DAY_START_HOUR), now.tzinfo).timestamp()
    # pierwszy dzien archiwum moze byc uciety
    oldest = (datetime.fromtimestamp(times[0], now.tzinfo) - timedelta(hours=DAY_START_HOUR)).date()
    days = [
        _day(messages, times, oldest + timedelta(days=number), now) for number in range(1, (today_date - oldest).days)
    ]
    # "potem" musi sie skonczyc przed dzisiejszym dniem
    days = [day for day in days if day.cut + AFTER_HOURS * 3600 <= today_start]
    candidates = [day for day in days if len(day.before) >= MIN_MESSAGES]
    if len(candidates) < MIN_DAYS:
        return None

    seen = Counter(word for day in candidates for word in day.words)

    def weigh(counts: Counter[str]) -> dict[str, float]:
        """Slowo z kazdego dnia nic nie wazy, rzadkie wazy najwiecej (tf-idf)."""
        return {
            word: (1 + math.log(count)) * math.log((len(candidates) + 1) / (seen[word] + 1))
            for word, count in counts.items()
        }

    topics = weigh(today.words)
    features = (
        [_overlap(today.hours, day.hours) for day in candidates],
        [_cosine(today.people, day.people) for day in candidates],
        [_cosine(topics, weigh(day.words)) for day in candidates],
    )
    scores = [statistics.fmean(parts) for parts in zip(*map(_standard, features))]
    ranked = [day for _, day in sorted(zip(scores, candidates), key=lambda pair: pair[0], reverse=True)]
    match = ranked[0]
    # ciche dni tez licza sie do tego, ile pisze sie zwykle
    norms = [statistics.fmean(day.later[hour] for day in days) for hour in range(AFTER_HOURS)]

    old = weigh(match.words)
    shared = sorted((word for word in topics if topics[word] * old.get(word, 0) > 0), key=lambda w: -topics[w] * old[w])
    # nowe tematy: slowa z co najmniej dwoch uzyc, ktorych wczesniej tego dnia nie bylo
    later = Counter({
        word: count for word, count in _topic_words(match.after).items() if count >= 2 and word not in match.words
    })
    fresh = weigh(later)
    return Seance(
        today, match, len(candidates), shared[:5], len(today.people.keys() & match.people.keys()),
        sorted(fresh, key=lambda word: -fresh[word])[:5], norms, _burst(match, norms),
        sum(_burst(day, norms) is not None for day in ranked[:NEAREST]),
        sum(_burst(day, norms) is not None for day in candidates),
    )
