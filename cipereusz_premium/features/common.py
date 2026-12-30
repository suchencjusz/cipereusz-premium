"""Drobiazgi wspolne dla kilku funkcji bota."""

from __future__ import annotations

import io
import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import discord
from groq import APIError

from ..gallery import Picture
from ..llm import NoModelError
from ..memes import EFFECTS, FONTS
from ..memory import LoreEntry
from ..text import split_message

if TYPE_CHECKING:
    from .character import Talk


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _get_local_tz() -> ZoneInfo:
    name = os.getenv("TZ", "Europe/Warsaw")

    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


def _now_local() -> datetime:
    return datetime.now(_get_local_tz())


def _is_image_attachment(attachment: discord.Attachment) -> bool:
    content_type = (attachment.content_type or "").lower()

    if content_type.startswith("image/"):
        return True
    filename = attachment.filename.lower()

    return filename.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"))


# ile znakow jednej wiadomosci trafia do kontekstu rozmowy
_TURN_MAX_CHARS = 250
_NO_MODEL = (APIError, NoModelError, TimeoutError)
_BUSY_REPLY = "za dużo was naraz i zabrakło mi tchu, zapytaj jeszcze raz za minutę"
_ARCHIVE_MAX_BYTES = 25 * 1024 * 1024
_FONT_LIST = ", ".join(f"{name} ({mood})" for name, (_file, mood) in FONTS.items())
_EFFECT_LIST = ", ".join(f"{name} ({look})" for name, look in EFFECTS.items())
# od tego zaczyna sie linia z potwierdzeniem, ktora dokleja kod; historia rozmowy ja pomija
REMINDER_MARK = "⏰"
# tak samo linia z linkami do znalezionych rozmow
FOUND_MARK = "🔎"
Say = Callable[[str], Awaitable[Any]]


@dataclass(slots=True)
class ToolContext:
    guild_id: int
    channel_id: int
    target_user_id: int
    # kanal, na ktory pojdzie odpowiedz: od niego zalezy, co wolno pokazac
    channel: Any = None
    ping_used: bool = False
    image_url: str = ""
    # obrazki, z ktorych model moze zrobic mema; 0 to obrazek z samej rozmowy
    pictures: dict[int, Picture] = field(default_factory=dict)
    chat_image: bytes | None = None
    chat_image_note: str = "obrazek z tej rozmowy"
    # efekt z prosby, gdy model sam zadnego nie poda
    effect: str = "brak"
    # zalacznik do odpowiedzi: mem albo obrazek z archiwum bez zmian
    meme: tuple[bytes, str] | None = None
    meme_picture_id: int = 0
    # osoby oznaczone w wiadomosci: id -> nick
    mentioned: dict[int, str] = field(default_factory=dict)
    # komu juz zapisano przypomnienie w tej odpowiedzi i linie, ktore kod dopisze pod tekstem
    reminders: set[int] = field(default_factory=set)
    reminder_lines: list[str] = field(default_factory=list)
    # linki do rozmow znalezionych przez szukanie po sensie
    found_line: str = ""
    # model podal osobe, ktorej nie da sie ustalic
    reminder_failed: bool = False
    # wiadomosc, w ktorej oznaczono bota; pusta, gdy go nie oznaczono
    message_text: str = ""


# osobny dla kazdego zadania asyncio, wiec dwie rozmowy naraz sie nie mieszaja
_tool_context: ContextVar[ToolContext | None] = ContextVar("tool_context", default=None)


@dataclass(slots=True)
class Draft:
    """Gotowa odpowiedz: tekst, oznaczenie i gif ida w jednej wiadomosci."""

    text: str
    ping_user_id: int | None = None
    image_url: str = ""
    lore: list[LoreEntry] = field(default_factory=list)
    meme: tuple[bytes, str] | None = None
    # osobna linia od kodu, nie od modelu
    note: str = ""
    # rozmowa, do ktorej liczy sie odzew na te odpowiedz
    talk: Talk | None = None

    @property
    def files(self) -> dict[str, Any]:
        """Argumenty dla send()/reply(): zalacznik z memem, jesli jest."""
        if self.meme is None:
            return {}
        data, filename = self.meme
        return {"file": discord.File(io.BytesIO(data), filename=filename)}

    @property
    def content(self) -> str:
        ping = f"<@{self.ping_user_id}>" if self.ping_user_id is not None else ""
        line = " ".join(part for part in (ping, self.text, self.image_url) if part)
        return "\n".join(part for part in (line, self.note) if part)

    async def send(self, send: Callable[..., Awaitable[Any]], lead: str = "", **kwargs: Any) -> Any:
        """Wysyla calosc przez send() albo reply(); tekst ponad limit discorda idzie w kilku wiadomosciach.

        Zwraca ostatnia z nich.
        """
        first, *rest = split_message(lead + self.content) or [""]
        message = await send(first, **kwargs, **self.files)
        for chunk in rest:
            message = await send(chunk, **kwargs)
        return message
