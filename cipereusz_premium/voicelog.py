"""Dziennik kanalow glosowych w osobnym pliku sqlite: kto, na jakim kanale, od kiedy do kiedy.

Bez nagrywania i bez tresci rozmow. Wizyta to jeden nieprzerwany pobyt osoby na jednym kanale.
"""

from __future__ import annotations

import asyncio
import csv
import io
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, tzinfo
from itertools import combinations
from pathlib import Path
from typing import Any, Iterable, Mapping

import aiosqlite

# bot potwierdza obecnosc co minute, wiec wyjscie po takiej przerwie bylo widziane na zywo
_LIVE_GAP = 150
# restart bota nie przerywa wizyty, jesli po nim osoba siedzi na tym samym kanale
RESTART_GAP = 600
# kto wraca w tym czasie, ten nie wyszedl: zerwane polaczenie albo przeskok miedzy kanalami
BREAK_GAP = 300
CROWD = 3


@dataclass(slots=True)
class Presence:
    """Osoba siedzaca teraz na kanale."""

    user_id: int
    name: str
    channel_id: int
    channel: str
    afk: bool = False
    # czy kanal widzi kazdy na serwerze; potrzebne, gdy kanal zniknie i nie da sie juz sprawdzic
    public: bool = False


@dataclass(slots=True)
class Visit:
    id: int
    guild_id: int
    user_id: int
    name: str
    channel_id: int
    channel: str
    # sekundy od 1970 (utc); end to ostatnia chwila, w ktorej bot na pewno widzial te osobe
    start: float
    end: float
    afk: bool
    public: bool
    # nadal siedzi
    active: bool

    @property
    def seconds(self) -> float:
        return self.end - self.start


class VoiceLog:
    def __init__(self, path: str) -> None:
        self.path = path
        self._connection: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = await aiosqlite.connect(self.path)
        for statement in (
            "PRAGMA journal_mode=WAL",
            "PRAGMA synchronous=NORMAL",
            """
            CREATE TABLE IF NOT EXISTS visits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                channel_id INTEGER NOT NULL,
                channel TEXT NOT NULL,
                start REAL NOT NULL,
                end REAL NOT NULL,
                afk INTEGER NOT NULL,
                public INTEGER NOT NULL,
                active INTEGER NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS visits_time ON visits (guild_id, end)",
            "CREATE INDEX IF NOT EXISTS visits_user ON visits (guild_id, user_id, start)",
            "CREATE INDEX IF NOT EXISTS visits_active ON visits (guild_id) WHERE active",
        ):
            await self._connection.execute(statement)
        await self._connection.commit()

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    @property
    def is_open(self) -> bool:
        return self._connection is not None

    @property
    def _db(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("dziennik glosowego nie jest otwarty")
        return self._connection

    async def _visits(self, where: str, params: Iterable[Any]) -> list[Visit]:
        sql = (
            "SELECT id, guild_id, user_id, name, channel_id, channel, start, end, afk, public, active"
            f" FROM visits WHERE {where} ORDER BY start, id"
        )
        async with self._db.execute(sql, tuple(params)) as cursor:
            return [Visit(*row[:8], *map(bool, row[8:])) for row in await cursor.fetchall()]

    async def visits(self, guild_id: int, since: float = 0.0) -> list[Visit]:
        """Wizyty, ktore trwaly jeszcze po since, od najstarszej."""
        return await self._visits("guild_id = ? AND end > ?", (guild_id, since))

    async def first(self, guild_id: int) -> float | None:
        """Poczatek najstarszej wizyty, czyli od kiedy wiadomo, kto siedzial."""
        async with self._db.execute("SELECT MIN(start) FROM visits WHERE guild_id = ?", (guild_id,)) as cursor:
            return (await cursor.fetchone())[0]

    async def sync(self, guild_id: int, present: Iterable[Presence], now: float) -> None:
        """Uzgadnia baze z tym, kto teraz siedzi: zamyka, przedluza i otwiera wizyty."""
        people = {person.user_id: person for person in present}
        async with self._lock:
            staying = set()
            try:
                for visit in await self._visits("guild_id = ? AND active", (guild_id,)):
                    person, gap = people.get(visit.user_id), now - visit.end
                    same = person is not None and (person.channel_id, person.afk) == (visit.channel_id, visit.afk)
                    if same and gap <= RESTART_GAP:
                        staying.add(visit.user_id)
                        await self._db.execute(
                            "UPDATE visits SET end = max(end, ?), name = ?, channel = ?, public = ? WHERE id = ?",
                            (now, person.name, person.channel, person.public, visit.id),
                        )
                    else:
                        # po dluzszej przerwie nie wiadomo, kiedy wyszedl, wiec liczy sie ostatnia pewna chwila
                        end = max(visit.end, now) if gap <= _LIVE_GAP else visit.end
                        await self._db.execute("UPDATE visits SET end = ?, active = 0 WHERE id = ?", (end, visit.id))
                await self._db.executemany(
                    "INSERT INTO visits (guild_id, user_id, name, channel_id, channel, start, end, afk, public, active)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    [
                        (guild_id, p.user_id, p.name, p.channel_id, p.channel, now, now, p.afk, p.public)
                        for p in people.values() if p.user_id not in staying
                    ],
                )
                await self._db.commit()
            except BaseException:
                await self._db.rollback()
                raise

    async def forget_user(self, user_id: int) -> int:
        async with self._lock:
            cursor = await self._db.execute("DELETE FROM visits WHERE user_id = ?", (user_id,))
            await self._db.commit()
            return cursor.rowcount


# --- liczenie --------------------------------------------------------------------


@dataclass(slots=True)
class Sitting:
    """Posiedzenie jednej osoby; krotkie przerwy i przeskoki miedzy kanalami go nie koncza."""

    user_id: int
    start: float
    end: float

    @property
    def seconds(self) -> float:
        return self.end - self.start


@dataclass(slots=True)
class Gathering:
    """Posiadowka: co najmniej CROWD osob naraz na jednym kanale."""

    channel_id: int
    start: float
    end: float
    people: set[int]
    peak: int

    @property
    def seconds(self) -> float:
        return self.end - self.start


@dataclass(slots=True)
class Stats:
    """Kanal afk sie nie liczy, bo tam nikt nie rozmawia."""

    names: dict[int, str]
    channel_names: dict[int, str]
    # sekundy
    people: Counter[int] = field(default_factory=Counter)
    alone: Counter[int] = field(default_factory=Counter)
    pairs: Counter[tuple[int, int]] = field(default_factory=Counter)
    channels: Counter[int] = field(default_factory=Counter)
    days: Counter[date] = field(default_factory=Counter)
    # (dzien tygodnia od poniedzialku, godzina)
    week: Counter[tuple[int, int]] = field(default_factory=Counter)
    sittings: list[Sitting] = field(default_factory=list)
    gatherings: list[Gathering] = field(default_factory=list)

    @property
    def longest_sitting(self) -> Sitting | None:
        return max(self.sittings, key=lambda sitting: sitting.seconds, default=None)

    @property
    def longest_gathering(self) -> Gathering | None:
        return max(self.gatherings, key=lambda gathering: gathering.seconds, default=None)

    @property
    def biggest_gathering(self) -> Gathering | None:
        return max(self.gatherings, key=lambda gathering: (gathering.peak, gathering.seconds), default=None)

    def company(self, user_id: int) -> Counter[int]:
        """Z kim ta osoba siedziala na jednym kanale i ile sekund."""
        found: Counter[int] = Counter()
        for (first, second), seconds in self.pairs.items():
            if user_id in (first, second):
                found[second if user_id == first else first] = seconds
        return found


def clip(visits: Iterable[Visit], since: float) -> list[Visit]:
    """Tylko czesc po since."""
    return [replace(visit, start=max(visit.start, since)) for visit in visits if visit.end > since]


def _sittings(visits: list[Visit]) -> list[Sitting]:
    found: list[Sitting] = []
    last: dict[int, Sitting] = {}
    for visit in visits:
        current = last.get(visit.user_id)
        if current is not None and visit.start - current.end <= BREAK_GAP:
            current.end = max(current.end, visit.end)
        else:
            last[visit.user_id] = sitting = Sitting(visit.user_id, visit.start, visit.end)
            found.append(sitting)
    return found


def _together(visits: list[Visit], stats: Stats) -> None:
    """Jeden kanal: idzie po kolei przez wejscia i wyjscia, a miedzy nimi sklad jest staly."""
    # przy tej samej sekundzie wyjscie (0) przed wejsciem (1)
    changes = sorted(
        [(visit.start, 1, visit.user_id) for visit in visits] + [(visit.end, 0, visit.user_id) for visit in visits]
    )
    inside: Counter[int] = Counter()
    gathering: Gathering | None = None
    before = 0.0
    for at, entered, user_id in changes:
        seconds = at - before
        present = sorted(+inside)
        if seconds > 0:
            if len(present) == 1:
                stats.alone[present[0]] += seconds
            for pair in combinations(present, 2):
                stats.pairs[pair] += seconds
            if len(present) >= CROWD:
                if gathering is None or before - gathering.end > BREAK_GAP:
                    gathering = Gathering(visits[0].channel_id, before, at, set(), 0)
                    stats.gatherings.append(gathering)
                gathering.end = at
                gathering.people.update(present)
                gathering.peak = max(gathering.peak, len(present))
        inside[user_id] += 1 if entered else -1
        before = at


def measure(visits: Iterable[Visit], tz: tzinfo) -> Stats:
    """visits od najstarszej, jak z VoiceLog.visits()."""
    # wizyta zerowej dlugosci to ktos, kto dopiero co wszedl
    counted = [visit for visit in visits if not visit.afk and visit.seconds > 0]
    stats = Stats(
        {visit.user_id: visit.name for visit in counted}, {visit.channel_id: visit.channel for visit in counted}
    )
    channels: dict[int, list[Visit]] = defaultdict(list)
    for visit in counted:
        channels[visit.channel_id].append(visit)
        stats.people[visit.user_id] += visit.seconds
        stats.channels[visit.channel_id] += visit.seconds
        at = visit.start
        while at < visit.end:
            until = min(visit.end, (at // 3600 + 1) * 3600)
            local = datetime.fromtimestamp(at, tz)
            stats.days[local.date()] += until - at
            stats.week[local.weekday(), local.hour] += until - at
            at = until
    stats.sittings = _sittings(counted)
    for group in channels.values():
        _together(group, stats)
    return stats


def duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min" if minutes else "poniżej minuty"
    return f"{minutes // 60} godz. {minutes % 60} min" if minutes % 60 else f"{minutes // 60} godz."


# --- csv -------------------------------------------------------------------------


def _cell(text: str) -> str:
    """Nick zaczynajacy sie jak formula excel by wykonal."""
    return f"'{text}" if text.lstrip().startswith(("=", "+", "-", "@")) else text


def to_csv(visits: Iterable[Visit], tz: tzinfo, names: Mapping[int, str]) -> bytes:
    """Kazda wizyta w osobnym wierszu; srednik i BOM, zeby polski excel otworzyl plik bez importu."""
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    writer.writerow(["osoba", "osoba_id", "kanal", "kanal_id", "wejscie", "wyjscie", "sekundy", "afk", "nadal_siedzi"])
    for visit in visits:
        writer.writerow([
            _cell(names.get(visit.user_id, visit.name)), visit.user_id, _cell(visit.channel), visit.channel_id,
            *(f"{datetime.fromtimestamp(at, tz):%Y-%m-%d %H:%M:%S}" for at in (visit.start, visit.end)),
            round(visit.seconds), int(visit.afk), int(visit.active),
        ])
    return out.getvalue().encode("utf-8-sig")
