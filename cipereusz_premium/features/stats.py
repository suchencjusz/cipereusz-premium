"""Statystyki czatu z archiwum dla rozmowy: kto ile pisze, o ktorej i jak czesto pada slowo."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Iterable

from ..archive import ArchivedMessage
from ..text import fold, mentions_name
from ..words import tokens
from .common import _get_local_tz, _now_local

_TOP_PEOPLE = 10
_TOP_HOURS = 5
# tyle najnowszych wiadomosci czytamy, szukajac slowa, zeby nie zapchac pamieci
_WORD_LIMIT = 200_000


def _day(at: float) -> str:
    return f"{datetime.fromtimestamp(at, _get_local_tz()):%d.%m.%Y}"


def _is_form(word: str, base: str) -> bool:
    """Slowo albo jego odmiana; krotkie slowa tylko dokladnie, bo "kot" to nie "kotlet"."""
    return word == base or (len(base) >= 5 and word.startswith(base[:-1]) and len(word) <= len(base) + 3)


def _count_word(messages: Iterable[ArchivedMessage], base: str) -> tuple[Counter[str], Counter[int], ArchivedMessage | None]:
    """Ile razy padla kazda forma, kto ile razy jej uzyl i ostatnia wiadomosc z tym slowem."""
    forms: Counter[str] = Counter()
    people: Counter[int] = Counter()
    last = None
    for message in messages:
        found = [word for word in tokens(message.content) if _is_form(word, base)]
        if found:
            forms.update(found)
            people[message.author_id] += len(found)
            last = message
    return forms, people, last


class StatsMixin:
    async def _chat_stats(
        self, guild_id: int, channel: Any, what: str, *, word: str = "", person: str = "", days: int = 0
    ) -> str:
        """Tylko kanaly, ktore widza wszyscy czytajacy odpowiedz."""
        since = 0.0
        if days > 0:
            midnight = _now_local().replace(hour=0, minute=0, second=0, microsecond=0)
            since = (midnight - timedelta(days=min(days, 36500) - 1)).timestamp()
        visible = {
            channel_id for channel_id in await self.archive.channels(guild_id) if self._can_show_from(channel_id, channel)
        }
        rows = await self.archive.hourly(guild_id, visible, since)
        if not rows:
            return "w archiwum jest pusto za ten czas"
        # nick z ostatniej wiadomosci, bo ludzie je zmieniaja
        names = {author: name for author, name, _hour, _count, _at in sorted(rows, key=lambda row: row[4])}
        chosen = await self._find_authors(names, person) if person.strip() else set(names)
        if not chosen:
            return f"w archiwum nie ma nikogo o nicku {person}"
        if person.strip() and len(chosen) > 1:
            return f"ktora osoba: {', '.join(names[author] for author in chosen)}"
        start = max(since, min(row[2] for row in rows) * 3600)
        header = f"od {_day(start)}, tylko kanały widoczne dla wszystkich tutaj"

        if what == "slowo":
            return f"{header}. {await self._word_stats(guild_id, visible, since, word, names, chosen, bool(person.strip()))}"
        if what == "godziny":
            who = names[next(iter(chosen))] if person.strip() else "wszyscy"
            return f"{header}. {self._hour_stats([row for row in rows if row[0] in chosen], who)}"

        counts: Counter[int] = Counter()
        for author, _name, _hour, count, _at in rows:
            counts[author] += count
        total, ranking = counts.total(), counts.most_common()
        if person.strip():
            author = next(iter(chosen))
            place = 1 + sum(count > counts[author] for count in counts.values())
            return (
                f"{header}. {names[author]}: {counts[author]} z {total} wiadomości ({counts[author] / total:.0%}), "
                f"miejsce {place} z {len(ranking)}"
            )
        top = ", ".join(
            f"{place}. {names[author]}: {count} ({count / total:.0%})"
            for place, (author, count) in enumerate(ranking[:_TOP_PEOPLE], 1)
        )
        return f"{header}. wiadomości: {total}, osób: {len(ranking)}. najwięcej piszą: {top}"

    async def _find_authors(self, names: dict[int, str], person: str) -> set[int]:
        """Osoby z archiwum o tym nicku albo ksywce znanej z pamieci."""
        wanted = person.strip().lstrip("@")
        exact = {author for author, name in names.items() if fold(name) == fold(wanted)}
        # przy odmianie koncowka nicku sie nie liczy, wiec "ala3" pasowaloby do "ala1"
        if exact or any(char.isdigit() for char in wanted):
            return exact
        known = {int(user_id) for user_id in await self.memory.find_people(wanted)} & names.keys()
        return known or {author for author, name in names.items() if mentions_name(fold(wanted), name)}

    @staticmethod
    def _hour_stats(rows: list[tuple[int, str, int, int, float]], who: str) -> str:
        hours: Counter[int] = Counter()
        for _author, _name, hour, count, _at in rows:
            hours[datetime.fromtimestamp(hour * 3600, _get_local_tz()).hour] += count
        total = hours.total()
        top = ", ".join(
            f"{hour}:00-{(hour + 1) % 24}:00 ({count}, {count / total:.0%})" for hour, count in hours.most_common(_TOP_HOURS)
        )
        return f"{who}, wiadomości: {total}, najwięcej: {top}"

    async def _word_stats(
        self, guild_id: int, visible: set[int], since: float, word: str, names: dict[int, str], chosen: set[int], one: bool
    ) -> str:
        wanted = tokens(word)
        if len(wanted) != 1:
            return "podaj jedno słowo z liter"
        base = wanted[0]
        read = await self.archive.messages(guild_id, since, limit=_WORD_LIMIT)
        messages = [message for message in read if message.channel_id in visible and message.author_id in chosen]
        note = f"policzone tylko z {_WORD_LIMIT} najnowszych wiadomości, " if len(read) == _WORD_LIMIT else ""
        with self.jobs.track("liczy słowo w archiwum"):
            forms, people, last = await asyncio.to_thread(_count_word, messages, base)
        who = f"{names[next(iter(chosen))]}: " if one else ""
        if last is None:
            return f"{who}„{word}” nie padło ani razu, {note}przejrzane wiadomości: {len(messages)}"
        text = f"{who}„{word}” dokładnie w tej formie: {forms[base]} razy, z odmianą: {forms.total()}"
        other = [f"{form} ({count})" for form, count in forms.most_common(6) if form != base]
        if other:
            text += f". inne formy: {', '.join(other)}"
        if not one:
            text += f". najczęściej: {', '.join(f'{names[author]} ({count})' for author, count in people.most_common(3))}"
        return f"{text}. ostatnio {_day(last.at)}, {names[last.author_id]}. {note}przejrzane wiadomości: {len(messages)}"
