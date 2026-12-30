"""Ewolucja charakteru w rozmowie: ktora wersja teraz mowi, kto jej odpisal i podglad przez /charakter."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import Any

import discord
from discord.ext import bridge

from .. import character
from ..character import Population, Specimen
from ..persona import get_persona_status
from .common import Draft

log = logging.getLogger(__name__)

# po takiej przerwie na kanale zaczyna sie nowa rozmowa, moze z inna wersja
_TALK_GAP = 30 * 60
# oznaczenie bota bez "odpowiedz" liczy sie jako odzew na jego ostatnia wiadomosc tylko przez chwile
_ANSWER_SECONDS = 5 * 60


@dataclass(slots=True)
class Talk:
    id: str
    specimen: Specimen
    at: float
    # ostatnia wiadomosc bota w tej rozmowie
    message_id: int = 0


class CharacterMixin:
    def _register_character_commands(self) -> None:
        @self.bridge_command(name="charakter")
        async def charakter(ctx: bridge.BridgeContext) -> None:
            """cztery wersje charakteru bota walcza o przetrwanie: ktora ma najwiekszy odzew"""
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(embed=await self._character_embed(ctx.guild.id))

    async def _character_population(self, guild_id: int) -> Population:
        """Obecne pokolenie; gdy minal tydzien, najpierw sprawdza wyniki."""
        key = f"charakter:{guild_id}"
        async with self._character_lock:
            saved = await self.memory.get_setting(key)
            now = time.time()
            if not saved:
                population = character.start(now, random.Random())
                await self.memory.set_setting(key, population.dump())
                return population
            population = Population.load(saved)
            if now < population.next_check:
                return population
            generation = population.generation
            talks = await self.memory.character_talks(guild_id)
            population = await asyncio.to_thread(character.step, population, talks, now, random.Random())
            await self.memory.set_setting(key, population.dump())
            if population.generation != generation:
                await self.memory.clear_character_replies(guild_id)
                log.info("charakter: gildia=%s pokolenie %d, poprzednie: %s",
                         guild_id, population.generation, population.history[-1])
            return population

    async def _character_talk(self, guild_id: int, channel_id: int) -> Talk | None:
        """Rozmowa na kanale razem z wersja, ktora ja prowadzi. Blad nie moze zabrac odpowiedzi."""
        if not guild_id or not self.memory.is_open or get_persona_status()[0] == "santa":
            return None
        try:
            population = await self._character_population(guild_id)
            now, talk = time.time(), self._talks.get(channel_id)
            if talk is None or now - talk.at > _TALK_GAP or talk.specimen not in population.specimens:
                found = character.scores(population, await self.memory.character_talks(guild_id))
                # po rowno rozmow dla kazdej wersji, remis losowo
                specimen = min(population.specimens, key=lambda item: (found[item.number].talks, random.random()))
                talk = self._talks[channel_id] = Talk(f"{channel_id}:{time.time_ns()}", specimen, now)
            talk.at = now
            return talk
        except Exception:
            log.exception("charakter: nie udalo sie wybrac wersji (gildia=%s)", guild_id)
            return None

    async def _character_sent(self, guild_id: int, draft: Draft, message: discord.Message | None) -> None:
        if draft.talk is None or message is None or not draft.text:
            return
        draft.talk.at, draft.talk.message_id = time.time(), message.id
        try:
            await self.memory.add_character_reply(message.id, guild_id, draft.talk.specimen.number, draft.talk.id)
        except Exception:
            log.exception("charakter: nie udalo sie zapisac wiadomosci %s", message.id)

    async def _character_heard(self, message: discord.Message) -> None:
        """Ktos odpisal botowi: przez "odpowiedz" albo oznaczeniem zaraz po jego wiadomosci."""
        answered = 0
        if message.reference is not None:
            answered = message.reference.message_id or 0
        elif self.user is not None and self.user.mentioned_in(message):
            talk = self._talks.get(message.channel.id)
            if talk is not None and time.time() - talk.at <= _ANSWER_SECONDS:
                answered = talk.message_id
        if answered:
            await self._character_answered(answered)

    async def _character_reaction(self, payload: discord.RawReactionActionEvent) -> None:
        by_bot = payload.member is not None and payload.member.bot
        if self.user is not None and payload.user_id != self.user.id and not by_bot:
            await self._character_answered(payload.message_id)

    async def _character_answered(self, message_id: int) -> None:
        if not self.memory.is_open:
            return
        try:
            await self.memory.mark_character_answered(message_id)
        except Exception:
            log.exception("charakter: nie udalo sie zapisac odzewu na %s", message_id)

    async def _character_embed(self, guild_id: int) -> discord.Embed:
        population = await self._character_population(guild_id)
        talks = await self.memory.character_talks(guild_id)
        found = character.scores(population, talks)
        clear = await asyncio.to_thread(character.is_clear, population, talks)
        embed = discord.Embed(
            title=f"🧬 ewolucja charakteru, pokolenie {population.generation}",
            description=(
                "każdą rozmowę prowadzi jedna z czterech wersji. im częściej ktoś jej odpisze albo zareaguje, "
                "tym większa szansa, że przekaże cechy dalej"
            ),
            color=discord.Color.dark_teal(),
        )
        for specimen in sorted(population.specimens, key=lambda item: -found[item.number].rate):
            score = found[specimen.number]
            origin = f"dziecko nr {' i '.join(map(str, specimen.parents))}" if specimen.parents else "z pierwszego pokolenia"
            result = (
                f"odzew **{score.rate:.0%}** ({score.answered} z {score.sent} wiadomości, rozmów: {score.talks})"
                if score.sent else "jeszcze się nie odzywał"
            )
            embed.add_field(name=f"nr {specimen.number}: {specimen.label}", value=f"{result}\n{origin}", inline=False)
        if any(score.talks < character.MIN_TALKS for score in found.values()):
            verdict = f"za mało danych, każda wersja potrzebuje co najmniej {character.MIN_TALKS} rozmów"
        elif clear:
            verdict = "różnice są większe, niż dałby sam przypadek"
        else:
            verdict = "na razie to może być przypadek"
        embed.add_field(name="czy to coś znaczy", value=f"{verdict}\nnastępne sprawdzenie <t:{int(population.next_check)}:R>", inline=False)
        if population.history:
            embed.add_field(name="najlepsi z poprzednich pokoleń", inline=False, value="\n".join(
                f"{past.generation}. {past.label}, {past.rate:.0%}" + ("" if past.clear else " (może przypadek)")
                for past in reversed(population.history)
            )[:1024])
        return embed.set_footer(text=(
            "wyraźna różnica: giną dwie najsłabsze wersje. "
            f"bez niej po {character.CHECKS} tygodniach ginie tylko ostatnia"
        ))
