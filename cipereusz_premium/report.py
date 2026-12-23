"""Raport z czatu jako karty discorda: ogolna, zlote mysli, osobna dla kazdej osoby i nagrody."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping, Sequence

import discord

from .text import fold, truncate_words

_SECTIONS = {
    "klimat": "mood", "tematy": "topics", "cytaty": "quotes", "osoby": "people", "nagrody": "awards",
}
_COLORS = (0xE74C3C, 0xE67E22, 0xF1C40F, 0x2ECC71, 0x1ABC9C, 0x3498DB, 0x9B59B6, 0xE91E63)
_MEDALS = ("🥇", "🥈", "🥉")
_MAX_PEOPLE = 15
_MAX_TALKERS = 10
_BAR = 10
# limity discorda: 10 kart i 6000 znakow na wiadomosc, 1024 znaki na pole
_EMBEDS_PER_MESSAGE = 10
_CHARS_PER_MESSAGE = 5800
_FIELD_MAX = 1000


@dataclass(slots=True)
class Person:
    name: str
    emoji: str
    title: str
    text: str = ""


@dataclass(slots=True)
class Report:
    mood: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    quotes: list[str] = field(default_factory=list)
    people: list[Person] = field(default_factory=list)
    awards: list[str] = field(default_factory=list)


def parse_report(text: str) -> Report | None:
    """Sekcje z odpowiedzi modelu; None, gdy nie trzymal sie formatu (wtedy raport idzie zwyklym tekstem)."""
    report = Report()
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        heading = re.sub(r"[^a-z]", "", fold(line))
        if heading in _SECTIONS and len(line) < 40:
            section = _SECTIONS[heading]
            continue
        line = re.sub(r"^(?:#+|[-*•])\s+", "", line)
        if not section or not re.search(r"\w", line):
            continue
        if section != "people":
            getattr(report, section).append(line)
        elif line.count("|") >= 2:
            # od prawej, bo kreska moze byc tez w nicku
            name, emoji, title = (part.strip(" *") for part in line.rsplit("|", 2))
            report.people.append(Person(name, emoji, title))
        elif report.people:
            person = report.people[-1]
            person.text = f"{person.text} {line}".strip()
    report.people = [person for person in report.people if person.name and person.text]
    return report if report.people or report.mood else None


def _lines(lines: Sequence[str], limit: int, separator: str = "\n") -> str:
    """Skleja cale linie, dopoki mieszcza sie w limicie."""
    kept: list[str] = []
    size = 0
    for line in lines:
        line = truncate_words(line, limit)
        size += len(line) + len(separator)
        if kept and size > limit:
            break
        kept.append(line)
    return separator.join(kept)


def _talkers(counts: Counter[str]) -> str:
    total = sum(counts.values())
    top = counts.most_common(_MAX_TALKERS)
    lines = []
    for index, (name, count) in enumerate(top):
        filled = max(1, round(_BAR * count / top[0][1]))
        medal = _MEDALS[index] if index < len(_MEDALS) else "▫️"
        lines.append(
            f"{medal} `{'█' * filled}{'░' * (_BAR - filled)}` **{discord.utils.escape_markdown(name)}** "
            f"{count} ({round(100 * count / total)}%)"
        )
    if len(counts) > len(top):
        lines.append(f"-# i jeszcze {len(counts) - len(top)} cichszych")
    return _lines(lines, _FIELD_MAX)


def _quote(line: str, names: Sequence[str]) -> str:
    # nick moze zawierac dwukropek, wiec najpierw znane osoby
    name = next((name for name in names if line.lower().startswith(f"{name.lower()}:")), None)
    author, words = (name, line[len(name) + 1 :]) if name else (line.split(":", 1) if ":" in line else ("", line))
    words = words.strip().strip("\"„”").strip()
    author = author.strip(" *")
    signature = f"\n-# — {discord.utils.escape_markdown(author)}" if author else ""
    return f"> {words}{signature}"


def _find_author(name: str, authors: Mapping[str, Any]) -> Any | None:
    wanted = re.sub(r"\W", "", fold(name))
    for nick, author in authors.items():
        if wanted and re.sub(r"\W", "", fold(nick)) == wanted:
            return author
    return None


def build_embeds(
    report: Report, *, channel_name: str, counts: Counter[str], authors: Mapping[str, Any],
    first: datetime, last: datetime,
) -> list[discord.Embed]:
    period = f"-# {discord.utils.format_dt(first, 'f')} → {discord.utils.format_dt(last, 'f')}"
    mood = _lines(report.mood, 3000)
    main = discord.Embed(
        title=truncate_words(f"📋 raport z #{channel_name}", 250),
        description=f"{period}\n\n🌡️ **klimat**\n{mood}" if mood else period,
        color=discord.Color.dark_teal(),
    )
    main.add_field(name=f"💬 kto gadał ({sum(counts.values())} wiadomości)", value=_talkers(counts), inline=False)
    if report.topics:
        topics = _lines(report.topics, _FIELD_MAX)
        main.add_field(name="🗣️ o czym gadali", value=topics, inline=False)
    embeds = [main]

    if report.quotes:
        names = sorted(authors, key=len, reverse=True)
        quotes = _lines([_quote(line, names) for line in report.quotes], 3500, "\n\n")
        embeds.append(discord.Embed(title="💎 złote myśli", description=quotes, color=discord.Color.gold()))

    for index, person in enumerate(report.people[:_MAX_PEOPLE]):
        # za dlugie "emoji" to znaczy, ze model wpisal tam slowa
        emoji = person.emoji if len(person.emoji) <= 8 and not re.search(r"[a-z]", fold(person.emoji)) else "🎭"
        embed = discord.Embed(
            description=f"{emoji} **{truncate_words(person.title, 200)}**\n{truncate_words(person.text, 1000)}",
            color=_COLORS[index % len(_COLORS)],
        )
        author = _find_author(person.name, authors)
        avatar = getattr(getattr(author, "display_avatar", None), "url", None)
        embed.set_author(name=truncate_words(person.name, 200), **({"icon_url": avatar} if avatar else {}))
        embeds.append(embed)

    if report.awards:
        embeds.append(discord.Embed(
            title="🏆 nagrody i kary", description=_lines(report.awards, 3500, "\n\n"), color=discord.Color.dark_gold()
        ))
    return embeds


def pack_embeds(embeds: Sequence[discord.Embed]) -> list[list[discord.Embed]]:
    """Dzieli karty na wiadomosci tak, zeby zmiescic sie w limitach discorda."""
    messages: list[list[discord.Embed]] = []
    size = 0
    for embed in embeds:
        if not messages or len(messages[-1]) == _EMBEDS_PER_MESSAGE or size + len(embed) > _CHARS_PER_MESSAGE:
            messages.append([])
            size = 0
        messages[-1].append(embed)
        size += len(embed)
    return messages
