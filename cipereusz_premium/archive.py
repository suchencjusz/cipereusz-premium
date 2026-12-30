"""Archiwum wiadomosci serwera w osobnym pliku sqlite.

Osobny plik, bo archiwum rosnie do setek tysiecy wiadomosci: glowna baza (pamiec, eksport)
zostaje mala, a zapisy jednego nie czekaja na drugie. Trzyma tylko wiadomosci ludzi.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Iterable

import aiosqlite

from .science import Result, Study, Trial

log = logging.getLogger(__name__)

# dluzsze wiadomosci i tak nic nie wnosza do statystyk, a zjadaja miejsce
CONTENT_MAX = 2000


@dataclass(slots=True)
class ArchivedMessage:
    id: int
    guild_id: int
    channel_id: int
    author_id: int
    author: str
    # sekundy od 1970 (utc), bo na liczbach sqlite liczy przerwy i godziny
    at: float
    content: str


@dataclass(slots=True)
class Silence:
    start: float
    end: float
    message_id: int
    channel_id: int
    author_id: int
    author: str
    content: str

    @property
    def seconds(self) -> float:
        return self.end - self.start


@dataclass(slots=True)
class Traffic:
    """Ile jedna osoba napisala na jednym kanale w pierwszej i drugiej czesci okresu."""

    channel_id: int
    author_id: int
    author: str
    older: int
    recent: int


@dataclass(slots=True)
class Entry:
    """Prognoza sobowtora na jeden dzien (date.toordinal()); truth pojawia sie po rozliczeniu.

    forecast: guess (prognozy), chance (ich szanse), naive (co mowi "bedzie jak poprzednio")
    truth: was (jak bylo), hit i naive (co trafilo)
    """

    day: int
    made: float
    forecast: dict[str, dict[str, Any]]
    truth: dict[str, dict[str, Any]] | None = None


class Archive:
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
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                author_id INTEGER NOT NULL,
                author TEXT NOT NULL,
                at REAL NOT NULL,
                content TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS messages_time ON messages (guild_id, at)",
            "CREATE INDEX IF NOT EXISTS messages_author ON messages (author_id)",
            # zaczepki bota: kiedy, jaka, kiedy ktos pisal przed nia i kiedy pierwszy raz po niej
            """
            CREATE TABLE IF NOT EXISTS pokes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                at REAL NOT NULL,
                before REAL NOT NULL,
                answered REAL
            )
            """,
            # badania bota naukowca i ich proby
            "CREATE TABLE IF NOT EXISTS science_studies (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,"
            " action TEXT NOT NULL, effect TEXT NOT NULL, started REAL NOT NULL, ended REAL, result TEXT)",
            "CREATE TABLE IF NOT EXISTS science_trials (id INTEGER PRIMARY KEY AUTOINCREMENT, study_id INTEGER NOT NULL,"
            " at REAL NOT NULL, treated INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0)",
            # godziny (sekundy // 3600), w ktorych na glosowym siedzialy co najmniej trzy osoby
            "CREATE TABLE IF NOT EXISTS voice_hours (guild_id INTEGER NOT NULL, hour INTEGER NOT NULL,"
            " PRIMARY KEY (guild_id, hour)) WITHOUT ROWID",
            # prognozy sobowtora: dzien (date.toordinal()), kiedy powstala, tresc i rozliczenie w json
            "CREATE TABLE IF NOT EXISTS doubles (guild_id INTEGER NOT NULL, day INTEGER NOT NULL, made REAL NOT NULL,"
            " forecast TEXT NOT NULL, truth TEXT, PRIMARY KEY (guild_id, day))",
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
            raise RuntimeError("archiwum nie jest otwarte")
        return self._connection

    async def _fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[Any]:
        async with self._db.execute(sql, tuple(params)) as cursor:
            return list(await cursor.fetchall())

    async def _write(self, sql: str, rows: list[tuple]) -> int:
        if not rows:
            return 0
        async with self._lock:
            before = self._db.total_changes
            await self._db.executemany(sql, rows)
            await self._db.commit()
            return self._db.total_changes - before

    # --- wiadomosci ----------------------------------------------------------

    async def add(self, messages: Iterable[ArchivedMessage]) -> int:
        """Dopisuje wiadomosci, ktorych jeszcze nie ma. Zwraca, ile nowych."""
        return await self._write(
            "INSERT OR IGNORE INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (m.id, m.guild_id, m.channel_id, m.author_id, m.author, m.at, m.content[:CONTENT_MAX])
                for m in messages
            ],
        )

    async def known(self, message_ids: Iterable[int]) -> set[int]:
        ids = list(message_ids)
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        rows = await self._fetchall(f"SELECT id FROM messages WHERE id IN ({marks})", ids)
        return {int(row[0]) for row in rows}

    async def edit(self, message_id: int, content: str) -> None:
        await self._write("UPDATE messages SET content = ? WHERE id = ?", [(content[:CONTENT_MAX], message_id)])

    async def delete(self, message_ids: Iterable[int]) -> int:
        return await self._write("DELETE FROM messages WHERE id = ?", [(mid,) for mid in message_ids])

    async def forget_user(self, author_id: int) -> int:
        # w prognozach zostaja tylko id; dni z ta osoba znikaja, a ostatnie policza sie na nowo bez niej
        mark = f"%{author_id}%"
        await self._write("DELETE FROM doubles WHERE forecast LIKE ? OR truth LIKE ?", [(mark, mark)])
        return await self._write("DELETE FROM messages WHERE author_id = ?", [(author_id,)])

    async def summary(self, guild_id: int) -> tuple[int, float | None, float | None]:
        """Ile wiadomosci, pierwsza i ostatnia chwila."""
        rows = await self._fetchall(
            "SELECT COUNT(*), MIN(at), MAX(at) FROM messages WHERE guild_id = ?", (guild_id,)
        )
        count, first, last = rows[0]
        return int(count), first, last

    async def authors(self, guild_id: int) -> list[str]:
        rows = await self._fetchall("SELECT DISTINCT author FROM messages WHERE guild_id = ?", (guild_id,))
        return [str(row[0]) for row in rows]

    async def author_names(self, guild_id: int) -> dict[int, str]:
        """Id -> ostatni nick."""
        rows = await self._fetchall(
            "SELECT author_id, author, MAX(at) FROM messages WHERE guild_id = ? GROUP BY author_id", (guild_id,)
        )
        return {int(author_id): str(author) for author_id, author, _ in rows}

    async def messages(
        self, guild_id: int, since: float = 0.0, until: float | None = None, limit: int = 200_000
    ) -> list[ArchivedMessage]:
        """Wiadomosci od najstarszej; przy limicie zostaja najnowsze."""
        rows = await self._fetchall(
            """
            SELECT * FROM (
                SELECT * FROM messages WHERE guild_id = ? AND at >= ? AND at < ?
                ORDER BY at DESC LIMIT ?
            ) ORDER BY at
            """,
            (guild_id, since, until if until is not None else 1e18, limit),
        )
        return [ArchivedMessage(*row) for row in rows]

    async def pages(
        self, guild_id: int, channels: Iterable[int], size: int = 20_000, since: float = -1.0
    ) -> AsyncIterator[list[ArchivedMessage]]:
        """Archiwum podanych kanalow od najstarszej wiadomosci, po kawalku, zeby nie zapchac pamieci."""
        ids = list(channels)
        marks = ",".join("?" * len(ids))
        at, last_id = since, 0
        while True:
            rows = await self._fetchall(
                f"""
                SELECT * FROM messages WHERE guild_id = ? AND at >= ? AND (at > ? OR id > ?) AND channel_id IN ({marks})
                ORDER BY at, id LIMIT ?
                """,
                (guild_id, at, at, last_id, *ids, size),
            )
            if not rows:
                return
            page = [ArchivedMessage(*row) for row in rows]
            yield page
            at, last_id = page[-1].at, page[-1].id

    async def between(self, channel_id: int, first_id: int, last_id: int) -> list[ArchivedMessage]:
        """Wiadomosci kanalu od pierwszej do ostatniej wlacznie."""
        rows = await self._fetchall(
            "SELECT * FROM messages WHERE id BETWEEN ? AND ? AND channel_id = ? ORDER BY id", (first_id, last_id, channel_id)
        )
        return [ArchivedMessage(*row) for row in rows]

    async def with_links(self, guild_id: int, channels: Iterable[int]) -> list[ArchivedMessage]:
        """Wiadomosci z linkami z podanych kanalow, od najstarszej."""
        ids = list(channels)
        marks = ",".join("?" * len(ids))
        rows = await self._fetchall(
            f"""
            SELECT * FROM messages WHERE guild_id = ? AND channel_id IN ({marks}) AND content LIKE '%http%'
            ORDER BY at, id
            """,
            (guild_id, *ids),
        )
        return [ArchivedMessage(*row) for row in rows]

    async def activity(self, guild_id: int, since: float) -> dict[int, tuple[int, int]]:
        """Dla kazdej godziny (sekundy // 3600): ile wiadomosci i od ilu osob."""
        rows = await self._fetchall(
            """
            SELECT CAST(at / 3600 AS INTEGER) AS hour, COUNT(*), COUNT(DISTINCT author_id)
            FROM messages WHERE guild_id = ? AND at >= ? GROUP BY hour
            """,
            (guild_id, since),
        )
        return {int(hour): (int(count), int(people)) for hour, count, people in rows}

    async def channels(self, guild_id: int) -> set[int]:
        rows = await self._fetchall("SELECT DISTINCT channel_id FROM messages WHERE guild_id = ?", (guild_id,))
        return {int(row[0]) for row in rows}

    async def hourly(
        self, guild_id: int, channels: Iterable[int], since: float = 0.0
    ) -> list[tuple[int, str, int, int, float]]:
        """Id autora, nick, godzina (sekundy // 3600), ile wiadomosci i ostatnia chwila, tylko z podanych kanalow."""
        ids = list(channels)
        marks = ",".join("?" * len(ids))
        rows = await self._fetchall(
            f"""
            SELECT author_id, author, CAST(at / 3600 AS INTEGER) AS hour, COUNT(*), MAX(at)
            FROM messages WHERE guild_id = ? AND at >= ? AND channel_id IN ({marks}) GROUP BY author_id, hour
            """,
            (guild_id, since, *ids),
        )
        return [(int(who), str(name), int(hour), int(count), float(at)) for who, name, hour, count, at in rows]

    async def windows(self, guild_id: int, seconds: int, since: float, until: float) -> dict[int, dict[int, int]]:
        """Dla kazdego okna (czas // seconds), w ktorym ktos pisal: ile wiadomosci na ktorym kanale."""
        rows = await self._fetchall(
            """
            SELECT CAST(at / ? AS INTEGER) AS slot, channel_id, COUNT(*)
            FROM messages WHERE guild_id = ? AND at >= ? AND at < ? GROUP BY slot, channel_id
            """,
            (seconds, guild_id, since, until),
        )
        windows: dict[int, dict[int, int]] = {}
        for slot, channel_id, count in rows:
            windows.setdefault(int(slot), {})[int(channel_id)] = int(count)
        return windows

    async def traffic(self, guild_id: int, since: float, middle: float) -> list[Traffic]:
        """Kto gdzie ile pisal od since do middle i od middle do teraz."""
        # przy MAX(at) sqlite bierze author z tego samego, czyli najnowszego wiersza
        rows = await self._fetchall(
            """
            SELECT channel_id, author_id, author, SUM(at < ?), SUM(at >= ?), MAX(at)
            FROM messages WHERE guild_id = ? AND at >= ? GROUP BY channel_id, author_id
            """,
            (middle, middle, guild_id, since),
        )
        return [Traffic(*row[:5]) for row in rows]

    async def silences(
        self, guild_id: int, min_seconds: float, before: float, limit: int = 300, channels: Iterable[int] | None = None
    ) -> list[Silence]:
        """Przerwy w pisaniu dluzsze niz min_seconds, od najnowszej, razem z wiadomoscia, ktora je przerwala.

        Z channels liczy sie tylko pisanie na tych kanalach; limit -1 = wszystkie.
        """
        ids = list(channels) if channels is not None else []
        only = f"AND channel_id IN ({','.join('?' * len(ids))})" if channels is not None else ""
        rows = await self._fetchall(
            f"""
            SELECT previous, at, id, channel_id, author_id, author, content FROM (
                SELECT *, LAG(at) OVER (ORDER BY at) AS previous FROM messages WHERE guild_id = ? {only}
            )
            WHERE at - previous >= ? AND at < ? ORDER BY at DESC LIMIT ?
            """,
            (guild_id, *ids, min_seconds, before, limit),
        )
        return [Silence(*row) for row in rows]

    # --- zaczepki (detonator) ------------------------------------------------

    async def add_poke(self, guild_id: int, kind: str, at: float, before: float) -> None:
        await self._write(
            "INSERT INTO pokes (guild_id, kind, at, before) VALUES (?, ?, ?, ?)", [(guild_id, kind, at, before)]
        )

    async def answer_pokes(self, guild_id: int, at: float) -> None:
        """Pierwsza wiadomosc po zaczepce konczy jej pomiar."""
        await self._write(
            "UPDATE pokes SET answered = ? WHERE guild_id = ? AND answered IS NULL AND at < ?", [(at, guild_id, at)]
        )

    async def pokes(self, guild_id: int) -> list[tuple[str, float, float, float | None]]:
        """Rodzaj, chwila zaczepki, ostatnia wiadomosc przed nia, pierwsza po niej."""
        rows = await self._fetchall(
            "SELECT kind, at, before, answered FROM pokes WHERE guild_id = ? ORDER BY at", (guild_id,)
        )
        return [(str(kind), float(at), float(before), answered) for kind, at, before, answered in rows]

    # --- badania (naukowiec) -------------------------------------------------

    async def add_study(self, guild_id: int, action: str, effect: str, started: float) -> None:
        await self._write(
            "INSERT INTO science_studies (guild_id, action, effect, started) VALUES (?, ?, ?, ?)",
            [(guild_id, action, effect, started)],
        )

    async def studies(self, guild_id: int) -> list[Study]:
        """Od najstarszego; trwajace jest ostatnie i nie ma ended."""
        rows = await self._fetchall(
            "SELECT id, action, effect, started, ended, result FROM science_studies WHERE guild_id = ? ORDER BY id", (guild_id,)
        )
        return [Study(*row[:5], Result(**json.loads(row[5])) if row[5] else None) for row in rows]

    async def finish_study(self, study: Study) -> None:
        await self._write(
            "UPDATE science_studies SET ended = ?, result = ? WHERE id = ?",
            [(study.ended, json.dumps(asdict(study.result)), study.id)],
        )

    async def add_trial(self, study_id: int, at: float, treated: bool) -> int:
        async with self._lock:
            cursor = await self._db.execute(
                "INSERT INTO science_trials (study_id, at, treated) VALUES (?, ?, ?)", (study_id, at, treated)
            )
            await self._db.commit()
            return cursor.lastrowid

    async def mark_trial_sent(self, trial_id: int) -> None:
        await self._write("UPDATE science_trials SET sent = 1 WHERE id = ?", [(trial_id,)])

    async def trials(self, study_id: int) -> list[Trial]:
        rows = await self._fetchall("SELECT at, treated, sent FROM science_trials WHERE study_id = ? ORDER BY id", (study_id,))
        return [Trial(at, bool(treated), bool(sent)) for at, treated, sent in rows]

    async def count_between(self, guild_id: int, since: float, until: float) -> tuple[int, int]:
        """Ile wiadomosci i od ilu osob."""
        rows = await self._fetchall(
            "SELECT COUNT(*), COUNT(DISTINCT author_id) FROM messages WHERE guild_id = ? AND at > ? AND at <= ?",
            (guild_id, since, until),
        )
        return rows[0]

    # --- glosowy (rytm) ------------------------------------------------------

    async def add_voice_hour(self, guild_id: int, hour: int) -> None:
        await self._write("INSERT OR IGNORE INTO voice_hours VALUES (?, ?)", [(guild_id, hour)])

    async def voice_hours(self, guild_id: int, since: float) -> set[int]:
        rows = await self._fetchall(
            "SELECT hour FROM voice_hours WHERE guild_id = ? AND hour >= ?", (guild_id, int(since // 3600))
        )
        return {int(row[0]) for row in rows}

    # --- prognozy (sobowtor) -------------------------------------------------

    async def save_doubles(self, guild_id: int, entries: Iterable[Entry]) -> None:
        await self._write(
            "INSERT OR REPLACE INTO doubles VALUES (?, ?, ?, ?, ?)",
            [
                (guild_id, e.day, e.made, json.dumps(e.forecast), json.dumps(e.truth) if e.truth is not None else None)
                for e in entries
            ],
        )

    async def doubles(self, guild_id: int, since_day: int) -> list[Entry]:
        """Prognozy od podanego dnia, od najstarszej."""
        rows = await self._fetchall(
            "SELECT day, made, forecast, truth FROM doubles WHERE guild_id = ? AND day >= ? ORDER BY day",
            (guild_id, since_day),
        )
        return [
            Entry(day, made, json.loads(forecast), json.loads(truth) if truth else None)
            for day, made, forecast, truth in rows
        ]
