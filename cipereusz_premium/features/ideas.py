"""Pomysly na nowe moduly, wymyslane w nocy albo na zyczenie."""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord.ext import bridge, tasks

from ..ideas import (
    IDEAS_PROMPT,
    MAX_TOKENS as _IDEAS_MAX_TOKENS,
    MAX_WAITING,
    MIN_LORE,
    build_request,
    parse_ideas,
    pieces,
)
from ..jobs import tracked
from ..llm import NoModelError
from ..persona import ABILITIES
from .common import _BUSY_REPLY, _NO_MODEL, _now_local

log = logging.getLogger(__name__)

# tyle nieprzejrzanych pomyslow, gdy powstaja bez przerwy; /pomysly odhacz wszystko robi miejsce
_IDEAS_NON_STOP_MAX = 100


class IdeasMixin:
    def _register_ideas_commands(self) -> None:
        @self.bridge_command(name="pomysly")
        @bridge.bridge_option("odhacz", str, required=False, default="", description="numer pomyslu albo: wszystko")
        async def pomysly(ctx: bridge.BridgeContext, odhacz: str = "") -> None:
            """(admin) moduly, ktore bot chcialby miec"""
            if ctx.author.id != self.config.admin_user_id or ctx.guild is None:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            if await self._needs_slash(ctx, "pomysly"):
                return
            odhacz = odhacz.strip().lower()
            if not odhacz:
                await self._show_ideas(ctx, await self.memory.get_ideas(ctx.guild.id))
            elif odhacz == "wszystko" or odhacz.isdecimal():
                count = await self.memory.dismiss_ideas(ctx.guild.id, None if odhacz == "wszystko" else int(odhacz))
                await ctx.respond(f"odhaczone: {count}" if count else "nie mam takiego pomysłu", ephemeral=True)
            else:
                await ctx.respond("podaj numer pomysłu albo: wszystko", ephemeral=True)

        @self.bridge_command(name="wymysl")
        async def wymysl(ctx: bridge.BridgeContext) -> None:
            """(admin) od razu wymysla dziwne moduly: prawdziwe dane, obliczenie i efekt"""
            if ctx.author.id != self.config.admin_user_id or ctx.guild is None:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            if await self._needs_slash(ctx, "wymysl"):
                return
            await ctx.defer(ephemeral=True)
            try:
                ids = await self._invent_modules(ctx.guild.id)
            except _NO_MODEL:
                log.warning("pomysly: zaden model nie odpowiedzial", exc_info=True)
                await ctx.respond(_BUSY_REPLY, ephemeral=True)
                return
            if ids is None:
                await ctx.respond("za mało jeszcze pamiętam, żeby coś z tego wymyślić", ephemeral=True)
                return
            ideas = [idea for idea in await self.memory.get_ideas(ctx.guild.id) if idea[0] in ids]
            await self._show_ideas(ctx, ideas, empty="nic nowego nie wymyśliłem, spróbuj jeszcze raz")

    @tasks.loop(minutes=15)
    async def ideas_watchdog(self) -> None:
        """Raz na dobe o 4 w nocy (z nocnym serwerem w jego godzinach); gdy modele leza, probuje co kwadrans."""
        today = f"{_now_local():%Y-%m-%d}"
        night = self.llm.night
        if night is not None and night.always():
            await self._ideas_non_stop()
            return
        if not self._night_window(4, 8) or not await self._night_turn():
            return
        for guild in self.guilds:
            try:
                key = f"ideas:{guild.id}"
                if await self.memory.get_setting(key) == today:
                    continue
                if len(await self.memory.get_ideas(guild.id)) < MAX_WAITING:
                    ids = await self._invent_modules(guild.id, background=True)
                    log.info("pomysly: gildia=%s nowych=%d", guild.id, len(ids or ()))
                await self.memory.set_setting(key, today)
            except Exception:
                log.exception("pomysly nieudane (gildia=%s)", guild.id)

    async def _ideas_non_stop(self) -> None:
        """Do NIGHT_ALWAYS_UNTIL pomysly powstaja co kwadrans, ale tylko na wlasnym serwerze, nie w chmurze."""
        if not await self.llm.night.ready():
            return
        for guild in self.guilds:
            try:
                if len(await self.memory.get_ideas(guild.id)) >= _IDEAS_NON_STOP_MAX:
                    continue
                ids = await self._invent_modules(guild.id, background=True, cloud=False)
                log.info("pomysly bez przerwy: gildia=%s nowych=%d", guild.id, len(ids or ()))
            except NoModelError as exc:
                log.warning("pomysly bez przerwy: %s", exc)
            except Exception:
                log.exception("pomysly nieudane (gildia=%s)", guild.id)

    @ideas_watchdog.before_loop
    async def _before_ideas_watchdog(self) -> None:
        await self.wait_until_ready()

    @tracked("wymyśla pomysły na moduły")
    async def _invent_modules(self, guild_id: int, *, background: bool = False, cloud: bool = True) -> set[int] | None:
        """Wymysla moduly z wylosowanych klockow, z pamiecia jako przyprawa. Zwraca numery nowych; None, gdy pamiec jest za pusta."""
        async with self._ideas_lock:
            entries = await self.memory.sample_lore(guild_id, newest=8, older=8)
            if len(entries) < MIN_LORE:
                return None
            people = await self.memory.get_profiles(user_id for entry in entries for user_id in entry.user_ids)
            names = {person.user_id: person.name for person in people}
            memories = [f"{person.name}: {person.profile}" for person in people if person.profile]
            for entry in entries:
                who = ", ".join(names[user_id] for user_id in sorted(entry.user_ids) if user_id in names)
                memories.append(f"[{entry.date}] {f'({who}) ' if who else ''}{entry.text}")
            abilities = f"{ABILITIES}\n- komendy: {', '.join(sorted(command.name for command in self.commands))}"
            request = build_request(memories, abilities, (await self.memory.idea_titles(guild_id))[-60:], pieces())
            script = await self.llm.write_script(
                IDEAS_PROMPT, request, _IDEAS_MAX_TOKENS, patient=True, background=background, cloud=cloud
            )
            return set(await self.memory.add_ideas(guild_id, parse_ideas(script)))

    async def _show_ideas(
        self, ctx: Any, ideas: list[tuple[int, str, str, str]], empty: str = "brak pomysłów, wymyśl nowe przez /wymysl"
    ) -> None:
        if not ideas:
            await ctx.respond(empty, ephemeral=True)
            return
        # po 5, zeby zmiescic sie w limicie 6000 znakow na wiadomosc
        for start in range(0, len(ideas), 5):
            embed = discord.Embed(title="💡 moduły, które chcę mieć", color=discord.Color.gold())
            for number, day, title, body in ideas[start:start + 5]:
                embed.add_field(name=f"{number}. {title} ({day})", value=body, inline=False)
            embed.set_footer(text="przejrzane odhaczasz przez /pomysly <numer> albo /pomysly wszystko")
            await ctx.respond(embed=embed, ephemeral=True)
