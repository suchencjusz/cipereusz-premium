"""Jednorazowe przypomnienia z oznaczeniem: o danej porze albo gdy na glosowym zbierze sie tylu ludzi."""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

import discord
from discord.ext import tasks

from ..memory import Reminder
from ..reminders import BadWhen, parse_when
from ..text import drop_raw_mentions, fold, truncate_words
from .common import REMINDER_MARK, ToolContext, _now, _now_local

log = logging.getLogger(__name__)

REMIND_TRIGGER = r"\b(?:przypomn|przypomin|s?ping(?:n|uj|ow)|oznacz|zawolaj|daj\w* znac|obudz)"
# pytanie o przeszlosc, a nie prosba na pozniej
_RECALL_RE = re.compile(r"\bprzypomnij\s+(?:mi\s+|nam\s+)?(?:co|kto|kogo|kiedy|ile|jak|gdzie)\b")
REMINDER_TOOLS = frozenset({"przypomnij", "lista_przypomnien"})
_CHECK_SECONDS = 15
_MAX_PER_AUTHOR = 25
_TEXT_MAX_CHARS = 300
# po takim opoznieniu (bot byl wylaczony) pisze, na kiedy to bylo
_LATE_SECONDS = 300
_LIST_MAX = 8
_ME = frozenset({"", "ja", "mnie", "mi", "siebie", "sobie", "rozmowca", "autor"})


def _people(count: int) -> str:
    few = count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14)
    return "1 osoba" if count == 1 else f"{count} {'osoby' if few else 'osób'}"


def _when(reminder: Reminder) -> str:
    if reminder.people is not None:
        return f"gdy na głosowym będzie co najmniej {_people(reminder.people)}"
    return f"<t:{int(reminder.due_at)}:f> (<t:{int(reminder.due_at)}:R>)"


class RemindersMixin:
    async def _add_reminder(
        self, guild_id: int, channel_id: int, author_id: int, user_id: int, when: str, text: str
    ) -> Reminder:
        """BadWhen, gdy nie da sie zapisac; jego tresc jest dla rozmowcy."""
        parsed = parse_when(when, _now_local())
        if sum(old.author_id == author_id for old in await self.memory.get_reminders(guild_id)) >= _MAX_PER_AUTHOR:
            raise BadWhen(f"masz już {_MAX_PER_AUTHOR} przypomnień, najpierw jakieś skasuj")
        return await self.memory.add_reminder(
            guild_id, channel_id, author_id, user_id,
            truncate_words(drop_raw_mentions(text), _TEXT_MAX_CHARS),
            parsed.at.timestamp() if parsed.at is not None else None, parsed.people,
        )

    async def _known_names(self, guild_id: int) -> dict[int, str]:
        names = await self.archive.author_names(guild_id) if self.archive.is_open else {}
        return names | {int(uid): name for uid, name in self.recent_participants[guild_id]}

    async def _own_reminders(self, context: ToolContext, delete_id: int | None) -> str:
        """Lista przypomnien od rozmowcy i dla niego albo kasowanie jednego z nich."""
        own = [
            reminder for reminder in await self.memory.get_reminders(context.guild_id)
            if context.target_user_id in (reminder.author_id, reminder.user_id)
            and self._can_show_from(reminder.channel_id, context.channel)
        ]
        if delete_id is not None:
            if all(reminder.id != delete_id for reminder in own):
                return f"nic nie skasowane, rozmowca nie ma tu przypomnienia nr {delete_id}"
            await self.memory.delete_reminder(delete_id)
            # lista sprzed kasowania bylaby juz nieprawdziwa
            context.reminder_lines = [line for line in context.reminder_lines if line.startswith("skasowane")]
            context.reminder_lines.append(f"skasowane przypomnienie nr {delete_id}")
            return "ok, skasowane, teraz napisz krotki tekst"
        if not own:
            context.reminder_lines = ["nie masz tu żadnych przypomnień"]
            return "rozmowca nie ma tu zadnych przypomnien"
        names = await self._known_names(context.guild_id)
        lines = []
        for reminder in own[:_LIST_MAX]:
            mine = reminder.user_id == context.target_user_id
            who = "ty" if mine else discord.utils.escape_markdown(names.get(reminder.user_id, "ktoś"))
            about = discord.utils.escape_mentions(truncate_words(reminder.text, 60))
            lines.append(f"nr {reminder.id}: {who}, {_when(reminder)}{f', {about}' if about else ''}")
        if len(own) > _LIST_MAX:
            lines.append(f"i jeszcze {len(own) - _LIST_MAX}")
        context.reminder_lines = lines
        return "lista doklei sie sama, nie przepisuj jej, napisz jedno krotkie zdanie. " + " | ".join(lines)

    async def _reminder_from_chat(self, context: ToolContext, who: str, when: str, text: str) -> str:
        """Dla narzedzia modelu. Potwierdzenie z data dokleja kod, zeby bylo prawdziwe."""
        user_id, name = context.target_user_id, ""
        if fold(who).strip(" @") not in _ME:
            names = await self._known_names(context.guild_id)
            own_id = self.user.id if self.user is not None else 0
            mentioned = {uid: nick for uid, nick in context.mentioned.items() if uid != own_id}
            names |= mentioned
            names.pop(own_id, None)
            # oznaczeni w tej wiadomosci maja pierwszenstwo przed kims o podobnym nicku
            found = await self._find_authors(mentioned, who) or await self._find_authors(names, who)
            if not found:
                return f"nic nie zapisane: nie wiem, kto to {who}, niech rozmowca go oznaczy"
            if len(found) > 1:
                return f"nic nie zapisane, zapytaj ktora osoba: {', '.join(names[uid] for uid in found)}"
            user_id = next(iter(found))
            name = discord.utils.escape_markdown(names[user_id])
        if user_id in context.reminders:
            return "to juz zapisane, teraz napisz tekst"
        try:
            reminder = await self._add_reminder(
                context.guild_id, context.channel_id, context.target_user_id, user_id, when, text
            )
        except BadWhen as exc:
            return f"nic nie zapisane: {exc}"
        # sam nick: oznaczenie juz teraz by te osobe zawolalo
        context.reminders.add(user_id)
        context.reminder_lines.append(f"{name} dostanie ping {_when(reminder)}" if name else f"dostaniesz ping {_when(reminder)}")
        return "ok, zapisane, termin doklei sie sam, teraz napisz krotki tekst bez daty"

    @staticmethod
    def _reminders_note(context: ToolContext, message_text: str) -> str:
        """Linia pod odpowiedzia: co sie zapisalo, a gdy model tylko obiecal, to ze nic."""
        if context.reminder_lines:
            return "\n".join(f"{REMINDER_MARK} {note}" for note in context.reminder_lines)
        folded = fold(message_text)
        if not re.search(REMIND_TRIGGER, folded) or _RECALL_RE.search(folded):
            return ""
        try:
            parse_when(message_text, _now_local())
        except BadWhen:
            return ""
        return f"{REMINDER_MARK} nic nie zapisałem, poproś jeszcze raz, np. przypomnij mi za 15min o praniu"

    @tasks.loop(seconds=_CHECK_SECONDS)
    async def reminders_watchdog(self) -> None:
        for guild in self.guilds:
            try:
                await self._fire_reminders(guild)
            except Exception:
                log.exception("przypomnienia: blad (gildia=%s)", guild.id)

    @reminders_watchdog.before_loop
    async def _before_reminders_watchdog(self) -> None:
        await self.wait_until_ready()

    async def _fire_reminders(self, guild: discord.Guild) -> None:
        now = _now()
        crowd: tuple[int, Any] | None = None
        for reminder in await self.memory.get_reminders(guild.id):
            place = None
            if reminder.people is not None:
                crowd = crowd or self._biggest_crowd(guild)
                if crowd[0] < reminder.people:
                    continue
                place = crowd
            elif reminder.due_at > now.timestamp():
                continue
            try:
                await self._send_reminder(reminder, now, place)
            except (discord.NotFound, discord.Forbidden):
                log.warning("przypomnienia: kanal %s niedostepny, kasuje nr %d", reminder.channel_id, reminder.id)
            except Exception:
                # np. awaria discorda: zostaje w bazie i sprobuje przy nastepnym sprawdzeniu
                log.exception("przypomnienia: nie wyslano nr %d", reminder.id)
                continue
            await self.memory.delete_reminder(reminder.id)

    def _biggest_crowd(self, guild: discord.Guild) -> tuple[int, Any]:
        """Ile ludzi siedzi na najpelniejszym kanale glosowym i ktory to; boty sie nie licza."""
        best: tuple[int, Any] = (0, None)
        for channel in guild.voice_channels:
            if channel == guild.afk_channel:
                continue
            count = sum(not getattr(guild.get_member(user_id), "bot", False) for user_id in list(channel.voice_states))
            if count > best[0]:
                best = (count, channel)
        return best

    async def _send_reminder(self, reminder: Reminder, now: datetime, place: tuple[int, Any] | None) -> None:
        channel = self.get_channel(reminder.channel_id) or await self.fetch_channel(reminder.channel_id)
        parts = [f"<@{reminder.user_id}> {REMINDER_MARK} {reminder.text or 'miałem cię zawołać'}"]
        if place is not None:
            count, voice = place
            # nazwy prywatnego kanalu nie zdradza tym, ktorzy go nie widza
            where = voice.mention if self._visible_from(voice, channel) else "głosowym"
            parts.append(f"na {where} jest już {_people(count)}")
        elif now.timestamp() - reminder.due_at > _LATE_SECONDS:
            parts.append(f"spóźnione, miało być <t:{int(reminder.due_at)}:f>")
        if reminder.author_id != reminder.user_id:
            parts.append(f"od <@{reminder.author_id}>")
        await channel.send(
            "\n".join(parts),
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=[discord.Object(reminder.user_id)]
            ),
        )
