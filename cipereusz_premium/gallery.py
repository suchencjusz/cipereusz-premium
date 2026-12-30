"""Archiwum obrazkow z serwera: pliki na dysku, a w bazie kto je wyslal i co na nich jest."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from .memes import check_image
from .memory import MemoryStore
from .text import content_words, count_shared, fold, mentions_name

log = logging.getLogger(__name__)

# nieudany opis (np. wyczerpany limit) wraca po kilku godzinach, a po wielu probach raz na dobe
_MANY_TRIES = 30
_RETRY_HOURS = 2
_RARE_RETRY_HOURS = 24
# ten sam obrazek nie wraca w memie przez tyle dni
_REST_DAYS = 7
# z ilu najnowszych obrazkow serwera wybiera
_SEARCH_LIMIT = 3000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(slots=True)
class Picture:
    id: int
    channel_id: int
    user_id: str
    username: str
    caption: str
    description: str
    path: Path
    nsfw: bool
    people: set[str]

    @property
    def about(self) -> str:
        parts = [self.description or "bez opisu", f"wysłał(a): {self.username}"]
        if self.caption:
            parts.append(f"podpis: {self.caption}")
        return ", ".join(parts)


class Gallery:
    """Korzysta z polaczenia i blokady MemoryStore, zeby nie otwierac drugiej bazy."""

    def __init__(self, store: MemoryStore, directory: str, max_bytes: int) -> None:
        self.store = store
        self.directory = Path(directory)
        self.max_bytes = max_bytes
        self._opened = False

    @property
    def is_open(self) -> bool:
        return self._opened and self.store.is_open

    async def open(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        async with self.store._lock:
            await self.store._db.execute(
                """
                CREATE TABLE IF NOT EXISTS images (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id TEXT NOT NULL,
                    channel_id INTEGER NOT NULL,
                    user_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    people TEXT NOT NULL,
                    caption TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    file TEXT NOT NULL,
                    sha TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    nsfw INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    tries INTEGER NOT NULL DEFAULT 0,
                    tried_at TEXT,
                    last_used_at TEXT,
                    UNIQUE (guild_id, sha)
                )
                """
            )
            await self.store._db.commit()
        self._opened = True

    def _to_picture(self, row: Any) -> Picture:
        return Picture(
            id=int(row["id"]), channel_id=int(row["channel_id"]), user_id=str(row["user_id"]),
            username=str(row["username"]), caption=str(row["caption"]), description=str(row["description"]),
            path=self.directory / str(row["file"]), nsfw=bool(row["nsfw"]), people=set(json.loads(row["people"])),
        )

    async def add(
        self, data: bytes, *, guild_id: int, channel_id: int, user_id: int, username: str,
        caption: str = "", people: Iterable[str] = (), nsfw: bool = False, created_at: str = "",
    ) -> bool:
        """Zapisuje obrazek; False, gdy juz jest albo to nie obrazek."""
        try:
            extension, _animated = await asyncio.to_thread(check_image, data)
        except Exception as exc:  # Pillow na zepsutych plikach rzuca bardzo rozne wyjatki
            log.info("obrazki: pomijam plik od %s: %s", username, exc)
            return False

        sha = hashlib.sha256(data).hexdigest()
        file = f"{guild_id}/{sha}.{extension}"
        async with self.store._lock:
            if await self.store._fetchone("SELECT 1 FROM images WHERE guild_id = ? AND sha = ?", (str(guild_id), sha)):
                return False
            path = self.directory / file
            path.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(path.write_bytes, data)
            await self.store._db.execute(
                """
                INSERT INTO images (guild_id, channel_id, user_id, username, people, caption, file, sha, size, nsfw, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(guild_id), channel_id, str(user_id), username, json.dumps(sorted(set(people))),
                    caption, file, sha, len(data), int(nsfw), created_at or _now(),
                ),
            )
            await self._prune()
            await self.store._db.commit()
        return True

    async def _delete(self, rows: Iterable[Any]) -> int:
        """Wolane pod blokada, bez commita."""
        rows = list(rows)
        for row in rows:
            await self.store._db.execute("DELETE FROM images WHERE id = ?", (row["id"],))
            (self.directory / str(row["file"])).unlink(missing_ok=True)
        return len(rows)

    async def _prune(self) -> None:
        total = int((await self.store._fetchone("SELECT COALESCE(SUM(size), 0) FROM images"))[0])
        if total <= self.max_bytes:
            return
        doomed = []
        for row in await self.store._fetchall("SELECT id, file, size FROM images ORDER BY created_at, id"):
            if total <= self.max_bytes:
                break
            doomed.append(row)
            total -= int(row["size"])
        log.info("obrazki: brak miejsca, kasuje %d najstarszych", await self._delete(doomed))

    async def forget_user(self, user_id: str) -> int:
        """Kasuje obrazki wyslane przez te osobe i te, na ktorych zostala oznaczona."""
        async with self.store._lock:
            rows = await self.store._fetchall(
                "SELECT id, file FROM images WHERE user_id = ? OR people LIKE ?", (user_id, f'%"{user_id}"%')
            )
            removed = await self._delete(rows)
            await self.store._db.commit()
        return removed

    async def undescribed(self, per_day: int, limit: int) -> list[Picture]:
        """Najnowsze obrazki bez opisu, o ile zostal dzienny limit zapytan."""
        today = _now()[:10]
        now = datetime.now(timezone.utc)
        retry_before, rare_before = (
            (now - timedelta(hours=hours)).isoformat() for hours in (_RETRY_HOURS, _RARE_RETRY_HOURS)
        )
        used = int((await self.store._fetchone("SELECT COUNT(*) FROM images WHERE tried_at >= ?", (today,)))[0])
        limit = min(limit, per_day - used)
        if limit <= 0:
            return []
        rows = await self.store._fetchall(
            """
            SELECT * FROM images WHERE description = ''
                AND (tried_at IS NULL OR tried_at < CASE WHEN tries < ? THEN ? ELSE ? END)
            ORDER BY tries, created_at DESC LIMIT ?
            """,
            (_MANY_TRIES, retry_before, rare_before, limit),
        )
        return [self._to_picture(row) for row in rows]

    async def save_description(self, picture_id: int, description: str) -> None:
        """Pusty opis tylko odnotowuje nieudana probe."""
        async with self.store._lock:
            await self.store._db.execute(
                "UPDATE images SET description = ?, tries = tries + 1, tried_at = ? WHERE id = ?",
                (description, _now(), picture_id),
            )
            await self.store._db.commit()

    async def find(self, guild_id: int, people: Iterable[str] = (), topic: str = "", *, rested: bool = False) -> list[Picture]:
        """Obrazki od najlepiej pasujacych; rested pomija te uzyte w ostatnich dniach."""
        rested_since = (datetime.now(timezone.utc) - timedelta(days=_REST_DAYS)).isoformat()
        rows = await self.store._fetchall(
            "SELECT * FROM images WHERE guild_id = ? ORDER BY created_at DESC LIMIT ?", (str(guild_id), _SEARCH_LIMIT)
        )
        wanted, folded, words = set(people), fold(topic), content_words(topic)

        scored: list[tuple[float, Picture]] = []
        for row in rows:
            recent = bool(row["last_used_at"]) and str(row["last_used_at"]) > rested_since
            if recent and rested:
                continue
            picture = self._to_picture(row)
            # model wybiera po opisie, wiec obrazek bez opisu jest wyborem w ciemno
            score = random.random() - 2 * recent + bool(picture.description)
            if picture.people & wanted:
                score += 6
            if picture.user_id in wanted or (folded and mentions_name(folded, picture.username)):
                score += 4
            if words:
                score += 3 * count_shared(words, content_words(f"{picture.caption} {picture.description}"))
            scored.append((score, picture))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [picture for _score, picture in scored]

    async def recent(self, guild_id: int, days: int, limit: int = -1) -> list[Picture]:
        """Obrazki wyslane w ostatnich dniach, od najnowszego; limit -1 = wszystkie."""
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = await self.store._fetchall(
            "SELECT * FROM images WHERE guild_id = ? AND created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (str(guild_id), since, limit),
        )
        return [self._to_picture(row) for row in rows]

    async def by_ids(self, picture_ids: Iterable[int]) -> dict[int, Picture]:
        """Obrazki o tych numerach; skasowanych nie ma w wyniku."""
        ids = list(picture_ids)
        rows = await self.store._fetchall(f"SELECT * FROM images WHERE id IN ({','.join('?' * len(ids))})", ids)
        return {int(row["id"]): self._to_picture(row) for row in rows}

    async def mark_used(self, picture_id: int) -> None:
        async with self.store._lock:
            await self.store._db.execute("UPDATE images SET last_used_at = ? WHERE id = ?", (_now(), picture_id))
            await self.store._db.commit()

    async def count(self) -> tuple[int, int]:
        """Ile obrazkow i ile z nich ma opis."""
        row = await self.store._fetchone("SELECT COUNT(*), COALESCE(SUM(description != ''), 0) FROM images")
        return int(row[0]), int(row[1])
