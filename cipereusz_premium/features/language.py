"""Wlasny jezyk: w nocy dwie kopie bota ucza sie rozmawiac o obrazkach, a /jezyk daje ludziom zagadke z ich slow."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import random
from typing import Any

import discord
from discord.ext import bridge, commands, tasks

from .. import language
from ..gallery import Picture
from ..jobs import tracked
from ..language import Features, Language, Puzzle
from ..text import fold
from .common import _now_local

log = logging.getLogger(__name__)

_LESSON_HOURS = range(3, 9)
# tyle najnowszych obrazkow bierze udzial
_PICTURES = 400
_YEARS = 3650
_PUZZLE_SECONDS = 86400


class PuzzleView(discord.ui.View):
    """Cztery przyciski pod zagadka; kazdy odpowiada raz i tylko on widzi, czy trafil."""

    def __init__(self, bot: Any, guild_id: int, puzzle: Puzzle) -> None:
        super().__init__(timeout=_PUZZLE_SECONDS)
        self.bot, self.guild_id, self.puzzle = bot, guild_id, puzzle
        self.answered: set[int] = set()
        for index in range(len(puzzle.pictures)):
            button = discord.ui.Button(label=str(index + 1), style=discord.ButtonStyle.primary)
            button.callback = self._callback(index)
            self.add_item(button)

    def _callback(self, index: int) -> Any:
        async def clicked(interaction: discord.Interaction) -> None:
            await self.answer(interaction, index)

        return clicked

    async def answer(self, interaction: discord.Interaction, index: int) -> None:
        if interaction.user.id in self.answered:
            await interaction.response.send_message("jedna odpowiedź na zagadkę, nowa: /jezyk", ephemeral=True)
            return
        self.answered.add(interaction.user.id)
        hit = index == self.puzzle.answer
        said = " ".join(self.puzzle.words)
        await interaction.response.send_message(
            f"✅ tak, „{said}” to numer {index + 1}" if hit else f"❌ nie, „{said}” to numer {self.puzzle.answer + 1}", ephemeral=True
        )
        await self.bot._count_answer(self.guild_id, hit)

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        try:
            # przez kanal, bo odpowiedz na komende da sie zmieniac tylko przez kwadrans
            await self.message.channel.get_partial_message(self.message.id).edit(view=None)
        except discord.HTTPException:
            log.info("jezyk: nie udalo sie zdjac przyciskow ze starej zagadki")


class LanguageMixin:
    def _register_language_commands(self) -> None:
        @self.bridge_command(name="jezyk")
        @bridge.bridge_option("slowo", str, required=False, default="", description="slowo bota, ktore chcesz przetlumaczyc")
        @bridge.bridge_option(
            "znaczenie", str, required=False, default="", choices=list(language.MEANINGS), description="co wedlug ciebie znaczy"
        )
        @commands.cooldown(3, 30, commands.BucketType.user)
        async def jezyk(ctx: bridge.BridgeContext, slowo: str = "", *, znaczenie: str = "") -> None:
            """zagadka w jezyku, ktory bot co noc sam wymysla; mozna tez zgadywac slowa"""
            if ctx.guild is None or not self.gallery.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum obrazkow", ephemeral=True)
                return
            await ctx.defer()
            if slowo or znaczenie:
                reply = {"content": await self._guess_word(ctx.guild.id, ctx.author.id, slowo, znaczenie)}
            else:
                reply = await self._language_reply(ctx.channel)
            await ctx.respond(**reply, allowed_mentions=discord.AllowedMentions.none())

    # --- stan ----------------------------------------------------------------

    async def _load_language(self, guild_id: int) -> Language | None:
        saved = await self.memory.get_setting(f"jezyk:{guild_id}")
        return Language.load(saved) if saved else None

    async def _save_language(self, guild_id: int, spoken: Language) -> None:
        await self.memory.set_setting(f"jezyk:{guild_id}", spoken.dump())

    async def _forget_in_language(self, user_id: int) -> None:
        async with self._language_lock:
            for guild in self.guilds:
                spoken = await self._load_language(guild.id)
                if spoken is not None:
                    spoken.solved = {feature: who for feature, who in spoken.solved.items() if who != user_id}
                    spoken.guesses.pop(str(user_id), None)
                    await self._save_language(guild.id, spoken)

    async def _language_pictures(self, guild_id: int) -> tuple[dict[int, Picture], dict[int, Features]]:
        """Najnowsze obrazki i ich cechy; kazdy plik mierzony raz. Wolane pod blokada."""
        key = f"jezyk_wyglad:{guild_id}"
        pictures = {picture.id: picture for picture in await self.gallery.recent(guild_id, _YEARS, _PICTURES)}
        # pusta lista to plik nie do odczytania
        known = {int(number): look for number, look in json.loads(await self.memory.get_setting(key) or "{}").items()}
        looks: dict[int, list[str]] = {}
        for number, picture in pictures.items():
            if number not in known:
                try:
                    known[number] = await asyncio.to_thread(lambda path=picture.path: language.look(path.read_bytes()))
                except Exception:
                    log.warning("jezyk: nie da sie odczytac %s", picture.path, exc_info=True)
                    known[number] = []
            looks[number] = known[number]
        await self.memory.set_setting(key, json.dumps(looks))
        return pictures, {
            number: frozenset((*look, *language.content(pictures[number].description))) for number, look in looks.items() if look
        }

    # --- nauka ---------------------------------------------------------------

    @tracked("uczy się własnego języka")
    async def _language_lesson(self, guild_id: int, spoken: Language | None, features: dict[int, Features]) -> Language:
        rng = random.Random()
        spoken = spoken or Language.new(rng)
        night = await asyncio.to_thread(spoken.night, features, f"{_now_local():%Y-%m-%d}", rng)
        await self._save_language(guild_id, spoken)
        log.info("jezyk: gildia=%s zrozumienie %.0f%%, wspolnych slow %d", guild_id, 100 * night.score, night.words)
        return spoken

    @tasks.loop(minutes=30)
    async def language_watchdog(self) -> None:
        now = _now_local()
        if now.hour not in _LESSON_HOURS:
            return
        for guild in self.guilds:
            try:
                async with self._language_lock:
                    spoken = await self._load_language(guild.id)
                    if spoken is not None and spoken.nights and spoken.nights[-1].day == f"{now:%Y-%m-%d}":
                        continue
                    _, features = await self._language_pictures(guild.id)
                    if len(features) >= language.MIN_PICTURES:
                        await self._language_lesson(guild.id, spoken, features)
            except Exception:
                log.exception("jezyk: lekcja nieudana (gildia=%s)", guild.id)

    @language_watchdog.before_loop
    async def _before_language_watchdog(self) -> None:
        await self.wait_until_ready()

    # --- zabawa --------------------------------------------------------------

    async def _count_answer(self, guild_id: int, hit: bool) -> None:
        async with self._language_lock:
            spoken = await self._load_language(guild_id)
            if spoken is not None:
                spoken.human_tries += 1
                spoken.human_hits += hit
                await self._save_language(guild_id, spoken)

    async def _guess_word(self, guild_id: int, user_id: int, word: str, meaning: str) -> str:
        if not (word and meaning):
            return "podaj i słowo, i znaczenie, np. `/jezyk slowo:raba znaczenie:kot`"
        word = fold(word).strip()
        meaning = next((feature for feature in language.MEANINGS if fold(feature) == fold(meaning).strip()), "")
        if not meaning:
            return f"znaczenia do wyboru: {', '.join(language.MEANINGS)}"
        async with self._language_lock:
            spoken = await self._load_language(guild_id)
            agreed = spoken.dictionary() if spoken is not None else {}
            if word not in agreed:
                return "nie ma takiego słowa albo kopie bota jeszcze się o nie kłócą. słowa są w /jezyk"
            if agreed[word] in spoken.solved:
                return f"to już odgadnięte: **{word}** = {agreed[word]}"
            right = spoken.guess(word, meaning, user_id, f"{_now_local():%Y-%m-%d}")
            await self._save_language(guild_id, spoken)
        if right is None:
            return f"na dziś koniec, masz {language.GUESSES_PER_DAY} próby dziennie"
        return f"🔓 tak, **{word}** = {meaning}. trafia do słownika" if right else f"❌ nie, **{word}** to nie {meaning}"

    async def _language_reply(self, channel: Any) -> dict[str, Any]:
        guild_id = channel.guild.id
        async with self._language_lock:
            pictures, features = await self._language_pictures(guild_id)
            spoken = await self._load_language(guild_id)
            if spoken is None:
                if len(features) < language.MIN_PICTURES:
                    return {"content": (
                        f"za mało obrazków w archiwum: mam {len(features)}, a potrzebuję {language.MIN_PICTURES}. "
                        "stare dociąga admin przez /admin zbierzobrazki"
                    )}
                # pierwsza lekcja od razu, kolejne w nocy
                spoken = await self._language_lesson(guild_id, None, features)
        # uprawnienia sa wspolne dla kanalu, wiec sprawdzane raz, a nie przy kazdym obrazku
        allowed: dict[tuple[int, bool], bool] = {}
        for picture in pictures.values():
            place = (picture.channel_id, picture.nsfw)
            if place not in allowed:
                allowed[place] = self._can_show(picture, channel)
        shown = {
            number: found for number, found in features.items()
            if allowed[pictures[number].channel_id, pictures[number].nsfw]
        }
        puzzle = spoken.puzzle(shown, random.Random())
        embed = self._language_embed(spoken, puzzle)
        if puzzle is None:
            return {"embed": embed}

        def render() -> io.BytesIO:
            buffer = io.BytesIO()
            language.sheet([pictures[number].path for number in puzzle.pictures]).save(buffer, "JPEG", quality=88)
            buffer.seek(0)
            return buffer

        embed.set_image(url="attachment://jezyk.jpg")
        file = discord.File(await asyncio.to_thread(render), filename="jezyk.jpg")
        return {"embed": embed, "file": file, "view": PuzzleView(self, guild_id, puzzle)}

    @staticmethod
    def _language_embed(spoken: Language, puzzle: Puzzle | None) -> discord.Embed:
        agreed, last = spoken.dictionary(), spoken.nights[-1]
        embed = discord.Embed(
            title=f"🗣️ „{' '.join(puzzle.words)}”" if puzzle else "🗣️ własny język bota",
            description=(
                "o którym obrazku mówi bot? kliknij numer, wynik zobaczysz tylko ty" if puzzle
                else "na zagadkę jeszcze za wcześnie: kopie bota mają za mało wspólnych słów. co noc uczą się dalej"
            ),
            color=discord.Color.dark_teal(),
        )
        scores = " → ".join(f"{night.score:.0%}" for night in spoken.nights[-8:])
        order = spoken.order()
        embed.add_field(name="jak dwie kopie bota rozumieją się nawzajem", inline=False, value=(
            f"**{last.score:.0%}** trafionych obrazków, zgadując w ciemno byłoby {language.CHANCE:.0%}\n"
            f"ostatnie noce: {scores}\n"
            + (f"szyk zdania: {', '.join(order)}" if order else "o szyk zdania jeszcze się kłócą")
        ))
        secret = [f"`{word}`" for word, feature in agreed.items() if feature not in spoken.solved]
        # alfabetycznie, bo kolejnosc ze slownika zdradzalaby znaczenia
        embed.add_field(name=f"słowa do odgadnięcia: {len(secret)}", value=" ".join(sorted(secret)) or "brak", inline=False)
        solved = [
            f"`{word}` {feature} <@{spoken.solved[feature]}>" for word, feature in agreed.items() if feature in spoken.solved
        ]
        if solved:
            embed.add_field(name="odgadnięte", value="\n".join(solved)[:1024], inline=False)
        if spoken.human_tries:
            embed.add_field(name="jak idzie wam", inline=False, value=(
                f"**{spoken.human_hits / spoken.human_tries:.0%}** trafionych zagadek ({spoken.human_hits} z {spoken.human_tries})"
            ))
        embed.set_footer(text=f"znasz słowo? /jezyk slowo znaczenie, {language.GUESSES_PER_DAY} próby dziennie")
        return embed
