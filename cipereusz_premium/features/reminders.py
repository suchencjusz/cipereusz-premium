"""Jednorazowe przypomnienia z oznaczeniem: o danej porze albo gdy na glosowym zbierze sie tylu ludzi."""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

import discord
from discord.ext import bridge, tasks

from ..memory import Reminder
from ..reminders import EXAMPLES, BadWhen, parse_when
from ..text import drop_raw_mentions, fold, truncate_words
from .common import REMINDER_MARK, ToolContext, _now, _now_local

log = logging.getLogger(__name__)

REMIND_TRIGGER = r"\b(?:przypomn|przypomin|s?ping(?:n|uj|ow)|oznacz|zawolaj|daj\w* znac|obudz)"
# pytanie o przeszlosc, a nie prosba na pozniej
_RECALL_RE = re.compile(r"\bprzypomnij\s+(?:mi\s+|nam\s+)?(?:co|kto|kogo|kiedy|ile|jak|gdzie)\b")
_CHECK_SECONDS = 15
_MAX_PER_AUTHOR = 25
_TEXT_MAX_CHARS = 300
# po takim opoznieniu (bot byl wylaczony) pisze, na kiedy to bylo
_LATE_SECONDS = 300
_ME = frozenset({"", "ja", "mnie", "mi", "siebie", "sobie", "rozmowca", "autor"})


def _people(count: int) -> str:
    few = count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14)
    return "1 osoba" if count == 1 else f"{count} {'osoby' if few else 'osób'}"


def _when(reminder: Reminder) -> str:
    if reminder.people is not None:
        return f"gdy na głosowym będzie co najmniej {_people(reminder.people)}"
    return f"<t:{int(reminder.due_at)}:f> (<t:{int(reminder.due_at)}:R>)"


class RemindersMixin:
    def _register_reminders_commands(self) -> None:
        @self.bridge_command(name="przypomnij")
        @bridge.bridge_option("kiedy", str, description=EXAMPLES)
        @bridge.bridge_option("co", str, required=False, default="", description="o czym przypomnieć")
        @bridge.bridge_option("kogo", discord.User, required=False, default=None, description="kogo oznaczyć (domyślnie ciebie)")
        async def przypomnij(ctx: bridge.BridgeContext, kiedy: str, co: str = "", kogo: discord.User = None) -> None:
            """oznacza kogos o danej porze albo gdy na glosowym zbierze sie tylu ludzi"""
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze", ephemeral=True)
                return
            target = kogo or ctx.author
            if target.bot:
                await ctx.respond("botom nie przypominam", ephemeral=True)
                return
            try:
                reminder = await self._add_reminder(ctx.guild.id, ctx.channel.id, ctx.author.id, target.id, kiedy, co)
            except BadWhen as exc:
                await ctx.respond(str(exc), ephemeral=True)
                return
            about = f": {reminder.text}" if reminder.text else ""
            await ctx.respond(
                f"{REMINDER_MARK} {target.mention} dostanie ping {_when(reminder)}{about}", allowed_mentions=discord.AllowedMentions.none()
            )

        @self.bridge_command(name="przypomnienia")
        @bridge.bridge_option("usun", int, required=False, default=None, description="numer przypomnienia do skasowania")
        async def przypomnienia(ctx: bridge.BridgeContext, usun: int = None) -> None:
            """lista przypomnien od ciebie i dla ciebie, tu tez je kasujesz"""
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze", ephemeral=True)
                return
            if await self._needs_slash(ctx, "przypomnienia"):
                return
            own = [
                reminder for reminder in await self.memory.get_reminders(ctx.guild.id)
                if ctx.author.id in (reminder.author_id, reminder.user_id)
            ]
            if usun is not None:
                found = any(reminder.id == usun for reminder in own)
                if found:
                    await self.memory.delete_reminder(usun)
                await ctx.respond("skasowane" if found else "nie masz takiego przypomnienia", ephemeral=True)
                return
            lines = [
                f"**{reminder.id}.** <@{reminder.user_id}> {_when(reminder)} {truncate_words(reminder.text, 60)}".strip()
                for reminder in own
            ]
            # opis embeda miesci 4096 znakow
            shown = lines[:25]
            embed = discord.Embed(title="⏰ przypomnienia", description="\n".join(shown) or "pusto", color=discord.Color.dark_teal())
            if lines:
                more = f"i jeszcze {len(lines) - len(shown)}. " if len(lines) > len(shown) else ""
                embed.set_footer(text=f"{more}kasujesz przez /przypomnienia usun:<numer>")
            await ctx.respond(embed=embed, ephemeral=True)

    async def _add_reminder(
        self, guild_id: int, channel_id: int, author_id: int, user_id: int, when: str, text: str
    ) -> Reminder:
        """BadWhen, gdy nie da sie zapisac; jego tresc jest dla rozmowcy."""
        parsed = parse_when(when, _now_local())
        if sum(old.author_id == author_id for old in await self.memory.get_reminders(guild_id)) >= _MAX_PER_AUTHOR:
            raise BadWhen(f"masz już {_MAX_PER_AUTHOR} przypomnień, skasuj coś w /przypomnienia")
        return await self.memory.add_reminder(
            guild_id, channel_id, author_id, user_id,
            truncate_words(drop_raw_mentions(text), _TEXT_MAX_CHARS),
            parsed.at.timestamp() if parsed.at is not None else None, parsed.people,
        )

    async def _reminder_from_chat(self, context: ToolContext, who: str, when: str, text: str) -> str:
        """Dla narzedzia modelu. Potwierdzenie z data dokleja kod, zeby bylo prawdziwe."""
        user_id, name = context.target_user_id, ""
        if fold(who).strip(" @") not in _ME:
            names = await self.archive.author_names(context.guild_id) if self.archive.is_open else {}
            names |= {int(uid): name for uid, name in self.recent_participants[context.guild_id]}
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
        context.reminders[user_id] = f"{name} dostanie ping {_when(reminder)}" if name else f"dostaniesz ping {_when(reminder)}"
        return "ok, zapisane, termin doklei sie sam, teraz napisz krotki tekst bez daty"

    @staticmethod
    def _reminders_note(context: ToolContext, message_text: str) -> str:
        """Linia pod odpowiedzia: co sie zapisalo, a gdy model tylko obiecal, to ze nic."""
        if context.reminders:
            return "\n".join(f"{REMINDER_MARK} {note}" for note in context.reminders.values())
        folded = fold(message_text)
        if not re.search(REMIND_TRIGGER, folded) or _RECALL_RE.search(folded):
            return ""
        try:
            parse_when(message_text, _now_local())
        except BadWhen:
            return ""
        return f"{REMINDER_MARK} nic nie zapisałem, najpewniej zadziała /przypomnij"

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
