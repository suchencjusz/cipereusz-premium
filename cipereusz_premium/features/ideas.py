"""Pomysly na nowe moduly, wymyslane w nocy albo na zyczenie."""

from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import datetime
from typing import Any

import discord
from discord.ext import bridge, tasks

from ..ideas import (
    IDEAS_PROMPT,
    MAX_TOKENS as _IDEAS_MAX_TOKENS,
    MAX_WAITING,
    MIN_LORE,
    build_request,
    describe,
    drop_repeats,
    parse_ideas,
    pick,
)
from ..jobs import tracked
from ..llm import NoModelError
from ..text import truncate_words
from .common import _BUSY_REPLY, _NO_MODEL, _get_local_tz, _now, _now_local

log = logging.getLogger(__name__)

# tyle nieprzejrzanych pomyslow, gdy powstaja bez przerwy; /pomysly odhacz wszystko robi miejsce
_IDEAS_NON_STOP_MAX = 100
# tyle ostatnich par dane/obliczenie bot pamieta, zeby ich nie powtarzac
_HISTORY_MAX = 200
# z tylu ostatnich dni model dostaje liczby o serwerze
_FACTS_DAYS = 30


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
        """Tylko na wlasnym serwerze, nigdy w chmurze: raz na noc, a do NIGHT_ALWAYS_UNTIL co kwadrans."""
        night = self.llm.night
        if night is None or not await night.ready():
            return
        today = f"{_now_local():%Y-%m-%d}"
        non_stop = night.always()
        for guild in self.guilds:
            key = f"ideas:{guild.id}"
            try:
                if not non_stop and await self.memory.get_setting(key) == today:
                    continue
                if len(await self.memory.get_ideas(guild.id)) < (_IDEAS_NON_STOP_MAX if non_stop else MAX_WAITING):
                    ids = await self._invent_modules(guild.id, background=True)
                    log.info("pomysly: gildia=%s nowych=%d", guild.id, len(ids or ()))
                if not non_stop:
                    await self.memory.set_setting(key, today)
            except NoModelError as exc:
                log.warning("pomysly: %s", exc)
            except Exception:
                log.exception("pomysly nieudane (gildia=%s)", guild.id)

    @ideas_watchdog.before_loop
    async def _before_ideas_watchdog(self) -> None:
        await self.wait_until_ready()

    @tracked("wymyśla pomysły na moduły")
    async def _invent_modules(self, guild_id: int, *, background: bool = False) -> set[int] | None:
        """Wymysla moduly z klockow, z pamiecia jako przyprawa; w tle tylko na wlasnym serwerze.

        Zwraca numery nowych; None, gdy pamiec jest za pusta.
        """
        async with self._ideas_lock:
            entries = await self.memory.sample_lore(guild_id, newest=4, older=4)
            if len(entries) < MIN_LORE:
                return None
            people = await self.memory.get_profiles(user_id for entry in entries for user_id in entry.user_ids)
            names = {person.user_id: person.name for person in people}
            memories = []
            for entry in entries:
                who = ", ".join(names[user_id] for user_id in sorted(entry.user_ids) if user_id in names)
                memories.append(f"[{entry.date}] {f'({who}) ' if who else ''}{entry.text}")
            memories += [f"{person.name}: {truncate_words(person.profile, 150)}" for person in people if person.profile]

            known = await self.memory.idea_titles(guild_id)
            key = f"ideas_used:{guild_id}"
            history = json.loads(await self.memory.get_setting(key) or "[]")
            pairs = pick(history)
            request = build_request(memories, self._abilities(), known, describe(pairs), await self._server_facts(guild_id))
            script = await self.llm.write_script(
                IDEAS_PROMPT, request, _IDEAS_MAX_TOKENS, patient=True, background=background, cloud=not background
            )
            await self.memory.set_setting(key, json.dumps([*history, *pairs][-_HISTORY_MAX:]))
            fresh = drop_repeats(parse_ideas(script), [*known, *(command.name for command in self.commands)])
            return set(await self.memory.add_ideas(guild_id, fresh))

    def _abilities(self) -> str:
        """Co bot juz umie, z opisami: sama nazwa komendy nic modelowi nie mowi."""
        commands = sorted((command.name, command.help or "") for command in self.commands)
        return "\n".join([
            *(f"- {summary}" for summary in self.tools.summaries()),
            *(f"- /{name}: {about}" for name, about in commands if not about.startswith("(admin)")),
        ])

    async def _server_facts(self, guild_id: int) -> str:
        """Ile czego jest na serwerze, zeby pomysly pasowaly do prawdziwych danych; nazwy tylko publicznych kanalow."""
        facts = []
        since = _now().timestamp() - _FACTS_DAYS * 86400
        if self.archive.is_open:
            count, first, _last = await self.archive.summary(guild_id)
            if first is not None:
                facts.append(f"archiwum czatu: {count} wiadomości od {datetime.fromtimestamp(first, _get_local_tz()):%d.%m.%Y}")
            traffic = await self.archive.traffic(guild_id, since, since)
            if traffic:
                people = {entry.author_id for entry in traffic}
                facts.append(f"ostatnie {_FACTS_DAYS} dni: {sum(entry.recent for entry in traffic)} wiadomości od {len(people)} osób")
            guild = self.get_guild(guild_id)
            busy: Counter[str] = Counter()
            for entry in traffic:
                channel = guild.get_channel(entry.channel_id) if guild is not None else None
                if channel is not None and channel.permissions_for(guild.default_role).view_channel:
                    busy[f"#{channel.name}"] += entry.recent
            if busy:
                facts.append("najżywsze kanały: " + ", ".join(f"{name} ({count})" for name, count in busy.most_common(6)))
            hours = len(await self.archive.voice_hours(guild_id, since))
            facts.append(f"godziny z co najmniej trzema osobami na głosowym w ostatnie {_FACTS_DAYS} dni: {hours}")
        if self.gallery.is_open:
            pictures = await self.gallery.recent(guild_id, _FACTS_DAYS)
            facts.append(f"obrazki z ostatnich {_FACTS_DAYS} dni: {len(pictures)}")
        return "\n".join(f"- {fact}" for fact in facts)

    async def _show_ideas(
        self, ctx: Any, ideas: list[tuple[int, str, str, str]], empty: str = "brak pomysłów, wymyśl nowe przez /wymysl"
    ) -> None:
        if not ideas:
            await ctx.respond(empty, ephemeral=True)
            return
        embeds = [
            discord.Embed(title=f"💡 {number}. {title} ({day})", description=body, color=discord.Color.gold())
            for number, day, title, body in ideas
        ]
        embeds[-1].set_footer(text="przejrzane odhaczasz przez /pomysly <numer> albo /pomysly wszystko")
        # discord przyjmuje najwyzej 6000 znakow na wiadomosc, a opis ma do 1800
        for start in range(0, len(embeds), 3):
            await ctx.respond(embeds=embeds[start:start + 3], ephemeral=True)
