"""Duch dawnego czatu: komenda /duch."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import seance
from ..archive import ArchivedMessage
from ..rhythm import WEEKDAYS
from ..text import truncate_words, worth_learning
from .common import _get_local_tz, _now_local

_SILENT = (
    f"🕯️ duchy milczą. potrzebuję co najmniej {seance.MIN_MESSAGES} wiadomości od "
    f"{seance.DAY_START_HOUR}:00 i {seance.MIN_DAYS} dawnych dni, w których o tej porze było ich tyle samo. "
    "starsze wiadomości dociąga admin przez /admin pobierz"
)


def _number(value: float) -> str:
    return f"{value:.0f}" if value >= 10 else f"{value:.1f}".replace(".", ",")


def _names(messages: list[ArchivedMessage], limit: int = 3) -> str:
    """Kto napisal najwiecej, z liczba wiadomosci."""
    names = {message.author_id: message.author for message in messages}
    top = Counter(message.author_id for message in messages).most_common(limit)
    return ", ".join(f"{discord.utils.escape_markdown(names[author])} ({count})" for author, count in top)


def _quote(found: seance.Seance) -> ArchivedMessage | None:
    """Wiadomosc, od ktorej zaczela sie najglosniejsza godzina, a jak nic w niej nie ma, to pierwsza sensowna."""
    hour = found.burst if found.burst is not None else found.loudest
    start = found.match.cut + hour * 3600
    good = [message for message in found.match.after if worth_learning(message.content)]
    return next((message for message in good if message.at >= start), good[0] if good else None)


class SeanceMixin:
    def _register_seance_commands(self) -> None:
        @self.bridge_command(name="duch")
        @commands.cooldown(1, 30, commands.BucketType.guild)
        async def duch(ctx: bridge.BridgeContext) -> None:
            """znajduje dawny dzien najbardziej podobny do dzisiejszego i mowi, co bylo potem"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._seance_reply(ctx.guild.id, ctx.channel))

    async def _hold_seance(self, guild_id: int, channel: Any, now: datetime) -> seance.Seance | None:
        messages = await self.archive.messages(guild_id, until=now.timestamp())
        # duch cytuje i podaje tematy, wiec bierze tylko kanaly, ktore widza wszyscy czytajacy odpowiedz
        visible = {
            channel_id for channel_id in {message.channel_id for message in messages}
            if self._can_show_from(channel_id, channel)
        }
        messages = [message for message in messages if message.channel_id in visible]
        with self.jobs.track("wywołuje ducha czatu"):
            return await asyncio.to_thread(seance.hold, messages, now)

    async def _seance_reply(self, guild_id: int, channel: Any) -> dict[str, Any]:
        now = _now_local()
        found = await self._hold_seance(guild_id, channel, now)
        return {"content": _SILENT} if found is None else {"embed": self._seance_embed(found, guild_id, now)}

    async def _seance_facts(self, guild_id: int, channel: Any) -> str:
        """To samo co /duch, ale zwyklym tekstem dla modelu."""
        found = await self._hold_seance(guild_id, channel, _now_local())
        if found is None:
            return _SILENT
        match = found.match
        moment = datetime.fromtimestamp(match.cut, _get_local_tz())
        lines = [
            f"dawny dzień najbardziej podobny do dzisiejszego (z {found.searched}): "
            f"{moment:%d.%m.%Y}, {WEEKDAYS[moment.weekday()]}",
            f"wiadomości do {moment:%H:%M}: dziś {len(found.today.before)}, wtedy {len(match.before)}, "
            f"wspólni ludzie: {found.shared_people}, wspólne słowa: {', '.join(found.shared_words) or 'brak'}",
        ]
        if not match.after:
            lines.append("co było potem: nic, nikt już nic nie napisał")
        else:
            hour = found.burst if found.burst is not None else found.loudest
            start = datetime.fromtimestamp(match.cut + hour * 3600, _get_local_tz())
            lines += [
                f"co było potem: {'wybuch' if found.burst is not None else 'bez wybuchu, najgłośniej'} o {start:%H:%M}: "
                f"{match.later[hour]} wiadomości w godzinę, zwykle {_number(found.norms[hour])}",
                f"najwięcej pisali potem: {_names(match.after)}".replace("\\", ""),
            ]
            if found.later_words:
                lines.append(f"nowe tematy potem: {', '.join(found.later_words)}")
            quote = _quote(found)
            if quote is not None:
                lines.append(f"{quote.author} napisał(a): {truncate_words(' '.join(quote.content.split()), 200)}")
        lines.append("to podobieństwo z obliczeń, a nie wróżba. całość jest pod komendą /duch")
        return "\n".join(lines)

    @staticmethod
    def _seance_embed(found: seance.Seance, guild_id: int, now: datetime) -> discord.Embed:
        today, match = found.today, found.match
        moment = datetime.fromtimestamp(match.cut, _get_local_tz())
        embed = discord.Embed(
            title="🕯️ duch dawnego czatu",
            description=(
                f"zgłosił się duch dnia **{moment:%d.%m.%Y}** ({WEEKDAYS[moment.weekday()]}). "
                f"z {found.searched} dawnych dni ten do godziny {moment:%H:%M} był najbardziej podobny do dzisiejszego."
            ),
            color=discord.Color.dark_purple(),
        )
        why = [
            f"wiadomości do tej pory: dziś {len(today.before)}, wtedy {len(match.before)}",
            f"wspólni ludzie: {found.shared_people} (dziś pisze {len(today.people)}, wtedy {len(match.people)})",
            f"wspólne słowa: {', '.join(found.shared_words)}" if found.shared_words else "wspólnych tematów brak",
        ]
        embed.add_field(name="dlaczego on", value="\n".join(why)[:1024], inline=False)
        embed.add_field(
            name=f"co stało się potem (następne {seance.AFTER_HOURS} h)",
            value="\n".join(SeanceMixin._seance_later(found, now))[:1024], inline=False,
        )
        quote = _quote(found)
        if quote is not None:
            text = discord.utils.escape_markdown(truncate_words(" ".join(quote.content.split()), 300))
            link = f"https://discord.com/channels/{guild_id}/{quote.channel_id}/{quote.id}"
            embed.add_field(
                name="głos zza grobu",
                value=f"„{text}”\n{discord.utils.escape_markdown(quote.author)}, [<t:{int(quote.at)}:t>]({link})"[:1024],
                inline=False,
            )
        embed.add_field(
            name="czy to wróży wybuch?",
            value=(
                f"wybuch przyszedł po {found.nearest_bursts} z {seance.NEAREST} najbardziej podobnych dni, "
                f"a po wszystkich dniach w {found.all_bursts / found.searched:.0%} przypadków"
            ),
            inline=False,
        )
        embed.set_footer(text=(
            f"podobieństwo = ruch godzina po godzinie, ludzie i słowa. wybuch = co najmniej {seance.BURST_MESSAGES} "
            f"wiadomości w godzinę i {seance.BURST_TIMES} razy więcej niż zwykle"
        ))
        return embed

    @staticmethod
    def _seance_later(found: seance.Seance, now: datetime) -> list[str]:
        match = found.match
        if not match.after:
            return ["nic. nikt już nic nie napisał"]
        hour = found.burst if found.burst is not None else found.loudest
        start = int(match.cut) + hour * 3600
        count, norm = match.later[hour], _number(found.norms[hour])
        when = f"<t:{start}:t>–<t:{start + 3600}:t>"
        # ta sama chwila przeniesiona na dzis
        same = f"dziś wypada to od <t:{int(now.timestamp()) + hour * 3600}:t>"
        lines = [
            f"💥 **wybuch**, {when}: {count} wiadomości w godzinę, zwykle {norm}. {same}"
            if found.burst is not None else
            f"bez wybuchu. najgłośniej było {when}: {count} wiadomości w godzinę, zwykle {norm}. {same}",
            f"razem wiadomości: {len(match.after)}, zwykle {_number(sum(found.norms))}",
            f"najwięcej pisali: {_names(match.after)}",
        ]
        newcomers = [message for message in match.after if message.author_id not in match.people]
        if newcomers:
            lines.append(f"dopiero wtedy odezwali się: {_names(newcomers)}")
        if found.later_words:
            lines.append(f"nowe tematy: {', '.join(found.later_words)}")
        return lines
