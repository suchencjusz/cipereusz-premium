"""Echo trojki: komenda i odpowiedz dla modelu."""

from __future__ import annotations

import asyncio
import io
import time
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import echo
from .common import _now_local


class EchoMixin:
    def _register_echo_commands(self) -> None:
        @self.bridge_command(name="echo")
        @commands.cooldown(1, 30, commands.BucketType.guild)
        async def echo_command(ctx: bridge.BridgeContext) -> None:
            """czy posiadowka na glosowym nakreca nastepne, czy zabawa gasnie"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._echo_reply(ctx.guild.id))

    async def _echo_study(self, guild_id: int) -> echo.Study | echo.TooLittle:
        hours = await self.archive.voice_hours(guild_id, time.time() - echo.HISTORY_DAYS * 86400)
        return await asyncio.to_thread(echo.study, hours, _now_local())

    async def _echo_reply(self, guild_id: int) -> dict[str, Any]:
        result = await self._echo_study(guild_id)
        if isinstance(result, echo.TooLittle):
            return {"content": echo.describe_missing(result)}
        image = await asyncio.to_thread(echo.render, result)
        embed = discord.Embed(title="🔁 echo trójki", description=echo.EXPLANATION, color=discord.Color.dark_teal())
        embed.add_field(name="wynik", value=echo.describe(result), inline=False)
        embed.set_image(url="attachment://echo.png")
        embed.set_footer(text=(
            f"tygodnie: {result.weeks}, posiadówki: {result.total.sessions}. "
            "gdy bot był wyłączony, głosowe z tego czasu wygląda jak cisza"
        ))
        return {"embed": embed, "file": discord.File(io.BytesIO(image), filename="echo.png")}

    async def _echo_facts(self, guild_id: int) -> str:
        """To samo co /echo, ale zwyklym tekstem dla modelu."""
        result = await self._echo_study(guild_id)
        if isinstance(result, echo.TooLittle):
            return echo.describe_missing(result)
        return f"{echo.describe(result)}\nwykres jest pod komendą /echo"
