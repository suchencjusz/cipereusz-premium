"""Ewolucja obrazkow: /ewolucja wystawia pokolenie, ludzie glosuja reakcjami, a nastepnego dnia rodzi sie kolejne."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import random
import shutil
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import discord
from discord.ext import bridge, commands, tasks

from .. import evolution
from ..config import POKE_END_HOUR, POKE_START_HOUR
from ..evolution import Creature, Ranked
from ..gallery import Picture
from ..jobs import tracked
from .common import _now_local

log = logging.getLogger(__name__)

_DAY = 86400
# bez ani jednego glosu bot nic nie wysyla, a po tylu dniach konczy
_PATIENCE_DAYS = 3
_NUMBERS = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣")
_NEEDED = {
    "attach_files": "załączanie plików", "embed_links": "wyświetlanie linków",
    "add_reactions": "dodawanie reakcji", "read_message_history": "czytanie historii",
}


@dataclass(slots=True)
class _Game:
    channel_id: int
    message_id: int
    generation: int
    posted: float
    creatures: list[Creature]
    # najlepsi z poprzednich pokolen razem z numerem pokolenia
    champions: list[tuple[int, Creature]] = field(default_factory=list)

    @classmethod
    def load(cls, text: str) -> _Game:
        def creature(raw: dict[str, Any]) -> Creature:
            # json zamienia klucze na tekst
            return Creature(raw["file"], raw["about"], {int(key): share for key, share in raw["blood"].items()})

        raw = json.loads(text)
        raw["creatures"] = [creature(item) for item in raw["creatures"]]
        raw["champions"] = [(generation, creature(item)) for generation, item in raw["champions"]]
        return cls(**raw)

    def sources(self) -> set[int]:
        return {picture_id for item in (*self.creatures, *(c for _, c in self.champions)) for picture_id in item.blood}


class EvolutionMixin:
    def _register_evolution_commands(self) -> None:
        @self.bridge_command(name="ewolucja")
        @commands.cooldown(1, 30, commands.BucketType.guild)
        async def ewolucja(ctx: bridge.BridgeContext) -> None:
            """krzyzuje obrazki z serwera przez 5 dni, a przezywaja te z najwieksza liczba reakcji"""
            if ctx.guild is None or not self.gallery.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum obrazkow", ephemeral=True)
                return
            await ctx.defer(ephemeral=True)
            await ctx.respond(await self._start_evolution(ctx.channel), ephemeral=True)

    # --- stan ----------------------------------------------------------------

    def _evolution_dir(self, guild_id: int) -> Path:
        return Path(self.config.images_dir) / "ewolucja" / str(guild_id)

    async def _evolution_game(self, guild_id: int) -> _Game | None:
        saved = await self.memory.get_setting(f"ewolucja:{guild_id}")
        return _Game.load(saved) if saved else None

    async def _end_evolution(self, guild_id: int) -> None:
        await self.memory.set_setting(f"ewolucja:{guild_id}", "")
        await asyncio.to_thread(shutil.rmtree, self._evolution_dir(guild_id), ignore_errors=True)

    async def _forget_in_evolution(self) -> None:
        """Po skasowaniu czyichs obrazkow konczy ewolucje, w ktorych sa ich potomkowie."""
        async with self._evolution_lock:
            for guild in self.guilds:
                game = await self._evolution_game(guild.id)
                if game is not None and len(await self.gallery.by_ids(game.sources())) < len(game.sources()):
                    await self._end_evolution(guild.id)

    # --- przebieg ------------------------------------------------------------

    async def _start_evolution(self, channel: Any) -> str:
        guild = channel.guild
        async with self._evolution_lock:
            if await self._evolution_game(guild.id) is not None:
                return await self._evolution_facts(channel)
            mine = channel.permissions_for(guild.me)
            missing = [name for permission, name in _NEEDED.items() if not getattr(mine, permission)]
            if missing:
                return f"nie mam na tym kanale uprawnień: {', '.join(missing)}"
            await self._end_evolution(guild.id)
            creatures = await self._newcomers(channel, 1, range(1, evolution.POPULATION + 1))
            if len(creatures) < evolution.POPULATION:
                return (
                    f"za mało obrazków: z archiwum mogę tu pokazać {len(creatures)}, "
                    f"a potrzebuję {evolution.POPULATION}. stare dociąga admin przez /admin zbierzobrazki"
                )
            await self._post_generation(channel, _Game(channel.id, 0, 1, 0, creatures))
        return "poszło, głosujcie reakcjami"

    async def _newcomers(self, channel: Any, generation: int, numbers: range, known: set[int] = frozenset()) -> list[Creature]:
        """Losowe obrazki z archiwum, ktore wolno tu pokazac, w miare mozliwosci kazdy od kogo innego."""
        pictures = [picture for picture in await self.gallery.find(channel.guild.id) if picture.id not in known]
        random.shuffle(pictures)
        seen: Counter[str] = Counter()
        turns = {}
        for picture in pictures:
            turns[picture.id] = seen[picture.user_id]
            seen[picture.user_id] += 1
        pictures.sort(key=lambda picture: turns[picture.id])

        # uprawnienia sa wspolne dla kanalu, wiec sprawdzane raz, a nie przy kazdym obrazku
        allowed: dict[tuple[int, bool], bool] = {}
        creatures: list[Creature] = []
        for picture in pictures:
            if len(creatures) == len(numbers):
                break
            place = (picture.channel_id, picture.nsfw)
            if place not in allowed:
                allowed[place] = self._can_show(picture, channel)
            if not allowed[place]:
                continue
            try:
                creatures.append(await asyncio.to_thread(
                    evolution.adopt, self._evolution_dir(channel.guild.id), generation, numbers[len(creatures)],
                    picture.id, picture.path,
                ))
            except Exception:
                log.warning("ewolucja: nie da sie odczytac %s", picture.path, exc_info=True)
        return creatures

    async def _post_generation(self, channel: Any, game: _Game) -> None:
        directory = self._evolution_dir(channel.guild.id)
        pictures = await self.gallery.by_ids(game.sources())
        embed = discord.Embed(
            title=f"🧬 ewolucja obrazków, pokolenie {game.generation} z {evolution.GENERATIONS}",
            description=(
                "głosujcie reakcjami. dwa najlepsze przeżyją i będą miały dzieci, reszta wymiera.\n"
                f"następne pokolenie najwcześniej <t:{int(time.time()) + _DAY}:R>, jeśli ktoś zagłosuje"
            ),
            color=discord.Color.dark_teal(),
        )
        embed.add_field(name="osobniki", value="\n".join(
            f"**{number}.** {creature.about} · {self._blood_text(creature, pictures)}"
            for number, creature in enumerate(game.creatures, 1)
        )[:1024], inline=False)
        embed.set_footer(text="numery rodziców są z poprzedniego pokolenia, procenty mówią, z czyich obrazków jest osobnik")
        file = await self._evolution_file(evolution.sheet, directory, game.creatures)
        embed.set_image(url=f"attachment://{file.filename}")
        message = await channel.send(embed=embed, file=file)
        game.message_id, game.posted = message.id, time.time()
        # od razu, zeby blad przy reakcjach nie wyslal pokolenia drugi raz
        await self.memory.set_setting(f"ewolucja:{channel.guild.id}", json.dumps(asdict(game)))
        for emoji in _NUMBERS[:len(game.creatures)]:
            try:
                await message.add_reaction(emoji)
            except discord.HTTPException:
                log.warning("ewolucja: nie udalo sie dodac reakcji", exc_info=True)

    @staticmethod
    async def _evolution_file(draw: Any, *args: Any) -> discord.File:
        def render() -> io.BytesIO:
            buffer = io.BytesIO()
            draw(*args).save(buffer, "JPEG", quality=88)
            buffer.seek(0)
            return buffer

        return discord.File(await asyncio.to_thread(render), filename="ewolucja.jpg")

    @staticmethod
    def _blood_text(creature: Creature, pictures: dict[int, Picture]) -> str:
        """Z czyich obrazkow powstal, od najwiekszej czesci."""
        shares: dict[str, float] = defaultdict(float)
        names: dict[str, str] = {}
        for picture_id, share in creature.blood.items():
            picture = pictures[picture_id]
            shares[picture.user_id] += share
            names[picture.user_id] = discord.utils.escape_markdown(picture.username[:20])
        top = sorted(shares, key=lambda user: -shares[user])
        text = ", ".join(names[user] if len(top) == 1 else f"{names[user]} {shares[user]:.0%}" for user in top[:3])
        return text + (" i inni" if len(top) > 3 else "")

    @staticmethod
    def _evolution_votes(message: Any, count: int) -> list[int]:
        """Glosy na kolejne numery, bez reakcji samego bota."""
        found = {str(reaction.emoji): reaction.count - bool(reaction.me) for reaction in message.reactions}
        return [max(0, found.get(emoji, 0)) for emoji in _NUMBERS[:count]]

    async def _evolution_step(self, guild: discord.Guild) -> None:
        """Gdy minela doba i ktos glosowal, wystawia nastepne pokolenie albo zwyciezce."""
        async with self._evolution_lock:
            game = await self._evolution_game(guild.id)
            if game is None or time.time() - game.posted < _DAY:
                return
            try:
                channel = guild.get_channel_or_thread(game.channel_id) or await self.fetch_channel(game.channel_id)
                message = await channel.fetch_message(game.message_id)
                await self._evolve(channel, message, game)
            except (discord.NotFound, discord.Forbidden):
                # skasowana wiadomosc to tez sposob, zeby przerwac zabawe
                log.info("ewolucja: gildia=%s koniec, nie ma juz wiadomosci albo dostepu do kanalu", guild.id)
                await self._end_evolution(guild.id)

    @tracked("krzyżuje obrazki")
    async def _evolve(self, channel: Any, message: Any, game: _Game) -> None:
        guild_id = channel.guild.id
        votes = self._evolution_votes(message, len(game.creatures))
        pictures = await self.gallery.by_ids(game.sources())

        def allowed(creature: Creature) -> bool:
            # przez te dni kanal mogl stac sie prywatny
            return all(key in pictures and self._can_show(pictures[key], channel) for key in creature.blood)

        rng = random.Random()
        ranked = evolution.rank((
            Ranked(creature, number, count)
            for number, (creature, count) in enumerate(zip(game.creatures, votes), 1) if allowed(creature)
        ), rng)
        if not ranked or not ranked[0].votes:
            if time.time() - game.posted >= _PATIENCE_DAYS * _DAY:
                await message.edit(content=f"🦴 przez {_PATIENCE_DAYS} dni nie było z czego wybierać, gatunek wymarł. nowy: /ewolucja")
                await self._end_evolution(guild_id)
            return

        champions = [(generation, creature) for generation, creature in game.champions if allowed(creature)]
        best = ranked[0]
        if game.generation >= evolution.GENERATIONS:
            await self._post_winner(channel, best, champions, pictures)
            await self._end_evolution(guild_id)
            return
        directory, following = self._evolution_dir(guild_id), game.generation + 1
        size = evolution.POPULATION
        # w ostatnim pokoleniu bez nowego, bo wygralby obrazek, ktory w ogole nie ewoluowal
        places = range(size, size + 1) if following < evolution.GENERATIONS else range(0)
        fresh = await self._newcomers(channel, following, places, game.sources())
        creatures = await asyncio.to_thread(evolution.breed, directory, following, ranked, size - len(fresh), rng)
        await self._post_generation(channel, _Game(
            channel.id, 0, following, 0, creatures + fresh, [*champions, (game.generation, best.creature)],
        ))
        log.info("ewolucja: gildia=%s pokolenie %d, glosy %s", guild_id, following, votes)

    async def _post_winner(
        self, channel: Any, best: Ranked, champions: list[tuple[int, Creature]], pictures: dict[int, Picture]
    ) -> None:
        embed = discord.Embed(
            title="🏆 ewolucja zakończona",
            description=(
                f"wygrywa numer {best.number}, głosy: {best.votes}\n"
                f"z czyich obrazków powstał: **{self._blood_text(best.creature, pictures)}**"
            ),
            color=discord.Color.gold(),
        )
        embed.set_footer(text="po prawej najlepsi z poprzednich pokoleń. następna ewolucja: /ewolucja")
        file = await self._evolution_file(
            evolution.podium, self._evolution_dir(channel.guild.id), best.creature, champions
        )
        embed.set_image(url=f"attachment://{file.filename}")
        await channel.send(embed=embed, file=file)

    async def _evolution_facts(self, channel: Any) -> str:
        """Jak idzie ewolucja, zwyklym tekstem: dla modelu i dla /ewolucja, gdy juz trwa."""
        game = await self._evolution_game(channel.guild.id)
        if game is None:
            return "teraz żadna ewolucja nie trwa, nową zaczyna się komendą /ewolucja"
        if not self._can_show_from(game.channel_id, channel):
            return "ewolucja trwa, ale na kanale, którego stąd nie widać"
        lines = [
            f"ewolucja trwa: pokolenie {game.generation} z {evolution.GENERATIONS}, "
            f"https://discord.com/channels/{channel.guild.id}/{game.channel_id}/{game.message_id}"
        ]
        try:
            place = channel.guild.get_channel_or_thread(game.channel_id) or await self.fetch_channel(game.channel_id)
            votes = self._evolution_votes(await place.fetch_message(game.message_id), len(game.creatures))
        except discord.HTTPException:
            return lines[0]
        if not any(votes):
            return f"{lines[0]}\nnikt jeszcze nie zagłosował"
        pictures = await self.gallery.by_ids(game.sources())
        for number, (creature, count) in enumerate(zip(game.creatures, votes), 1):
            if count and all(key in pictures for key in creature.blood):
                lines.append(f"numer {number}, głosy: {count}, z obrazków: {self._blood_text(creature, pictures)}")
        return "\n".join(lines)

    @tasks.loop(minutes=10)
    async def evolution_watchdog(self) -> None:
        if not POKE_START_HOUR <= _now_local().hour <= POKE_END_HOUR:
            return
        for guild in self.guilds:
            try:
                await self._evolution_step(guild)
            except Exception:
                log.exception("ewolucja: krok nieudany (gildia=%s)", guild.id)

    @evolution_watchdog.before_loop
    async def _before_evolution_watchdog(self) -> None:
        await self.wait_until_ready()
