"""Epidemia slowa: komenda /epidemia i to samo dla modelu w rozmowie."""

from __future__ import annotations

import asyncio
import io
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import epidemic
from ..text import truncate_words
from ..words import tokens
from .common import ToolContext, _get_local_tz

_EXPLANATION = (
    "kto pierwszy użył słowa i jak szło dalej, policzone z prawdziwych wiadomości.\n"
    "**duża kropka**: pierwszy raz, **małe**: kolejne użycia\n"
    "**„5 min po: X”**: X użył(a) słowa na tym kanale 5 minut wcześniej, więc mógł(a) zarazić, ale to nie dowód"
)
# slowo z pierwszych dni archiwum moglo krazyc juz wczesniej
_EDGE_SECONDS = 7 * 86400


@dataclass(slots=True)
class _Report:
    word: str
    found: epidemic.Epidemic
    names: dict[int, str]
    channel_names: dict[int, str]
    # ile osob w ogole pisalo na tych kanalach i od kiedy jest archiwum
    writers: int
    since: float
    image: bytes

    @property
    def at_edge(self) -> bool:
        return self.found.zero.at - self.since < _EDGE_SECONDS

    @property
    def over(self) -> bool:
        return time.time() - self.found.last.at > epidemic.QUIET_DAYS * 86400


class EpidemicMixin:
    def _register_epidemic_commands(self) -> None:
        @self.bridge_command(name="epidemia")
        @bridge.bridge_option("slowo", str, description="jedno slowo")
        @commands.cooldown(1, 15, commands.BucketType.guild)
        async def epidemia(ctx: bridge.BridgeContext, slowo: str) -> None:
            """kto pierwszy uzyl slowa i jak przeszlo na kolejne osoby i kanaly"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._epidemic_reply(ctx.guild.id, ctx.channel, slowo))

    async def _epidemic(self, guild_id: int, channel: Any, word: str) -> _Report | str:
        """Tylko kanaly, ktore widza wszyscy czytajacy odpowiedz; tekst, gdy nie ma czego pokazac."""
        wanted = tokens(word)
        if len(wanted) != 1:
            return "podaj jedno słowo z liter"
        visible = {
            channel_id for channel_id in await self.archive.channels(guild_id) if self._can_show_from(channel_id, channel)
        }
        hits, writers, since = [], set(), None
        with self.jobs.track("śledzi epidemię słowa"):
            async for page in self.archive.pages(guild_id, visible):
                since = page[0].at if since is None else since
                writers.update(message.author_id for message in page)
                hits += await asyncio.to_thread(epidemic.containing, page, wanted[0])
            found = epidemic.trace(hits)
            if found is None or since is None:
                return "nikt tu nie użył tego słowa, a przynajmniej nie na kanałach widocznych dla wszystkich tutaj"
            names = await self.archive.author_names(guild_id)
            channel_names = {}
            for case in found.channels:
                channel_id = case.first.channel_id
                source = channel if channel_id == channel.id else channel.guild.get_channel_or_thread(channel_id)
                channel_names[channel_id] = source.name
            image = await asyncio.to_thread(
                epidemic.render, found, wanted[0], names, channel_names, time.time(), _get_local_tz()
            )
        return _Report(wanted[0], found, names, channel_names, len(writers), since, image)

    async def _epidemic_reply(self, guild_id: int, channel: Any, word: str) -> dict[str, Any]:
        report = await self._epidemic(guild_id, channel, word)
        if isinstance(report, str):
            return {"content": report}
        found, zero = report.found, report.found.zero

        def name(author_id: int) -> str:
            return discord.utils.escape_markdown(report.names[author_id])

        quote = discord.utils.escape_markdown(truncate_words(" ".join(zero.content.split()), 300))
        link = f"https://discord.com/channels/{guild_id}/{zero.channel_id}/{zero.id}"
        first = f"**{name(zero.author_id)}** na <#{zero.channel_id}>, [<t:{int(zero.at)}:f>]({link})\n„{quote}”"
        if report.at_edge:
            first += "\n-# to sam początek archiwum, więc słowo mogło krążyć już wcześniej"
        reach = (
            f"osoby: {len(found.people)} z {report.writers}, kanały: {len(found.channels)}, "
            f"wiadomości z tym słowem: {found.messages}"
        )
        if len(found.people) > 1:
            reach += f"\npołowa zarażonych miała je już po: {epidemic.duration(found.half_seconds)}"
        state = "wygasła, ostatni raz" if report.over else "trwa, ostatnio"
        embed = discord.Embed(title=f"🦠 epidemia słowa „{report.word}”", description=_EXPLANATION, color=discord.Color.dark_teal())
        embed.add_field(name="pacjent zero", value=first[:1024], inline=False)
        embed.add_field(name="zasięg", value=reach, inline=False)
        embed.add_field(name="stan", value=f"{state} <t:{int(found.last.at)}:R>, {name(found.last.author_id)}", inline=False)
        embed.set_image(url="attachment://epidemia.png")
        embed.set_footer(text="liczę też odmiany słowa i tylko kanały, które widzą wszyscy tutaj")
        return {"embed": embed, "file": discord.File(io.BytesIO(report.image), filename="epidemia.png")}

    async def _epidemic_facts(self, context: ToolContext, word: str) -> str:
        """To samo co /epidemia, ale zwyklym tekstem dla modelu; wykres dokleja sie do odpowiedzi."""
        report = await self._epidemic(context.guild_id, context.channel, word)
        if isinstance(report, str):
            return report
        context.meme, context.meme_picture_id = (report.image, "epidemia.png"), 0
        found, zero = report.found, report.found.zero

        def day(at: float) -> str:
            return f"{datetime.fromtimestamp(at, _get_local_tz()):%d.%m.%Y %H:%M}"

        lines = [
            f"„{report.word}” pierwszy raz: {report.names[zero.author_id]}, {day(zero.at)}, "
            f"#{report.channel_names[zero.channel_id]}: {truncate_words(' '.join(zero.content.split()), 200)}",
        ]
        if report.at_edge:
            lines.append("to sam początek archiwum, więc słowo mogło krążyć już wcześniej")
        if len(found.people) > 1:
            following = ", ".join(f"{report.names[case.first.author_id]} ({day(case.first.at)})" for case in found.people[1:6])
            lines.append(f"następni: {following}")
        else:
            lines.append("nikt inny tego nie podłapał")
        if len(found.channels) > 1:
            following = ", ".join(
                f"#{report.channel_names[case.first.channel_id]} ({report.names[case.first.author_id]})"
                for case in found.channels[1:6]
            )
            lines.append(f"kolejne kanały i kto pierwszy użył na nich słowa: {following}")
        lines += [
            f"razem osób: {len(found.people)} z {report.writers}, kanałów: {len(found.channels)}, wiadomości: {found.messages}",
            f"ostatnio: {day(found.last.at)}, {report.names[found.last.author_id]}",
            "ok, wykres doklei się sam",
        ]
        return "\n".join(lines)
