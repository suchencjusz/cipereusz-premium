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

# razem z czestymi literowkami: przypomij, przypmnij, pszypomnij
_REMIND_WORD = r"(?:prz?|psz|pz)y?po?m[nij]"
REMIND_TRIGGER = (
    rf"\b(?:{_REMIND_WORD}|(?:s|za)?ping(?:n|uj|ow)|oznacz|(?:za)?wolaj|krzykn|szturchn|(?:o|z)?budz|daj\w*(?=.*\bznac\b))"
)
_TARGET_RE = re.compile(rf"{REMIND_TRIGGER}\w*\s+(?:znac\s+)?(\S+(?:\s+\S+)?)")
# pytanie o przeszlosc, a nie prosba na pozniej
_RECALL_RE = re.compile(rf"\b{_REMIND_WORD}\w*\s+(?:mi\s+|nam\s+)?(?:co|kto|kogo|kiedy|ile|jak|gdzie)\b")
REMINDER_TOOLS = frozenset({"przypomnij", "lista_przypomnien"})
_NOUN = rf"\b{_REMIND_WORD}\w*ien\w*"
_DELETE_RE = re.compile(rf"\b(?:s?kasuj|usun|anuluj|wywal|odwolaj)\w*\b.*{_NOUN}(?:\s+(?:nr|numer))?\s*#?(\d+)?")
_LIST_RE = re.compile(rf"\b(?:jakie|pokaz|lista|liste|moje|mam)\b.*{_NOUN}")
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
            truncate_words(" ".join(drop_raw_mentions(text).split()), _TEXT_MAX_CHARS),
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
            context.reminder_failed = len(found) != 1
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
            # model przekrecil termin, ale w samej wiadomosci moze byc zrozumialy
            if when != self._request_first(context.message_text) and self._asks_to_remind(context.message_text):
                return await self._reminder_from_chat(context, who, self._request_first(context.message_text), text)
            return f"nic nie zapisane: {exc}"
        # sam nick: oznaczenie juz teraz by te osobe zawolalo
        context.reminders.add(user_id)
        context.reminder_failed = False
        context.reminder_lines.append(f"{name} dostanie ping {_when(reminder)}" if name else f"dostaniesz ping {_when(reminder)}")
        return "ok, zapisane, termin doklei sie sam, teraz napisz krotki tekst bez daty"

    @staticmethod
    def _request_first(text: str) -> str:
        """Prosba przed reszta: w "jutro o 18 bilard, przypomnij mi o 17:30" liczy sie 17:30, ale jutro."""
        folded = fold(text)
        match = re.search(REMIND_TRIGGER, folded)
        return text if match is None else f"{folded[match.start():]} {folded[:match.start()]}"

    def _has_term(self, text: str) -> bool:
        try:
            parse_when(self._request_first(text), _now_local())
        except BadWhen:
            return False
        return True

    def _asks_to_remind(self, text: str) -> bool:
        """Prosba na pozniej z terminem, ktory kod sam rozumie."""
        folded = fold(text)
        return bool(re.search(REMIND_TRIGGER, folded)) and not _RECALL_RE.search(folded) and self._has_term(text)

    async def _reminders_note(self, context: ToolContext) -> str:
        """Linie pod odpowiedzia. Gdy model nie uzyl narzedzia, prosbe zapisuje tu sam kod."""
        text = context.message_text
        folded = fold(text)
        delete = _DELETE_RE.search(folded)
        if context.reminder_lines:
            pass
        elif delete is not None:
            await self._own_reminders(context, int(delete[1]) if delete[1] else None)
            if not delete[1] or not context.reminder_lines:
                await self._own_reminders(context, None)
                context.reminder_lines.append("kasuję po numerze, np. skasuj przypomnienie 1")
        elif _LIST_RE.search(folded):
            await self._own_reminders(context, None)
        elif self._asks_to_remind(text):
            problem = "nie wiem, kogo oznaczyć, oznacz tę osobę w wiadomości"
            if not context.reminder_failed:
                own_name = f"@{self.user.display_name}" if self.user is not None else ""
                about = " ".join(text.replace(own_name, "").split())
                result = await self._reminder_from_chat(
                    context, await self._reminder_target(context), self._request_first(text), about
                )
                problem = result.removeprefix("nic nie zapisane: ")
            if not context.reminder_lines:
                return f"{REMINDER_MARK} nic nie zapisałem: {problem}"
        return "\n".join(f"{REMINDER_MARK} {line}" for line in context.reminder_lines)

    async def _reminder_target(self, context: ToolContext) -> str:
        """Nick stojacy zaraz po prosbie ("spinguj @Ala"); nikt znany to sam rozmowca."""
        match = _TARGET_RE.search(fold(context.message_text))
        if match is None:
            return ""
        rest = match[1].lstrip("@")
        own_id = self.user.id if self.user is not None else 0
        for user_id, name in context.mentioned.items():
            if user_id != own_id and fold(name).split()[:1] == rest.split()[:1]:
                return name
        word = rest.split()[0]
        if len(word) < 3 or word in _ME:
            return ""
        names = await self._known_names(context.guild_id)
        names.pop(own_id, None)
        found = await self._find_authors(names, word)
        return names[next(iter(found))] if len(found) == 1 else ""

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
