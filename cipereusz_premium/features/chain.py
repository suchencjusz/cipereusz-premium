"""Lancuch slow: komenda /wzor i to samo dla modelu w rozmowie."""

from __future__ import annotations

import asyncio
import io
from dataclasses import dataclass
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import chain
from ..words import tokens
from .common import ToolContext

_EXPLANATION = "jakie słowa padają zaraz po tym słowie i co dalej. Liczy się kolejność i dokładnie ta forma słowa"
# tyle slow i tekstow slownie, reszta jest na rysunku
_SHOWN = 5


@dataclass(slots=True)
class _Report:
    word: str
    found: chain.WordChain
    image: bytes | None

    @property
    def basis(self) -> str:
        return f"wiadomości z tym słowem: {self.found.root.count}"

    def share(self, count: int) -> str:
        percent = 100 * count / self.found.root.count
        return f"{percent:.0f}%" if percent >= 1 else "poniżej 1%"


class ChainMixin:
    def _register_chain_commands(self) -> None:
        @self.bridge_command(name="wzor")
        @bridge.bridge_option("slowo", str, description="jedno slowo, od ktorego zaczyna sie lancuch")
        @commands.cooldown(1, 15, commands.BucketType.guild)
        async def wzor(ctx: bridge.BridgeContext, slowo: str) -> None:
            """rysuje, co zwykle piszecie zaraz po danym slowie"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._chain_reply(ctx.guild.id, ctx.channel, slowo))

    async def _chain(self, guild_id: int, channel: Any, word: str) -> _Report | str:
        """Tylko kanaly, ktore widza wszyscy czytajacy odpowiedz; tekst, gdy nie ma z czego liczyc."""
        wanted = tokens(word)
        if len(wanted) != 1:
            return "podaj jedno słowo z liter"
        visible = {
            channel_id for channel_id in await self.archive.channels(guild_id) if self._can_show_from(channel_id, channel)
        }
        counter = chain.Chains(wanted[0])
        with self.jobs.track("liczy łańcuch słów"):
            async for page in self.archive.pages(guild_id, visible):
                await asyncio.to_thread(counter.add, page)
            found = await asyncio.to_thread(counter.result)
            if found is None:
                return "nikt tu nie użył tego słowa w tej formie, a przynajmniej nie na kanałach widocznych dla wszystkich tutaj"
            image = await asyncio.to_thread(chain.render, found) if found.root.children else None
        return _Report(wanted[0], found, image)

    async def _chain_reply(self, guild_id: int, channel: Any, word: str) -> dict[str, Any]:
        report = await self._chain(guild_id, channel, word)
        if isinstance(report, str):
            return {"content": report}
        if report.image is None:
            return {"content": f"po „{report.word}” nic się nie powtarza ({report.basis}), więc nie ma wzoru"}
        embed = discord.Embed(
            title=f"🔗 co pada po słowie „{report.word}”", description=_EXPLANATION, color=discord.Color.dark_teal()
        )
        lines = [f"**{link.word}**: {report.share(link.count)}" for link in report.found.root.children[:_SHOWN]]
        lines.append(f"nic, koniec zdania: {report.share(report.found.endings)}")
        embed.add_field(name="zaraz po nim", value="\n".join(lines), inline=False)
        phrases = report.found.phrases()[:_SHOWN]
        if phrases:
            value = "\n".join(f"**{phrase}** ({count})" for phrase, count in phrases)
            embed.add_field(name="wasze teksty", value=value[:1024], inline=False)
        embed.set_image(url="attachment://wzor.png")
        embed.set_footer(text=f"{report.basis}. liczę tylko kanały, które widzą wszyscy tutaj")
        return {"embed": embed, "file": discord.File(io.BytesIO(report.image), filename="wzor.png")}

    async def _chain_facts(self, context: ToolContext, word: str) -> str:
        """To samo co /wzor, ale zwyklym tekstem dla modelu; rysunek dokleja sie do odpowiedzi."""
        report = await self._chain(context.guild_id, context.channel, word)
        if isinstance(report, str):
            return report
        if report.image is None:
            return f"po słowie „{report.word}” nic się nie powtarza ({report.basis})"
        context.meme, context.meme_picture_id = (report.image, "wzor.png"), 0
        after = ", ".join(f"{link.word} {report.share(link.count)}" for link in report.found.root.children)
        lines = [
            f"co pada zaraz po słowie „{report.word}”, {report.basis}: {after}",
            f"kończy zdanie: {report.share(report.found.endings)}",
        ]
        phrases = "; ".join(f"{phrase} ({count})" for phrase, count in report.found.phrases()[:_SHOWN])
        if phrases:
            lines.append(f"typowe teksty: {phrases}")
        lines.append("ok, rysunek doklei się sam")
        return "\n".join(lines)
