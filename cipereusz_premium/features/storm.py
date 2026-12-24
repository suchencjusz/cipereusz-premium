"""Fraktal z burzy magnetycznej: /fraktal rysuje obraz z aktualnego indeksu Kp."""

from __future__ import annotations

import asyncio
import io
import logging
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import storm
from ..jobs import tracked
from ..tools import _fetch_url

log = logging.getLogger(__name__)

_EXPLANATION = (
    "Kp to siła zaburzeń pola magnetycznego Ziemi, od 0 do 9 (burza zaczyna się od 5). "
    "każdy punkt obrazka to cząstka, którą pole co chwilę kopie, a Kp ustawia siłę kopniaków.\n"
    "gładkie pasma i plamy to porządek, poszarpane smugi to chaos. im większa burza, tym więcej chaosu i cieplejsze kolory"
)


class StormMixin:
    def _register_storm_commands(self) -> None:
        @self.bridge_command(name="fraktal")
        @bridge.bridge_option("kp", float, required=False, default=None, description="0-9, żeby zobaczyć inną burzę niż teraz")
        @commands.cooldown(1, 15, commands.BucketType.guild)
        async def fraktal(ctx: bridge.BridgeContext, kp: float | None = None) -> None:
            """fraktal sterowany burza magnetyczna, ktora trwa teraz na Ziemi"""
            if kp is not None and not 0 <= kp <= storm.KP_MAX:
                await ctx.respond("kp musi być od 0 do 9", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._storm_reply(kp))

    @tracked("rysuje fraktal")
    async def _storm_reply(self, kp: float | None = None) -> dict[str, Any]:
        """Bez kp bierze aktualny odczyt z NOAA."""
        source = "na życzenie, to nie jest aktualny odczyt"
        if kp is None:
            try:
                reading = storm.parse_kp(await asyncio.to_thread(_fetch_url, storm.NOAA_URL))
            except Exception:
                log.warning("fraktal: noaa nie odpowiada", exc_info=True)
                return {"content": "NOAA nie odpowiada, spróbuj później albo podaj własne kp, np. /fraktal kp:7"}
            kp, source = reading.kp, f"najwyższy odczyt NOAA z 3 godzin do <t:{reading.at}:t>"
        image, chaos = await asyncio.to_thread(lambda: (storm.render(kp), storm.chaos(kp)))
        number = f"{kp:.2f}".rstrip("0").rstrip(".").replace(".", ",")
        embed = discord.Embed(title="🧲 fraktal z burzy magnetycznej", description=_EXPLANATION, color=discord.Color.dark_teal())
        embed.add_field(name=f"Kp {number}", value=f"{storm.describe(kp)}\n{source}")
        embed.add_field(name="chaos", value=f"{chaos:.0%} obrazka")
        embed.set_image(url="attachment://fraktal.png")
        return {"embed": embed, "file": discord.File(io.BytesIO(image), filename="fraktal.png")}
