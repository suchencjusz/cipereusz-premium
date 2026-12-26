"""Symbioza slow i osob: komenda /symbioza i to samo dla modelu w rozmowie."""

from __future__ import annotations

import asyncio
import io
from dataclasses import dataclass
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import symbiosis
from ..symbiosis import Bond
from ..words import tokens
from .common import ToolContext

_WORD_EXPLANATION = (
    f"co pada w tej samej wiadomości albo do {symbiosis.REACH} wiadomości obok i kto używa słowa inaczej niż reszta.\n"
    "**z przypadku**: ile razy wyszłoby, gdyby wszystko było wymieszane losowo"
)
_PEOPLE_EXPLANATION = (
    "kto z kim bywa w tych samych rozmowach (kwadrans ciszy zaczyna nową).\n"
    "**z przypadku**: ile wspólnych rozmów wyszłoby, gdyby ludzie trafiali do nich losowo, ale pisali tyle samo co teraz"
)
# tyle pozycji slownie, reszta jest na wykresie
_SHOWN = 3


@dataclass(slots=True)
class _Report:
    title: str
    explanation: str
    basis: str
    # naglowek i pozycje, bez pustych grup
    groups: list[tuple[str, list[Bond]]]
    names: dict[int, str]
    image: bytes | None

    def label(self, bond: Bond) -> str:
        return _label(bond, self.names)


def _label(bond: Bond, names: dict[int, str]) -> str:
    """Slowo zostaje slowem, a id osob zamieniaja sie na nicki."""
    if isinstance(bond.key, tuple):
        return " + ".join(names[person] for person in bond.key)
    return names[bond.key] if isinstance(bond.key, int) else str(bond.key)


class SymbiosisMixin:
    def _register_symbiosis_commands(self) -> None:
        @self.bridge_command(name="symbioza")
        @bridge.bridge_option("slowo", str, required=False, default="", description="jedno slowo; puste = pary osob")
        @commands.cooldown(1, 15, commands.BucketType.guild)
        async def symbioza(ctx: bridge.BridgeContext, slowo: str = "") -> None:
            """co trzyma sie razem czesciej niz z przypadku, a co sie unika: slowa albo osoby"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._symbiosis_reply(ctx.guild.id, ctx.channel, slowo))

    async def _symbiosis(self, guild_id: int, channel: Any, word: str) -> _Report | str:
        """Tylko kanaly, ktore widza wszyscy czytajacy odpowiedz; tekst, gdy nie ma z czego liczyc."""
        wanted = tokens(word)
        if len(wanted) > 1 or (word.strip() and not wanted):
            return "podaj jedno słowo z liter albo nic, wtedy pokażę pary osób"
        visible = {
            channel_id for channel_id in await self.archive.channels(guild_id) if self._can_show_from(channel_id, channel)
        }
        counter = symbiosis.Neighbourhood(wanted[0]) if wanted else symbiosis.Conversations()
        with self.jobs.track("liczy symbiozę słów i osób"):
            async for page in self.archive.pages(guild_id, visible):
                await asyncio.to_thread(counter.add, page)
            found = await asyncio.to_thread(counter.result)
            if found is None:
                return "nikt tu nie użył tego słowa, a przynajmniej nie na kanałach widocznych dla wszystkich tutaj"
            names = await self.archive.author_names(guild_id)
            if isinstance(found, symbiosis.WordSymbiosis):
                title, explanation = f"symbioza słowa „{wanted[0]}”", _WORD_EXPLANATION
                basis = f"wiadomości z tym słowem: {found.messages}"
                groups = [
                    ("pada razem z", found.together), ("unika się z", found.apart),
                    ("używają ponad normę", found.fans), ("prawie nie używają", found.avoiders),
                ]
                panels = [("słowa obok", found.together + found.apart), ("osoby", found.fans + found.avoiders)]
            else:
                title, explanation = "symbioza osób", _PEOPLE_EXPLANATION
                basis = f"rozmowy co najmniej dwóch osób: {found.conversations}"
                groups = [("trzymają się razem", found.together), ("mijają się", found.apart)]
                panels = [("wspólne rozmowy", found.together + found.apart)]
            groups = [(name, bonds) for name, bonds in groups if bonds]
            panels = [(name, bonds) for name, bonds in panels if bonds]
            image = None
            if panels:
                image = await asyncio.to_thread(symbiosis.render, title, panels, lambda bond: _label(bond, names))
        return _Report(title, explanation, basis, groups, names, image)

    async def _symbiosis_reply(self, guild_id: int, channel: Any, word: str) -> dict[str, Any]:
        report = await self._symbiosis(guild_id, channel, word)
        if isinstance(report, str):
            return {"content": report}
        if report.image is None:
            return {"content": f"nic tu nie odstaje od przypadku albo danych jest za mało ({report.basis})"}
        embed = discord.Embed(title=f"🤝 {report.title}", description=report.explanation, color=discord.Color.dark_teal())
        for name, bonds in report.groups:
            # najmocniejsze unikanie jest na koncu listy
            chosen = bonds[:_SHOWN] if bonds[0].ratio > 1 else bonds[::-1][:_SHOWN]
            lines = [
                f"**{discord.utils.escape_markdown(report.label(bond))}**: {symbiosis.strength(bond)}" for bond in chosen
            ]
            embed.add_field(name=name, value="\n".join(lines), inline=False)
        embed.set_image(url="attachment://symbioza.png")
        embed.set_footer(text=f"{report.basis}. liczę tylko kanały, które widzą wszyscy tutaj")
        return {"embed": embed, "file": discord.File(io.BytesIO(report.image), filename="symbioza.png")}

    async def _symbiosis_facts(self, context: ToolContext, word: str) -> str:
        """To samo co /symbioza, ale zwyklym tekstem dla modelu; wykres dokleja sie do odpowiedzi."""
        report = await self._symbiosis(context.guild_id, context.channel, word)
        if isinstance(report, str):
            return report
        if report.image is None:
            return f"{report.title}: nic nie odstaje od przypadku albo danych jest za mało ({report.basis})"
        context.meme, context.meme_picture_id = (report.image, "symbioza.png"), 0
        lines = [f"{report.title}, {report.basis}"]
        for name, bonds in report.groups:
            lines.append(f"{name}: {'; '.join(f'{report.label(bond)} {symbiosis.strength(bond)}' for bond in bonds)}")
        lines.append("to współwystępowanie, nie dowód sympatii ani kłótni. ok, wykres doklei się sam")
        return "\n".join(lines)
