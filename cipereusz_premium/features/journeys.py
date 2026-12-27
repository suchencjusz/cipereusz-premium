"""Mapa wedrowek: komenda /wedrowki i to samo dla modelu w rozmowie."""

from __future__ import annotations

import asyncio
import io
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import journeys
from .common import ToolContext, _get_local_tz, _now_local

_EXPLANATION = (
    f"**przeskok**: ta sama osoba pisze na innym kanale najwyżej {journeys.GAP // 60} min po swojej poprzedniej wiadomości.\n"
    "im grubsza strzałka, tym więcej przeskoków; każdy kierunek liczę raz na wędrówkę"
)


@dataclass(slots=True)
class _Report:
    title: str
    period: str
    found: journeys.Journeys
    names: dict[int, str]
    image: bytes


class JourneysMixin:
    def _register_journeys_commands(self) -> None:
        @self.bridge_command(name="wedrowki")
        @bridge.bridge_option("osoba", discord.User, required=False, default=None, description="mapa jednej osoby")
        @bridge.bridge_option("dni", int, required=False, default=journeys.DAYS, description="ile ostatnich dni, 0 = wszystko")
        @commands.cooldown(1, 15, commands.BucketType.guild)
        async def wedrowki(ctx: bridge.BridgeContext, osoba: discord.User = None, dni: int = journeys.DAYS) -> None:
            """z ktorego kanalu na ktory przeskakujecie i o jakiej porze"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            person = (osoba.id, osoba.display_name) if osoba is not None else None
            await ctx.respond(**await self._journeys_reply(ctx.guild.id, ctx.channel, person, dni))

    async def _journeys(self, guild_id: int, channel: Any, person: tuple[int, str] | None, days: int) -> _Report | str:
        """Tylko kanaly, ktore widza wszyscy czytajacy odpowiedz; tekst, gdy przeskokow jest za malo."""
        since, period = 0.0, "całe archiwum"
        if days > 0:
            midnight = _now_local().replace(hour=0, minute=0, second=0, microsecond=0)
            since = (midnight - timedelta(days=min(days, 36500) - 1)).timestamp()
            period = f"ostatnie dni: {days}"
        places, names = {}, {}
        for channel_id in await self.archive.channels(guild_id):
            if not self._can_show_from(channel_id, channel):
                continue
            place = channel if channel_id == channel.id else channel.guild.get_channel_or_thread(channel_id)
            # tylko watek ma rodzica
            place = getattr(place, "parent", None) or place
            places[channel_id], names[place.id] = place.id, place.name
        walker = journeys.Walker(places, _get_local_tz(), person[0] if person else None)
        with self.jobs.track("rysuje mapę wędrówek"):
            async for page in self.archive.pages(guild_id, places, since=since):
                await asyncio.to_thread(walker.add, page)
            found = walker.result()
            if found.total < journeys.MIN_JUMPS:
                return (
                    f"za mało przeskoków na mapę: {found.total}, a potrzeba {journeys.MIN_JUMPS} ({period}). "
                    "liczę tylko kanały, które widzą wszyscy tutaj"
                )
            title = f"wędrówki: {person[1]}" if person else "wędrówki między kanałami"
            image = await asyncio.to_thread(journeys.render, title, found, names)
        return _Report(title, period, found, names, image)

    async def _journeys_reply(
        self, guild_id: int, channel: Any, person: tuple[int, str] | None = None, days: int = journeys.DAYS
    ) -> dict[str, Any]:
        report = await self._journeys(guild_id, channel, person, days)
        if isinstance(report, str):
            return {"content": report}
        found = report.found
        embed = discord.Embed(
            title=f"🧭 {discord.utils.escape_markdown(report.title)}"[:256], description=_EXPLANATION, color=discord.Color.dark_teal()
        )
        lines = [
            f"<#{start}> → <#{end}>: **{count}**, najczęściej {journeys.peak(found.routes[start, end])}"
            for (start, end), count in found.ranking[:journeys.TOP]
        ]
        embed.add_field(name="główne szlaki", value="\n".join(lines), inline=False)
        embed.set_image(url="attachment://wedrowki.png")
        embed.set_footer(text=f"{report.period}, przeskoki: {found.total}. liczę tylko kanały, które widzą wszyscy tutaj")
        return {"embed": embed, "file": discord.File(io.BytesIO(report.image), filename="wedrowki.png")}

    async def _journeys_facts(self, context: ToolContext, person: str, days: int) -> str:
        """To samo co /wedrowki, ale zwyklym tekstem dla modelu; rysunek dokleja sie do odpowiedzi."""
        chosen = None
        if person.strip():
            names = await self.archive.author_names(context.guild_id)
            matching = await self._find_authors(names, person)
            if len(matching) != 1:
                options = ", ".join(names[author] for author in matching)
                return f"która osoba: {options}" if matching else f"w archiwum nie ma nikogo o nicku {person}"
            author = next(iter(matching))
            chosen = (author, names[author])
        report = await self._journeys(context.guild_id, context.channel, chosen, days)
        if isinstance(report, str):
            return report
        context.meme, context.meme_picture_id = (report.image, "wedrowki.png"), 0
        found = report.found
        routes = "; ".join(
            f"#{report.names[start]} → #{report.names[end]}: {count}, najczęściej {journeys.peak(found.routes[start, end])}"
            for (start, end), count in found.ranking[:journeys.MAX_ROUTES]
        )
        return (
            f"{report.title}, {report.period}, przeskoki: {found.total}, najczęściej w godzinach {journeys.peak(found.hours)}\n"
            f"szlaki: {routes}\nok, rysunek doklei się sam"
        )
