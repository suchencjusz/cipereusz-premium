"""Czarna dziura: /kosmos rysuje gif, na ktorym ludzie kraza wokol kanalow."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import cosmos
from ..jobs import tracked

log = logging.getLogger(__name__)

_EXPLANATION = (
    "każdy kanał to czarna dziura: im więcej na nim wiadomości, tym jest cięższy. "
    "krążysz wokół tego, na którym piszesz najwięcej, a dalej liczy już grawitacja.\n"
    "🟢 pisze co najmniej 3 razy więcej niż wcześniej: hamuje i wpada\n"
    "🔴 pisze co najmniej 3 razy mniej: rozpędza się i odlatuje\n"
    "🔵 mniej więcej bez zmian: krąży dalej"
)


class CosmosMixin:
    def _register_cosmos_commands(self) -> None:
        @self.bridge_command(name="kosmos")
        @commands.cooldown(1, 60, commands.BucketType.guild)
        async def kosmos(ctx: bridge.BridgeContext) -> None:
            """gif: kanaly to czarne dziury, a ludzie kraza wokol nich, wpadaja albo odlatuja"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._cosmos_reply(ctx.channel))

    async def _cosmos_sky(self, channel: Any) -> tuple[cosmos.Sky | None, int]:
        """Kanaly i ludzie z ostatnich dni oraz ile to dni."""
        guild, now = channel.guild, time.time()
        _, first, _ = await self.archive.summary(guild.id)
        # w mlodym archiwum krocej, inaczej pierwsza polowa bylaby pusta i kazdy by "wpadal"
        days = min(cosmos.DAYS, round((now - first) / 86400)) if first is not None else 0
        if days < cosmos.MIN_DAYS:
            return None, days
        rows = await self.archive.traffic(guild.id, now - days * 86400, now - days * 86400 / 2)
        names = {}
        for channel_id in {row.channel_id for row in rows}:
            place = guild.get_channel_or_thread(channel_id)
            # nazwa prywatnego kanalu nie moze wyjsc tam, gdzie nie wszyscy go widza
            if place is not None and self._visible_from(place, channel):
                names[channel_id] = place.name
        return cosmos.build(rows, names), days

    @tracked("rysuje kosmos")
    async def _cosmos_reply(self, channel: Any) -> dict[str, Any]:
        sky, days = await self._cosmos_sky(channel)
        if sky is None:
            return {"content": (
                f"za mało historii: potrzebuję co najmniej {cosmos.MIN_DAYS} dni archiwum, w których ktoś tu pisał. "
                "starsze wiadomości dociąga admin przez /admin pobierz"
            )}
        # osobny proces nie jest potrzebny: watek oddaje bota co chwile, a gif powstaje kilka sekund
        image = await asyncio.to_thread(cosmos.render, sky)
        embed = discord.Embed(title="🕳️ kosmos serwera", description=_EXPLANATION, color=discord.Color.dark_teal())
        for title, fate in (("🟢 wpadają", cosmos.FALLS), ("🔴 odlatują", cosmos.LEAVES)):
            lines = [
                f"**{discord.utils.escape_markdown(person.name)}** "
                + (f"do <#{sky.channels[person.home].id}>" if fate == cosmos.FALLS else f"z <#{sky.channels[person.home].id}>")
                + f", wiadomości: {person.older} → {person.recent}"
                for person in sky.people if person.fate == fate
            ]
            embed.add_field(name=title, value="\n".join(lines[:10]) or "nikt", inline=False)
        embed.set_image(url="attachment://kosmos.gif")
        embed.set_footer(text=f"ostatnie {days} dni, druga połowa porównana z pierwszą; liczą się kanały, które widać stąd")
        return {"embed": embed, "file": discord.File(io.BytesIO(image), filename="kosmos.gif")}
