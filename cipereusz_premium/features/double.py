"""Sobowtor serwera: prognozy licza sie w tle, a oglada sie je tylko przez /sobowtor."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date
from typing import Any

import discord
from discord.ext import bridge, commands, pages, tasks

from .. import double, rhythm, words
from ..jobs import tracked
from ..text import _STOPWORDS
from .common import _get_local_tz

log = logging.getLogger(__name__)

_TITLES = {
    "first": "🌅 kto napisze pierwszy",
    "peak": "📈 godzina szczytu",
    "count": "💬 ile wiadomości",
    "top": "👑 kto napisze najwięcej",
    "words": "🪦 jakie słowo wróci",
}
_RULES = (
    f"dzień trwa od {double.DAY_START}:00 do {double.DAY_START}:00. zalicza się: szczyt z pomyłką do godziny, liczba wiadomości "
    f"z pomyłką do {double.COUNT_MARGIN:.0%}, a przy słowach choć jedno z trzech, których nie było co najmniej {double.QUIET_DAYS} dni"
)
_SHOWN_DAYS = 90
_DAYS_PER_PAGE = 15


def _percent(part: float, whole: float) -> str:
    return f"{part / whole:.0%}"


def _bar(part: float, whole: float) -> str:
    full = round(10 * part / whole)
    return "🟩" * full + "⬛" * (10 - full)


def _date(day: int) -> str:
    moment = date.fromordinal(day)
    return f"{rhythm.WEEKDAYS[moment.weekday()]} {moment:%d.%m}"


def _value(kind: str, value: Any, names: dict[int, str]) -> str:
    if kind in ("first", "top"):
        return f"**{discord.utils.escape_markdown(names.get(value, 'ktoś'))}**"
    if kind == "peak":
        return f"**{value}:00–{(value + 1) % 24}:00**"
    if kind == "words":
        return ", ".join(f"**{word}**" for word in value) or "żadne"
    return f"**{value}**"


class DoubleMixin:
    def _register_double_commands(self) -> None:
        @self.bridge_command(name="sobowtor")
        @commands.cooldown(1, 15, commands.BucketType.guild)
        async def sobowtor(ctx: bridge.BridgeContext) -> None:
            """co bot przewidzial na dzis na czacie i jak czesto mial racje"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await self._double_update(ctx.guild.id)
            embeds = await self._double_pages(ctx.guild.id)
            if len(embeds) == 1:
                await ctx.respond(embed=embeds[0])
                return
            await pages.Paginator(embeds, timeout=600).respond(ctx.interaction if ctx.is_app else ctx)

    async def _double_update(self, guild_id: int) -> None:
        """Raz na dobe: rozlicza skonczone dni i zapisuje prognoze na dzis."""
        async with self._double_lock:
            now, tz = time.time(), _get_local_tz()
            today = double.day_of(now, tz)
            saved = {entry.day: entry for entry in await self.archive.doubles(guild_id, today - double.BACKFILL_DAYS)}
            if today in saved:
                return
            await self._double_play(guild_id, saved, today, now)

    @tracked("rozgrywa jutro na czacie")
    async def _double_play(self, guild_id: int, saved: dict[int, double.Entry], today: int, now: float) -> None:
        tz = _get_local_tz()
        since = double.start_of(today - double.BACKFILL_DAYS - double.HISTORY_DAYS, tz)
        messages = await self.archive.messages(guild_id, since)
        names = await self._names(guild_id)

        def skip_word(word: str) -> bool:
            return word in names or word in _STOPWORDS or words.per_million(word) >= words.COMMON_PER_MILLION

        changed = await asyncio.to_thread(
            lambda: double.play(double.summarize(messages, tz), saved, today, now, skip_word)
        )
        await self.archive.save_doubles(guild_id, changed)
        log.info("sobowtor: gildia=%s zapisane dni: %d", guild_id, len(changed))

    async def _double_pages(self, guild_id: int) -> list[discord.Embed]:
        tz = _get_local_tz()
        today = double.day_of(time.time(), tz)
        entries = await self.archive.doubles(guild_id, today - _SHOWN_DAYS)
        if not entries:
            return [self._double_embed(
                f"za mało historii: potrzebuję co najmniej {double.MIN_DAYS} dni z wiadomościami. "
                "starsze dociąga admin przez /admin pobierz"
            )]
        names = await self.archive.author_names(guild_id)
        settled = [entry for entry in reversed(entries) if entry.truth is not None]
        embeds = []
        if entries[-1].day == today:
            so_far = double.summarize(await self.archive.messages(guild_id, double.start_of(today, tz)), tz)
            embeds.append(self._double_today(entries[-1], so_far[-1] if so_far else None, names))
        if settled:
            embeds += [self._double_settled(settled[0], names), self._double_scores(settled, tz), self._double_people(settled, names)]
            embeds += [
                self._double_history(settled[start:start + _DAYS_PER_PAGE]) for start in range(0, len(settled), _DAYS_PER_PAGE)
            ]
        return embeds

    @staticmethod
    def _double_embed(description: str, title: str = "") -> discord.Embed:
        return discord.Embed(
            title="👥 sobowtór serwera" + (f": {title}" if title else ""), description=description, color=discord.Color.dark_teal()
        )

    def _double_today(self, entry: double.Entry, so_far: double.Day | None, names: dict[int, str]) -> discord.Embed:
        embed = self._double_embed(
            "tak według statystyki z archiwum będzie wyglądał ten dzień na czacie. "
            "prognoza powstała tylko z wcześniejszych dni i już się nie zmieni", f"dziś, {_date(entry.day)}",
        )
        now = double.settle(entry.forecast, so_far)["was"] if so_far else {}
        for kind, guess in entry.forecast["guess"].items():
            text = f"{_value(kind, guess, names)}, szansa {entry.forecast['chance'][kind]:.0%}"
            if kind in now:
                text += f"\nna razie: {_value(kind, now[kind], names)}"
            embed.add_field(name=_TITLES[kind], value=text, inline=False)
        return embed.set_footer(text=_RULES)

    def _double_settled(self, entry: double.Entry, names: dict[int, str]) -> discord.Embed:
        hits = entry.truth["hit"]
        embed = self._double_embed(f"trafione: **{sum(hits.values())} z {len(hits)}**", f"rozliczenie, {_date(entry.day)}")
        for kind, guess in entry.forecast["guess"].items():
            embed.add_field(
                name=f"{'✅' if hits[kind] else '❌'} {_TITLES[kind]}",
                value=(
                    f"prognoza: {_value(kind, guess, names)} (szansa {entry.forecast['chance'][kind]:.0%})\n"
                    f"było: {_value(kind, entry.truth['was'][kind], names)}"
                ),
                inline=False,
            )
        return embed.set_footer(text=_RULES)

    def _double_scores(self, settled: list[double.Entry], tz: Any) -> discord.Embed:
        found = double.scores(settled)
        total, hits = sum(score.days for score in found.values()), sum(score.hits for score in found.values())
        compared = [score for score in found.values() if score.naive is not None]
        ours, naive = sum(score.hits for score in compared), sum(score.naive for score in compared)
        verdict = (
            "sobowtór zna was lepiej niż zwykłe „będzie jak poprzednio”" if ours > naive
            else "zwykłe „będzie jak poprzednio” jest lepsze od sobowtóra, jesteście nie do przewidzenia" if ours < naive
            else "na równi ze zwykłym „będzie jak poprzednio”"
        )
        embed = self._double_embed(
            f"{_bar(hits, total)} **{_percent(hits, total)}** trafionych prognoz ({hits} z {total})\n{verdict}", "jak dobrze was zna"
        )
        for kind, score in found.items():
            text = f"{_bar(score.hits, score.days)} **{_percent(score.hits, score.days)}** ({score.hits} z {score.days})"
            text += f"\nzapowiadane szanse: średnio {_percent(score.expected, score.days)}"
            if score.naive is not None:
                text += f", „jak poprzednio” trafia {_percent(score.naive, score.days)}"
            embed.add_field(name=_TITLES[kind], value=text, inline=False)
        backfilled = sum(entry.made >= double.start_of(entry.day + 1, tz) for entry in settled)
        footer = f"rozliczonych dni: {len(settled)}"
        if backfilled:
            footer += f", w tym {backfilled} rozegranych wstecz, tylko z tego, co było wiadomo przed danym dniem"
        return embed.set_footer(text=footer)

    def _double_people(self, settled: list[double.Entry], names: dict[int, str]) -> discord.Embed:
        embed = self._double_embed(
            "kogo najłatwiej zgadnąć, gdy pisze jako pierwsza osoba albo najwięcej w ciągu dnia", "najbardziej przewidywalni"
        )
        people = [
            f"{place}. {_value('first', person, names)}: {_percent(guessed, count)} ({guessed} z {count})"
            for place, (person, guessed, count) in enumerate(double.predictable(settled)[:15], 1)
        ]
        embed.add_field(name="ranking", value="\n".join(people)[:1024] or "za mało rozliczonych dni", inline=False)
        for name, row in zip(("🤡 największa wpadka", "🔮 najbardziej nieoczywiste trafienie"), double.extremes(settled)):
            if row is not None:
                entry, kind = row
                embed.add_field(name=name, inline=False, value=(
                    f"{_date(entry.day)}, {_TITLES[kind]}: {_value(kind, entry.forecast['guess'][kind], names)} "
                    f"(szansa {entry.forecast['chance'][kind]:.0%}), a było {_value(kind, entry.truth['was'][kind], names)}"
                ))
        return embed

    def _double_history(self, settled: list[double.Entry]) -> discord.Embed:
        lines = []
        for entry in settled:
            hits = entry.truth["hit"]
            marks = " ".join(f"{_TITLES[kind][0]}{'✅' if hits[kind] else '❌'}" for kind in double.KINDS if kind in hits)
            lines.append(f"{marks}  **{sum(hits.values())}/{len(hits)}**  {_date(entry.day)}")
        embed = self._double_embed("\n".join(lines), "dzień po dniu")
        return embed.set_footer(text=" · ".join(_TITLES.values()))

    @tasks.loop(minutes=15)
    async def double_watchdog(self) -> None:
        for guild in self.guilds:
            try:
                await self._double_update(guild.id)
            except Exception:
                log.exception("sobowtor: prognoza nieudana (gildia=%s)", guild.id)

    @double_watchdog.before_loop
    async def _before_double_watchdog(self) -> None:
        await self.wait_until_ready()
