"""Anomalia pikselowa: najbardziej odstajacy obrazek tygodnia w komunikacie jak z CERN-u."""

from __future__ import annotations

import asyncio
import io
import logging
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import anomaly
from ..gallery import Picture
from ..memes import thumbnail
from ..seismo import number

log = logging.getLogger(__name__)


class AnomalyMixin:
    def _register_anomaly_commands(self) -> None:
        @self.bridge_command(name="anomalia")
        @commands.cooldown(1, 30, commands.BucketType.guild)
        async def anomalia(ctx: bridge.BridgeContext) -> None:
            """obrazek, ktory w tym tygodniu najbardziej odstaje wygladem od reszty"""
            if ctx.guild is None or not self.gallery.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum obrazkow", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._anomaly_reply(ctx.channel))

    async def _anomaly_looks(self, guild_id: int, pictures: list[Picture]) -> dict[int, anomaly.Look | None]:
        """Pomiary obrazkow z tygodnia; kazdy plik czytany raz, None to plik nie do odczytania."""
        known = self._looks.get(guild_id, {})
        looks: dict[int, anomaly.Look | None] = {}
        for picture in pictures:
            if picture.id not in known:
                try:
                    known[picture.id] = await asyncio.to_thread(lambda path=picture.path: anomaly.measure(path.read_bytes()))
                except Exception:
                    log.warning("anomalia: nie da sie odczytac %s", picture.path, exc_info=True)
                    known[picture.id] = None
            looks[picture.id] = known[picture.id]
        self._looks[guild_id] = looks
        return looks

    async def _anomaly_reply(self, channel: Any) -> dict[str, Any]:
        guild_id = channel.guild.id
        pictures = await self.gallery.recent(guild_id, anomaly.DAYS)
        looks = await self._anomaly_looks(guild_id, pictures)
        # uprawnienia sa wspolne dla kanalu, wiec sprawdzane raz, a nie przy kazdym obrazku
        allowed: dict[tuple[int, bool], bool] = {}
        for picture in pictures:
            place = (picture.channel_id, picture.nsfw)
            if place not in allowed:
                allowed[place] = self._can_show(picture, channel)
        shown = {
            picture.id: picture for picture in pictures
            if looks[picture.id] is not None and allowed[picture.channel_id, picture.nsfw]
        }
        found = anomaly.find({key: looks[key] for key in shown})
        if found is None:
            return {"content": (
                f"za mało obrazków do badań: z ostatnich {anomaly.DAYS} dni mogę tu pokazać {len(shown)}, "
                f"a potrzebuję co najmniej {anomaly.MIN_IMAGES}, i to nie jednakowych"
            )}
        picture, look = shown[found.id], looks[found.id]
        image = await asyncio.to_thread(lambda: thumbnail(picture.path.read_bytes()))
        embed = discord.Embed(
            title="☢️ BADANIE ZAKOŃCZONE",
            description=(
                f"Przebadane obrazki: {len(shown)}, z ostatnich {anomaly.DAYS} dni. Na kanale <#{picture.channel_id}> "
                f"wykryto obiekt o **{number(found.sigma)}σ {found.word}** od średniej serwera."
            ),
            color=discord.Color.from_rgb(*(round(value) for value in look[:3])),
        )
        embed.add_field(name="werdykt", value=anomaly.verdict(found.sigma), inline=False)
        embed.add_field(
            name="pomiar",
            value=f"{found.feature}: {number(found.value)}, średnia {number(found.mean)} ± {number(found.spread)}",
            inline=False,
        )
        embed.add_field(name="próbkę dostarczył(a)", value=discord.utils.escape_markdown(picture.username), inline=False)
        embed.set_image(url="attachment://anomalia.jpg")
        embed.set_footer(text="σ = typowe odchylenie od średniej: 3σ to poszlaka, 5σ odkrycie. kolor paska = średni kolor obrazka")
        return {"embed": embed, "file": discord.File(io.BytesIO(image), filename="anomalia.jpg")}
