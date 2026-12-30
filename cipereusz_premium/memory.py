from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import aiosqlite

from .gifs import Gif
from .text import all_words, content_words, count_shared, fold, mentions_name, same_word, search_prefix

log = logging.getLogger(__name__)

SCHEMA_VERSION = 2
PROFILE_MAX_CHARS = 500
LORE_MAX_CHARS = 240
ALIASES_MAX = 8
# wpis uzyty w odpowiedzi nie wraca sam z siebie przez ten czas
LORE_COOLDOWN = timedelta(hours=48)
LORE_KINDS = ("cytat", "przypal", "obietnica", "dlug", "zart", "relacja")

# Stara ekstrakcja brala "@szary cipereuszek" za wyzwisko i zapisywala setki
# wpisow "X nazwal Y cipereuszkiem". Przy przenosinach bazy odsiewamy je razem
# z ogolnikami o wulgaryzmach i gifach.
_OLD_NAME_CALLING_RE = re.compile(r"\b(?:nazyw|nazwa[ln]|zwrac\w* sie|zwroci\w* sie|o?tag(?:owa|uje)|zwala)")
_OLD_BOT_RE = re.compile(r"\bcip(?:ek|iek|k|er|c|a\b)")
_OLD_GENERIC_RE = re.compile(r"wulgar")
_OLD_LINKS_RE = re.compile(r"\b(?:gif|link|udostepni)")


def _is_old_junk(text: str) -> bool:
    folded = fold(text)
    # wpis zaczynajacy sie od "@" to surowa wiadomosc, zwykle do bota
    if folded.startswith("@") or _OLD_GENERIC_RE.search(folded):
        return True
    return bool(_OLD_NAME_CALLING_RE.search(folded) and _OLD_BOT_RE.search(folded))


def _clean_old_profile(text: str) -> str:
    """Stary profil to fragmenty sklejone " | ", uciete z przodu do 600 znakow."""
    fragments = [fragment.strip() for fragment in text.split("|")]
    if len(text) >= 600:
        fragments = fragments[1:]

    kept: list[str] = []
    size = 0
    for fragment in reversed(fragments):
        folded = fold(fragment)
        # dluzszy opis ma zwykle cos konkretnego obok wzmianki o gifach
        generic = len(fragment) < 80 and (_OLD_GENERIC_RE.search(folded) or _OLD_LINKS_RE.search(folded))
        if not fragment or generic:
            continue
        size += len(fragment) + 1
        if size > PROFILE_MAX_CHARS:
            break
        kept.insert(0, fragment)
    return " ".join(kept)


def _same_debt(first: list[str], second: list[str]) -> bool:
    """Te same slowa w tej samej kolejnosci: "Bartek wisi Oli" to nie "Ola wisi Bartkowi"."""
    return len(first) == len(second) and all(
        one == two or (not one.isdigit() and not two.isdigit() and same_word(one, two))
        for one, two in zip(first, second)
    )


def _same_event(first: str, second: str) -> bool:
    """Prawie te same slowa, te same liczby i ta sama osoba na poczatku zdania."""
    ordered, other_ordered = all_words(first), all_words(second)
    if sorted(filter(str.isdigit, ordered)) != sorted(filter(str.isdigit, other_ordered)):
        return False
    if ordered and other_ordered and not same_word(ordered[0], other_ordered[0]):
        return False
    words, other_words = content_words(first), content_words(second)
    shared = min(count_shared(words, other_words), count_shared(other_words, words))
    return shared / max(len(words), len(other_words), 1) >= 0.7


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class UserProfile:
    user_id: str
    name: str
    profile: str
    aliases: list[str] = field(default_factory=list)


@dataclass(slots=True)
class LoreEntry:
    id: int
    kind: str
    text: str
    created_at: str
    last_used_at: str | None
    tags: str = ""
    user_ids: set[str] = field(default_factory=set)

    @property
    def date(self) -> str:
        return self.created_at[:10]

    @property
    def words(self) -> set[str]:
        return content_words(f"{self.text} {self.tags}")


@dataclass(slots=True)
class MessageRecord:
    message_id: int
    guild_id: int
    channel_id: int
    user_id: str
    username: str
    content: str
    created_at: str


@dataclass(frozen=True, slots=True)
class Reminder:
    """Czeka na chwile (due_at) albo na tylu ludzi na glosowym (people)."""

    id: int
    guild_id: int
    channel_id: int
    author_id: int
    user_id: int
    text: str
    due_at: float | None
    people: int | None


class MemoryStore:
    def __init__(self, database_path: str) -> None:
        self.database_path = database_path
        self._connection: aiosqlite.Connection | None = None
        # jedno polaczenie na wszystkie zadania: bez blokady commit jednego
        # zadania moglby zapisac polowe zmian drugiego
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        path = Path(self.database_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        self._connection = await aiosqlite.connect(self.database_path)
        self._connection.row_factory = aiosqlite.Row

        await self._connection.execute("PRAGMA journal_mode=WAL")
        await self._connection.execute("PRAGMA synchronous=NORMAL")
        await self._connection.execute("PRAGMA temp_store=MEMORY")
        await self._migrate()
        await self._connection.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        await self._connection.execute(
            "CREATE TABLE IF NOT EXISTS ideas (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id TEXT NOT NULL,"
            " created_at TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL)"
        )
        await self._connection.execute(
            "CREATE TABLE IF NOT EXISTS reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,"
            " channel_id INTEGER NOT NULL, author_id INTEGER NOT NULL, user_id INTEGER NOT NULL, text TEXT NOT NULL,"
            " due_at REAL, people INTEGER)"
        )
        await self._connection.execute(
            "CREATE TABLE IF NOT EXISTS character_replies (message_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,"
            " specimen INTEGER NOT NULL, talk TEXT NOT NULL, answered INTEGER NOT NULL DEFAULT 0)"
        )
        for statement in (
            "CREATE TABLE IF NOT EXISTS gifs (message_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,"
            " channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL, name TEXT NOT NULL, at REAL NOT NULL,"
            " about TEXT NOT NULL, settled INTEGER NOT NULL DEFAULT 0)",
            "CREATE INDEX IF NOT EXISTS gifs_guild ON gifs (guild_id, at)",
            "CREATE TABLE IF NOT EXISTS gif_reactions (message_id INTEGER NOT NULL, user_id INTEGER NOT NULL,"
            " emoji TEXT NOT NULL, PRIMARY KEY (message_id, user_id, emoji)) WITHOUT ROWID",
            # duel_id to pierwszy gif serii, a wiersz to jedna osoba
            "CREATE TABLE IF NOT EXISTS gif_duels (duel_id INTEGER NOT NULL, guild_id INTEGER NOT NULL,"
            " channel_id INTEGER NOT NULL, at REAL NOT NULL, user_id INTEGER NOT NULL, won INTEGER NOT NULL,"
            " PRIMARY KEY (duel_id, user_id)) WITHOUT ROWID",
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
            raise RuntimeError("baza pamieci nie jest otwarta")
        return self._connection

    async def _fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[aiosqlite.Row]:
        async with self._db.execute(sql, tuple(params)) as cursor:
            return list(await cursor.fetchall())

    async def _fetchone(self, sql: str, params: Iterable[Any] = ()) -> aiosqlite.Row | None:
        async with self._db.execute(sql, tuple(params)) as cursor:
            return await cursor.fetchone()

    # --- schemat -------------------------------------------------------------

    async def _migrate(self) -> None:
        row = await self._fetchone("PRAGMA user_version")
        version = int(row[0]) if row is not None else 0
        if version >= SCHEMA_VERSION:
            return

        old_table = await self._fetchone(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'user_profiles'"
        )
        if old_table is not None:
            backup_path = f"{self.database_path}.przed-v{SCHEMA_VERSION}.sqlite3"
            if not Path(backup_path).exists():
                await self.export_to(backup_path)
                log.info("teczka: kopia starej bazy: %s", backup_path)

        try:
            # bez jawnego BEGIN sqlite3 commitowalby kazde CREATE osobno
            await self._db.execute("BEGIN")
            for statement in (
                """
                CREATE TABLE IF NOT EXISTS user_profiles (
                    user_id TEXT PRIMARY KEY,
                    discord_name TEXT NOT NULL,
                    general_vibe TEXT NOT NULL
                )
                """,
                "ALTER TABLE user_profiles ADD COLUMN aliases TEXT NOT NULL DEFAULT '[]'",
                """
                CREATE TABLE lore (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    tags TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT
                )
                """,
                "CREATE INDEX lore_guild ON lore (guild_id, created_at)",
                """
                CREATE TABLE lore_users (
                    lore_id INTEGER NOT NULL,
                    user_id TEXT NOT NULL,
                    PRIMARY KEY (lore_id, user_id)
                ) WITHOUT ROWID
                """,
                "CREATE INDEX lore_users_user ON lore_users (user_id)",
                "CREATE VIRTUAL TABLE lore_fts USING fts5(body)",
                """
                CREATE TABLE pending_messages (
                    message_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    user_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """,
                """
                CREATE TABLE hits (
                    message_id INTEGER PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    reply TEXT NOT NULL,
                    stars INTEGER NOT NULL
                )
                """,
                "CREATE TABLE learned_channels (channel_id INTEGER PRIMARY KEY, last_message_id INTEGER NOT NULL)",
            ):
                await self._db.execute(statement)

            moved = 0
            old_dirt = await self._fetchone(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'user_dirt'"
            )
            if old_dirt is not None:
                names: dict[str, str] = {}
                for row in await self._fetchall("SELECT user_id, discord_name, general_vibe FROM user_profiles"):
                    user_id = str(row["user_id"])
                    # model wpisywal tez id z przykladu ("123"), prawdziwe maja 17-20 cyfr
                    if len(user_id) < 17:
                        await self._db.execute("DELETE FROM user_profiles WHERE user_id = ?", (user_id,))
                        continue
                    names[user_id] = str(row["discord_name"])
                    await self._db.execute(
                        "UPDATE user_profiles SET general_vibe = ? WHERE user_id = ?",
                        (_clean_old_profile(str(row["general_vibe"])), user_id),
                    )

                # stare brudy nie maja zapisanego serwera, guild_id='' znaczy "kazdy"
                for dirt in await self._fetchall("SELECT user_id, date, memory_text FROM user_dirt ORDER BY date"):
                    user_id, text = str(dirt["user_id"]), str(dirt["memory_text"])
                    if len(user_id) < 17 or _is_old_junk(text):
                        continue
                    name = names.get(user_id, "")
                    if name and not mentions_name(fold(text), name):
                        text = f"{name}: {text}"
                    moved += await self._insert_lore("", "przypal", text, [user_id], str(dirt["date"]))
                await self._db.execute("DROP TABLE user_dirt")

            await self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            await self._db.commit()
        except Exception:
            await self._db.rollback()
            raise
        log.info("teczka: baza w wersji %d, przeniesiono %d brudow", SCHEMA_VERSION, moved)

    async def export_to(self, dest_path: str) -> None:
        """Robi bezpieczna, spojna kopie bazy do dest_path.

        Baza dziala w trybie WAL i jest caly czas aktywna, wiec zwykle
        skopiowanie pliku .sqlite3 mogloby pominac dane wciaz siedzace w
        pliku -wal albo zlapac baze w trakcie zapisu. Uzywamy do tego API
        backup() z sqlite3 (przez aiosqlite), ktore robi to poprawnie.
        """
        path = Path(dest_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.unlink()

        dest = await aiosqlite.connect(dest_path)
        try:
            await self._db.backup(dest)
        finally:
            await dest.close()

    # --- ludzie --------------------------------------------------------------

    @staticmethod
    def _to_profile(row: aiosqlite.Row) -> UserProfile:
        try:
            aliases = [str(alias) for alias in json.loads(row["aliases"])]
        except (TypeError, ValueError):
            aliases = []
        return UserProfile(str(row["user_id"]), str(row["discord_name"]), str(row["general_vibe"]), aliases)

    async def get_profile(self, user_id: str) -> UserProfile | None:
        row = await self._fetchone("SELECT * FROM user_profiles WHERE user_id = ?", (user_id,))
        return self._to_profile(row) if row is not None else None

    async def get_profiles(self, user_ids: Iterable[str]) -> list[UserProfile]:
        ids = list(dict.fromkeys(user_ids))
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = await self._fetchall(f"SELECT * FROM user_profiles WHERE user_id IN ({marks})", ids)
        by_id = {str(row["user_id"]): self._to_profile(row) for row in rows}
        return [by_id[user_id] for user_id in ids if user_id in by_id]

    async def save_profile(
        self, user_id: str, name: str, profile: str, aliases: Iterable[str] = ()
    ) -> None:
        """Zapisuje profil w calosci (model dostaje stary i zwraca zaktualizowany)."""
        async with self._lock:
            existing = await self.get_profile(user_id)
            profile = profile.strip()[:PROFILE_MAX_CHARS]
            merged = list(existing.aliases) if existing is not None else []

            if existing is not None:
                profile = profile or existing.profile
                if fold(existing.name) != fold(name):
                    merged.append(existing.name)

            seen = {fold(name)}
            unique: list[str] = []
            for alias in [*merged, *aliases]:
                alias = str(alias).strip()
                if 3 <= len(alias) <= 32 and fold(alias) not in seen:
                    seen.add(fold(alias))
                    unique.append(alias)

            await self._db.execute(
                """
                INSERT INTO user_profiles (user_id, discord_name, general_vibe, aliases)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    discord_name = excluded.discord_name,
                    general_vibe = excluded.general_vibe,
                    aliases = excluded.aliases
                """,
                (user_id, name, profile, json.dumps(unique[-ALIASES_MAX:], ensure_ascii=False)),
            )
            await self._db.commit()

    async def all_names(self) -> list[str]:
        """Nicki i ksywki wszystkich znanych osob."""
        names: list[str] = []
        for profile in map(self._to_profile, await self._fetchall("SELECT * FROM user_profiles")):
            names += [profile.name, *profile.aliases]
        return names

    async def find_people(self, text: str) -> list[str]:
        """Id osob, ktorych nick albo ksywka pada w tekscie."""
        folded = fold(text)
        if not folded.strip():
            return []
        rows = await self._fetchall("SELECT * FROM user_profiles")
        return [
            profile.user_id
            for profile in map(self._to_profile, rows)
            if any(mentions_name(folded, name) for name in (profile.name, *profile.aliases))
        ]

    # --- lore ----------------------------------------------------------------

    async def _lore_from_rows(self, rows: Iterable[aiosqlite.Row]) -> list[LoreEntry]:
        entries = {
            int(row["id"]): LoreEntry(
                int(row["id"]), str(row["kind"]), str(row["text"]), str(row["created_at"]),
                row["last_used_at"], str(row["tags"]),
            )
            for row in rows
        }
        if entries:
            marks = ",".join("?" * len(entries))
            for row in await self._fetchall(
                f"SELECT lore_id, user_id FROM lore_users WHERE lore_id IN ({marks})", entries
            ):
                entries[int(row["lore_id"])].user_ids.add(str(row["user_id"]))
        return list(entries.values())

    async def _match_lore(self, guild_id: str, words: Iterable[str], limit: int) -> list[LoreEntry]:
        # slowa to samo [a-z0-9], wiec sa bezpieczne w skladni fts5
        query = " OR ".join(f"{prefix}*" for prefix in sorted({search_prefix(word) for word in words}))
        if not query:
            return []
        rows = await self._fetchall(
            """
            SELECT lore.* FROM lore_fts JOIN lore ON lore.id = lore_fts.rowid
            WHERE lore_fts MATCH ? AND lore.guild_id IN (?, '')
            ORDER BY bm25(lore_fts) LIMIT ?
            """,
            (query, guild_id, limit),
        )
        return await self._lore_from_rows(rows)

    async def _insert_lore(
        self,
        guild_id: str,
        kind: str,
        text: str,
        user_ids: Iterable[str],
        created_at: str,
        tags: Iterable[str] = (),
    ) -> bool:
        """Dodaje wpis, o ile nie ma juz prawie takiego samego. Bez commita."""
        text = " ".join(text.split())[:LORE_MAX_CHARS]
        if not text:
            return False

        ids = {user_id for user_id in user_ids if user_id}
        for other in await self._match_lore(guild_id, content_words(text), 10):
            if ids and other.user_ids and not ids & other.user_ids:
                continue
            if "dlug" in (kind, other.kind):
                same = _same_debt(all_words(text), all_words(other.text))
            else:
                same = _same_event(text, other.text)
            if same:
                return False

        tag_text = " ".join(tags)[:LORE_MAX_CHARS]
        cursor = await self._db.execute(
            "INSERT INTO lore (guild_id, kind, text, tags, created_at) VALUES (?, ?, ?, ?, ?)",
            (guild_id, kind if kind in LORE_KINDS else "przypal", text, tag_text, created_at),
        )
        lore_id = cursor.lastrowid
        await cursor.close()
        await self._db.execute("INSERT INTO lore_fts (rowid, body) VALUES (?, ?)", (lore_id, fold(f"{text} {tag_text}")))
        await self._db.executemany(
            "INSERT INTO lore_users (lore_id, user_id) VALUES (?, ?)", [(lore_id, user_id) for user_id in ids]
        )
        return True

    async def add_lore(
        self,
        guild_id: int,
        kind: str,
        text: str,
        user_ids: Iterable[str],
        created_at: str | None = None,
        tags: Iterable[str] = (),
    ) -> bool:
        async with self._lock:
            try:
                added = await self._insert_lore(
                    str(guild_id), kind, text, user_ids, created_at or _utc_now().isoformat(), tags
                )
                await self._db.commit()
            except Exception:
                await self._db.rollback()
                raise
        return added

    async def recall(
        self, guild_id: int, user_ids: Iterable[str], text: str, limit: int = 4
    ) -> list[LoreEntry]:
        """Wybiera wspomnienia pasujace do osob i tematu rozmowy."""
        people = {user_id for user_id in user_ids if user_id}
        words = content_words(text)
        candidates = {entry.id: entry for entry in await self._match_lore(str(guild_id), words, 40)}

        if people:
            marks = ",".join("?" * len(people))
            rows = await self._fetchall(
                f"""
                SELECT * FROM lore WHERE guild_id IN (?, '')
                AND id IN (SELECT lore_id FROM lore_users WHERE user_id IN ({marks}))
                ORDER BY RANDOM() LIMIT 40
                """,
                (str(guild_id), *people),
            )
            for entry in await self._lore_from_rows(rows):
                candidates.setdefault(entry.id, entry)

        rested_before = (_utc_now() - LORE_COOLDOWN).isoformat()
        topical: list[tuple[float, LoreEntry]] = []
        personal: list[tuple[float, LoreEntry]] = []
        for entry in candidates.values():
            if entry.last_used_at is not None and entry.last_used_at > rested_before:
                continue
            overlap = count_shared(words, entry.words)
            about_people = bool(people & entry.user_ids)
            score = 2 * overlap + 1.5 * about_people + random.random()
            if overlap:
                topical.append((score, entry))
            elif about_people:
                personal.append((score, entry))

        topical.sort(key=lambda item: item[0], reverse=True)
        personal.sort(key=lambda item: item[0], reverse=True)
        # wpisy o osobie, ale nie na temat: najwyzej dwa, zeby nie rozpraszaly
        chosen = [*topical[:limit], *personal[:2]][:limit]
        return [entry for _, entry in chosen]

    async def search_lore(
        self, guild_id: int, text: str, user_ids: Iterable[str] = (), limit: int = 8
    ) -> list[LoreEntry]:
        """Szukanie na zadanie: bez przerwy po uzyciu i bez losowosci."""
        people = set(user_ids)
        found = await self._match_lore(str(guild_id), content_words(text), 60)
        if people:
            about = [entry for entry in found if entry.user_ids & people]
            known = {entry.id for entry in about}
            about += [e for e in await self.user_lore(guild_id, people, limit) if e.id not in known]
            found = about
        return found[:limit]

    async def user_lore(self, guild_id: int, user_ids: Iterable[str], limit: int = 10) -> list[LoreEntry]:
        ids = list(user_ids)
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = await self._fetchall(
            f"""
            SELECT * FROM lore WHERE guild_id IN (?, '')
            AND id IN (SELECT lore_id FROM lore_users WHERE user_id IN ({marks}))
            ORDER BY created_at DESC LIMIT ?
            """,
            (str(guild_id), *ids, limit),
        )
        return await self._lore_from_rows(rows)

    async def mark_used(self, entries: Iterable[LoreEntry], reply: str) -> int:
        """Daje przerwe wpisom, do ktorych odpowiedz faktycznie nawiazala."""
        reply_words = content_words(reply)
        used = [entry.id for entry in entries if count_shared(reply_words, content_words(entry.text)) >= 2]
        if used:
            async with self._lock:
                await self._db.executemany(
                    "UPDATE lore SET last_used_at = ? WHERE id = ?",
                    [(_utc_now().isoformat(), lore_id) for lore_id in used],
                )
                await self._db.commit()
        return len(used)

    # --- kolejka do nauki ----------------------------------------------------

    async def add_pending(self, message: MessageRecord) -> None:
        async with self._lock:
            await self._db.execute(
                "INSERT OR IGNORE INTO pending_messages VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    message.message_id, message.guild_id, message.channel_id, message.user_id,
                    message.username, message.content, message.created_at,
                ),
            )
            await self._db.commit()

    async def get_pending(self, guild_id: int) -> list[MessageRecord]:
        rows = await self._fetchall(
            "SELECT * FROM pending_messages WHERE guild_id = ? ORDER BY message_id", (guild_id,)
        )
        return [MessageRecord(*row) for row in rows]

    async def delete_pending(self, message_ids: Iterable[int]) -> None:
        async with self._lock:
            await self._db.executemany(
                "DELETE FROM pending_messages WHERE message_id = ?", [(mid,) for mid in message_ids]
            )
            await self._db.commit()

    async def get_learned_until(self, channel_id: int) -> int | None:
        row = await self._fetchone(
            "SELECT last_message_id FROM learned_channels WHERE channel_id = ?", (channel_id,)
        )
        return int(row[0]) if row is not None else None

    async def set_learned_until(self, channel_id: int, message_id: int) -> None:
        async with self._lock:
            await self._db.execute(
                "INSERT OR REPLACE INTO learned_channels VALUES (?, ?)", (channel_id, message_id)
            )
            await self._db.commit()

    async def get_setting(self, key: str) -> str:
        row = await self._fetchone("SELECT value FROM settings WHERE key = ?", (key,))
        return str(row[0]) if row is not None else ""

    async def set_setting(self, key: str, value: str) -> None:
        async with self._lock:
            await self._db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))
            await self._db.commit()

    # --- przypomnienia -------------------------------------------------------

    async def add_reminder(
        self, guild_id: int, channel_id: int, author_id: int, user_id: int, text: str,
        due_at: float | None, people: int | None,
    ) -> Reminder:
        values = (guild_id, channel_id, author_id, user_id, text, due_at, people)
        async with self._lock:
            cursor = await self._db.execute(
                "INSERT INTO reminders (guild_id, channel_id, author_id, user_id, text, due_at, people)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                values,
            )
            await self._db.commit()
        return Reminder(int(cursor.lastrowid), *values)

    async def get_reminders(self, guild_id: int) -> list[Reminder]:
        """Od najblizszego; te na liczbe osob na koncu."""
        rows = await self._fetchall(
            "SELECT * FROM reminders WHERE guild_id = ? ORDER BY due_at IS NULL, due_at, id", (guild_id,)
        )
        return [Reminder(**dict(row)) for row in rows]

    async def delete_reminder(self, reminder_id: int) -> None:
        async with self._lock:
            await self._db.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
            await self._db.commit()

    # --- ewolucja charakteru -------------------------------------------------

    async def add_character_reply(self, message_id: int, guild_id: int, specimen: int, talk: str) -> None:
        async with self._lock:
            await self._db.execute(
                "INSERT OR IGNORE INTO character_replies (message_id, guild_id, specimen, talk) VALUES (?, ?, ?, ?)",
                (message_id, guild_id, specimen, talk),
            )
            await self._db.commit()

    async def mark_character_answered(self, message_id: int) -> None:
        async with self._lock:
            await self._db.execute("UPDATE character_replies SET answered = 1 WHERE message_id = ?", (message_id,))
            await self._db.commit()

    async def character_talks(self, guild_id: int) -> list[tuple[int, int, int]]:
        """Dla kazdej rozmowy: numer wersji, ile napisala wiadomosci i na ile byl odzew."""
        rows = await self._fetchall(
            "SELECT specimen, COUNT(*), SUM(answered) FROM character_replies WHERE guild_id = ? GROUP BY talk, specimen",
            (guild_id,),
        )
        return [(int(row[0]), int(row[1]), int(row[2])) for row in rows]

    async def clear_character_replies(self, guild_id: int) -> None:
        async with self._lock:
            await self._db.execute("DELETE FROM character_replies WHERE guild_id = ?", (guild_id,))
            await self._db.commit()

    # --- pojedynki na gify ---------------------------------------------------

    async def add_gif(self, guild_id: int, gif: Gif) -> None:
        async with self._lock:
            await self._db.execute(
                "INSERT OR IGNORE INTO gifs (message_id, guild_id, channel_id, user_id, name, at, about)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (gif.message_id, guild_id, gif.channel_id, gif.user_id, gif.name, gif.at, gif.about),
            )
            await self._db.commit()

    async def gif_reaction(self, message_id: int, user_id: int, emoji: str, added: bool) -> None:
        """Reakcje pod zwyklymi wiadomosciami i wlasne reakcje autora sa pomijane."""
        async with self._lock:
            if added:
                await self._db.execute(
                    "INSERT OR IGNORE INTO gif_reactions (message_id, user_id, emoji)"
                    " SELECT message_id, ?, ? FROM gifs WHERE message_id = ? AND user_id != ?",
                    (user_id, emoji, message_id, user_id),
                )
            else:
                await self._db.execute(
                    "DELETE FROM gif_reactions WHERE message_id = ? AND user_id = ? AND emoji = ?",
                    (message_id, user_id, emoji),
                )
            await self._db.commit()

    async def gifs(self, guild_id: int, since: float, *, unsettled: bool = False) -> list[Gif]:
        rows = await self._fetchall(
            "SELECT g.*, (SELECT group_concat(DISTINCT r.user_id) FROM gif_reactions r WHERE r.message_id = g.message_id) AS fans"
            " FROM gifs g WHERE g.guild_id = ? AND g.at >= ? AND g.settled <= ? ORDER BY g.at",
            (guild_id, since, 0 if unsettled else 1),
        )
        return [
            Gif(row["message_id"], row["channel_id"], row["user_id"], row["name"], row["at"], row["about"],
                {int(user) for user in (row["fans"] or "").split(",") if user})
            for row in rows
        ]

    async def settle_gifs(self, message_ids: Iterable[int]) -> None:
        async with self._lock:
            await self._db.executemany("UPDATE gifs SET settled = 1 WHERE message_id = ?", [(key,) for key in message_ids])
            await self._db.commit()

    async def delete_gif(self, message_id: int) -> None:
        async with self._lock:
            for table in ("gifs", "gif_reactions"):
                await self._db.execute(f"DELETE FROM {table} WHERE message_id = ?", (message_id,))
            await self._db.commit()

    async def add_gif_duel(
        self, guild_id: int, channel_id: int, duel_id: int, at: float, people: Iterable[tuple[int, bool]]
    ) -> None:
        async with self._lock:
            await self._db.executemany(
                "INSERT OR IGNORE INTO gif_duels (duel_id, guild_id, channel_id, at, user_id, won) VALUES (?, ?, ?, ?, ?, ?)",
                [(duel_id, guild_id, channel_id, at, user_id, int(won)) for user_id, won in people],
            )
            await self._db.commit()

    async def gif_duels(self, guild_id: int, since: float) -> list[tuple[int, int, bool]]:
        """Kanal, osoba i czy wygrala, po jednym wierszu na osobe w kazdym pojedynku."""
        rows = await self._fetchall(
            "SELECT channel_id, user_id, won FROM gif_duels WHERE guild_id = ? AND at >= ?", (guild_id, since)
        )
        return [(row["channel_id"], row["user_id"], bool(row["won"])) for row in rows]

    async def last_gif_duel(self, guild_id: int) -> float:
        row = await self._fetchone("SELECT MAX(at) FROM gif_duels WHERE guild_id = ?", (guild_id,))
        return float(row[0]) if row is not None and row[0] is not None else 0.0

    # --- pomysly na moduly ---------------------------------------------------

    async def sample_lore(self, guild_id: int, newest: int = 30, older: int = 30) -> list[LoreEntry]:
        """Najnowsze wspomnienia i losowe starsze, zeby kazda analiza widziala troche co innego."""
        rows = await self._fetchall(
            "SELECT * FROM lore WHERE guild_id IN (?, '') ORDER BY created_at DESC", (str(guild_id),)
        )
        rest = rows[newest:]
        return await self._lore_from_rows([*rows[:newest], *random.sample(rest, min(older, len(rest)))])

    async def add_ideas(self, guild_id: int, ideas: Iterable[tuple[str, str]]) -> list[int]:
        """Zapisuje pomysly (nazwa, opis), ktorych jeszcze nie bylo. Zwraca ich numery."""
        async with self._lock:
            known = {fold(title) for title in await self.idea_titles(guild_id)}
            ids = []
            for title, body in ideas:
                if fold(title) in known:
                    continue
                known.add(fold(title))
                cursor = await self._db.execute(
                    "INSERT INTO ideas (guild_id, created_at, title, body) VALUES (?, ?, ?, ?)",
                    (str(guild_id), _utc_now().isoformat(), title, body),
                )
                ids.append(int(cursor.lastrowid))
            await self._db.commit()
        return ids

    async def idea_titles(self, guild_id: int) -> list[str]:
        """Nazwy wszystkich pomyslow, takze przejrzanych, zeby bot ich nie powtarzal."""
        rows = await self._fetchall("SELECT title FROM ideas WHERE guild_id = ? ORDER BY id", (str(guild_id),))
        return [str(row[0]) for row in rows]

    async def get_ideas(self, guild_id: int) -> list[tuple[int, str, str, str]]:
        """Nieprzejrzane pomysly od najnowszych: numer, dzien, nazwa, opis."""
        rows = await self._fetchall(
            "SELECT * FROM ideas WHERE guild_id = ? AND body != '' ORDER BY id DESC", (str(guild_id),)
        )
        return [(int(row["id"]), str(row["created_at"])[:10], str(row["title"]), str(row["body"])) for row in rows]

    async def export_ideas(self) -> list[dict[str, Any]]:
        """Wszystkie pomysly ze wszystkich serwerow, do pliku json. Po odhaczonych zostala sama nazwa."""
        rows = await self._fetchall("SELECT id, guild_id, created_at, title, body FROM ideas ORDER BY id")
        return [{**dict(row), "dismissed": not row["body"]} for row in rows]

    async def dismiss_ideas(self, guild_id: int, idea_id: int | None = None) -> int:
        """Odhacza jeden pomysl albo wszystkie (None); zostaje sama nazwa."""
        async with self._lock:
            cursor = await self._db.execute(
                "UPDATE ideas SET body = '' WHERE guild_id = ? AND body != '' AND (? IS NULL OR id = ?)",
                (str(guild_id), idea_id, idea_id),
            )
            await self._db.commit()
        return cursor.rowcount

    # --- teksty z gwiazdkami -------------------------------------------------

    async def save_hit(
        self, message_id: int, guild_id: int, user_id: str, prompt: str, reply: str, stars: int
    ) -> None:
        async with self._lock:
            await self._db.execute(
                "INSERT OR REPLACE INTO hits VALUES (?, ?, ?, ?, ?, ?)",
                (message_id, str(guild_id), user_id, prompt, reply, stars),
            )
            await self._db.commit()

    async def delete_hit(self, message_id: int) -> None:
        async with self._lock:
            await self._db.execute("DELETE FROM hits WHERE message_id = ?", (message_id,))
            await self._db.commit()

    async def get_hits(self, guild_id: int, limit: int = 3) -> list[tuple[str, str]]:
        rows = await self._fetchall(
            "SELECT prompt, reply FROM hits WHERE guild_id = ? ORDER BY RANDOM() LIMIT ?",
            (str(guild_id), limit),
        )
        return [(str(row["prompt"]), str(row["reply"])) for row in rows]

    # --- zapominanie ---------------------------------------------------------

    async def _delete_lore(self, ids: list[int]) -> None:
        params = [(lore_id,) for lore_id in ids]
        await self._db.executemany("DELETE FROM lore WHERE id = ?", params)
        await self._db.executemany("DELETE FROM lore_users WHERE lore_id = ?", params)
        await self._db.executemany("DELETE FROM lore_fts WHERE rowid = ?", params)

    async def forget_entry(self, lore_id: int) -> bool:
        """Kasuje jeden wpis po numerze (z /pamiec)."""
        async with self._lock:
            row = await self._fetchone("SELECT 1 FROM lore WHERE id = ?", (lore_id,))
            if row is None:
                return False
            await self._delete_lore([lore_id])
            await self._db.commit()
        return True

    async def forget_user(self, user_id: str) -> int:
        async with self._lock:
            try:
                rows = await self._fetchall("SELECT lore_id FROM lore_users WHERE user_id = ?", (user_id,))
                ids = [int(row[0]) for row in rows]
                await self._delete_lore(ids)
                # pomysly powstaja ze wspomnien i moga wymieniac te osobe
                profile = await self.get_profile(user_id)
                names = [profile.name, *profile.aliases] if profile is not None else []
                for row in await self._fetchall("SELECT id, title, body FROM ideas"):
                    text = fold(f"{row['title']} {row['body']}")
                    if any(mentions_name(text, name) for name in names):
                        await self._db.execute("DELETE FROM ideas WHERE id = ?", (row["id"],))
                for table in ("user_profiles", "pending_messages", "hits"):
                    await self._db.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
                await self._db.execute("DELETE FROM reminders WHERE ? IN (user_id, author_id)", (int(user_id),))
                await self._db.execute(
                    "DELETE FROM gif_reactions WHERE user_id = ? OR message_id IN (SELECT message_id FROM gifs WHERE user_id = ?)",
                    (int(user_id), int(user_id)),
                )
                for table in ("gifs", "gif_duels"):
                    await self._db.execute(f"DELETE FROM {table} WHERE user_id = ?", (int(user_id),))
                await self._db.commit()
            except Exception:
                await self._db.rollback()
                raise
        return len(ids)

    # --- diagnostyka ---------------------------------------------------------

    async def get_stats(self) -> dict[str, int]:
        stats: dict[str, int] = {}
        for key, table in (
            ("profiles", "user_profiles"), ("lore", "lore"), ("hits", "hits"), ("pending", "pending_messages"),
        ):
            row = await self._fetchone(f"SELECT COUNT(*) FROM {table}")
            stats[key] = int(row[0]) if row is not None else 0
        return stats

    async def health_check(self) -> dict[str, bool | str]:
        """Probny zapis i odczyt, zawsze wycofywany."""
        token = f"healthcheck:{_utc_now().isoformat()}"
        async with self._lock:
            try:
                await self._db.execute(
                    "INSERT INTO user_profiles (user_id, discord_name, general_vibe) VALUES (?, ?, ?)",
                    (token, "healthcheck", "ok"),
                )
                await self._insert_lore(token, "zart", "healthcheck zapis probny", [token], _utc_now().isoformat())
                profile_ok = await self.get_profile(token) is not None
                lore_ok = bool(await self._match_lore(token, {"healthcheck"}, 1))
            except Exception as exc:
                return {"ok": False, "error": type(exc).__name__}
            finally:
                await self._db.rollback()

        return {"ok": profile_ok and lore_ok, "profile_ok": profile_ok, "lore_ok": lore_ok}
