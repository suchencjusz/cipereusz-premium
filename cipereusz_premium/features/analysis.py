"""Pytania o czat liczone zapytaniami SQL na archiwum."""

from __future__ import annotations

import asyncio
import json
import logging
import random

import discord
from discord.ext import bridge

from .. import analysis, words
from ..llm import NoModelError
from ..text import truncate_words
from .common import _BUSY_REPLY, _NO_MODEL

log = logging.getLogger(__name__)

# nocne analizy: tyle pytan na noc, tyle czeka najwyzej i od tylu wiadomosci w archiwum jest sens liczyc
_ANALYSES_PER_NIGHT = 3
_ANALYSES_MAX = 20
_ANALYSES_MIN_MESSAGES = 500
# zapytanie z WITH i kilkoma kolumnami nie miescilo sie w 400 i przychodzilo urwane
_SQL_MAX_TOKENS = 1000


def _analysis_embed(result: analysis.Analysis) -> discord.Embed:
    embed = discord.Embed(
        title=f"📊 {truncate_words(result.question, 240)}",
        description=f"{result.summary}\n```\n{result.table[:3000]}\n```",
        color=discord.Color.dark_teal(),
    )
    embed.add_field(name="zapytanie", value=f"```sql\n{result.sql[:1000]}\n```", inline=False)
    tries = f"model trafił za {len(result.rejected) + 1}. razem; " if result.rejected else ""
    note = f"{result.note}; " if result.note else ""
    embed.set_footer(text=f"{tries}{note}policzone na archiwum wiadomości; nie wierzysz, sprawdź zapytanie")
    return embed


class AnalysisMixin:
    def _register_analysis_commands(self) -> None:
        @self.bridge_command(name="analiza")
        @bridge.bridge_option("pytanie", str, required=False, default="", description="pytanie o czat, np. o ktorej najwiecej piszemy")
        @bridge.bridge_option("pokaz", int, required=False, default=0, description="numer nocnej analizy do wrzucenia na kanal")
        @bridge.bridge_option("teraz", bool, required=False, default=False, description="od razu wymysl i policz nocne pytania")
        async def analiza(ctx: bridge.BridgeContext, pytanie: str = "", pokaz: int = 0, teraz: bool = False) -> None:
            """(admin) liczy odpowiedz na pytanie o czat z archiwum; bez pytania: analizy z nocy"""
            if ctx.author.id != self.config.admin_user_id or ctx.guild is None:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            if not self.archive.is_open:
                await ctx.respond("archiwum jest wyłączone (ARCHIVE_ENABLED=0)", ephemeral=True)
                return
            if pytanie:
                await ctx.defer()
                result = await self._analyze(ctx.guild, truncate_words(pytanie, 200))
                if isinstance(result, analysis.Analysis):
                    await ctx.respond(embed=_analysis_embed(result))
                    if result.rejected:
                        tries = "\n\n".join(f"```sql\n{sql[:500]}\n```błąd: {error}" for sql, error in result.rejected)
                        await ctx.respond(f"odrzucone próby modelu:\n{tries}"[:1900], ephemeral=True)
                else:
                    await ctx.respond(result)
                return
            if teraz:
                await ctx.defer(ephemeral=True)
                try:
                    added = await self._night_analyses(ctx.guild)
                except _NO_MODEL:
                    log.warning("analiza: zaden model nie odpowiedzial", exc_info=True)
                    await ctx.respond(_BUSY_REPLY, ephemeral=True)
                    return
                await ctx.respond(
                    f"nowych analiz: {added}; lista: /analiza" if added is not None
                    else f"za mało archiwum (trzeba {_ANALYSES_MIN_MESSAGES} wiadomości) albo kolejka pełna ({_ANALYSES_MAX})",
                    ephemeral=True,
                )
                return
            queued = await self._queued_analyses(ctx.guild.id)
            if pokaz:
                if not 1 <= pokaz <= len(queued):
                    await ctx.respond(f"nie ma analizy {pokaz}, jest ich {len(queued)}", ephemeral=True)
                    return
                chosen = queued.pop(pokaz - 1)
                await self._save_analyses(ctx.guild.id, queued)
                await ctx.respond("wrzucam", ephemeral=True)
                await ctx.channel.send(embed=_analysis_embed(chosen))
                return
            lines = [f"**{index}.** {item.question}\n-# {truncate_words(item.summary, 150)}" for index, item in enumerate(queued, 1)]
            await ctx.respond(
                "\n".join(lines)[:1900] + "\n\n/analiza pokaz:<numer> wrzuca na kanał" if lines
                else "nocnych analiz jeszcze nie ma; zapytaj sam: /analiza pytanie:...",
                ephemeral=True,
            )

        @self.bridge_command(name="sql")
        @bridge.bridge_option("zapytanie", str, description="SELECT ... FROM wiadomosci ...")
        async def sql(ctx: bridge.BridgeContext, *, zapytanie: str) -> None:
            """(admin) liczy wlasne zapytanie SQL na archiwum, bez modelu; kolumny: /sql pomoc"""
            if ctx.author.id != self.config.admin_user_id or ctx.guild is None:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            if await self._needs_slash(ctx, "sql"):
                return
            if not self.archive.is_open:
                await ctx.respond("archiwum jest wyłączone (ARCHIVE_ENABLED=0)", ephemeral=True)
                return
            if zapytanie.strip().lower() == "pomoc":
                await ctx.respond(f"```\n{await self._analysis_schema(ctx.guild, await self._analysis_voice(ctx.guild))}\n```", ephemeral=True)
                return
            channels = {channel.id: channel.name for channel in ctx.guild.text_channels}
            voice = await self._analysis_voice(ctx.guild)
            try:
                columns, rows = await asyncio.to_thread(
                    analysis.run_query, self.archive.path, ctx.guild.id, channels, analysis.extract_sql(zapytanie), voice
                )
            except analysis.QueryError as exc:
                await ctx.respond(f"błąd: {exc}", ephemeral=True)
                return
            await ctx.respond(f"```\n{analysis.format_table(columns, rows)[:1900]}\n```", ephemeral=True)

    async def _analysis_voice(self, guild: discord.Guild) -> analysis.Voice | None:
        """Dziennik glosowego do zapytan; None, gdy jest wylaczony albo jeszcze pusty."""
        if not self.voicelog.is_open:
            return None
        # zeby siedzacy teraz mieli wizyte do tej chwili, a nie do ostatniej minuty
        await self._log_voice(guild)
        since = await self.voicelog.first(guild.id)
        if since is None:
            return None
        hidden = frozenset(
            channel.id for channel in [*guild.voice_channels, *guild.stage_channels]
            if not channel.permissions_for(guild.default_role).view_channel
        )
        return analysis.Voice(self.voicelog.path, since, hidden)

    async def _analysis_schema(self, guild: discord.Guild, voice: analysis.Voice | None) -> str:
        count, first, last = await self.archive.summary(guild.id)
        return analysis.schema(count, self._day(first) if first else "-", self._day(last) if last else "-",
                               self._day(voice.since) if voice else "")

    async def _analyze(self, guild: discord.Guild, question: str, *, background: bool = False) -> analysis.Analysis | str:
        """Model pisze SQL, bot liczy, a przy bledzie model dostaje go z powrotem (najwyzej 3 proby)."""
        voice = await self._analysis_voice(guild)
        system = analysis.SQL_PROMPT.format(
            schema=await self._analysis_schema(guild, voice), examples=analysis.examples_text(voice=voice is not None)
        )
        channels = {channel.id: channel.name for channel in getattr(guild, "text_channels", ())}
        request, error = f"PYTANIE: {question}", ""
        rejected: list[tuple[str, str]] = []
        try:
            for _ in range(3):
                draft = await self.llm.write_script(system, request, _SQL_MAX_TOKENS, background=background)
                if (reason := analysis.no_data(draft)) is not None:
                    return f"nie mam danych, żeby to policzyć: {truncate_words(reason, 300)}" if reason else "nie mam danych, żeby to policzyć"
                sql = analysis.extract_sql(draft)
                try:
                    if analysis.is_cut(draft):
                        raise analysis.QueryError("zapytanie urwane w połowie, napisz dużo krótsze")
                    columns, rows = await asyncio.to_thread(
                        analysis.run_query, self.archive.path, guild.id, channels, sql, voice
                    )
                    break
                except analysis.QueryError as exc:
                    error = str(exc)
                    rejected.append((sql, error))
                    log.info("analiza: zapytanie odrzucone (%s): %s", error, sql[:300])
                    request = f"PYTANIE: {question}\n\nPOPRZEDNIE ZAPYTANIE:\n{sql}\n\nBŁĄD: {error}\nPopraw je."
            else:
                return f"nie umiem tego policzyć, ostatni błąd: {error}"
            result = analysis.Analysis(question, sql, columns, rows, rejected=rejected)
            if voice is not None and analysis.uses_voice(sql):
                result.note = f"dane o głosowym dopiero od {self._day(voice.since)}"
            basis = f"\n\nZASTRZEŻENIE: {result.note}" if result.note else ""
            result.summary = truncate_words(await self.llm.write_script(
                analysis.SUMMARY_PROMPT, f"PYTANIE: {question}\n\nWYNIK:\n{result.table}{basis}", 300, background=background,
            ), 600)
        except _NO_MODEL:
            log.warning("analiza: zaden model nie odpowiedzial", exc_info=True)
            return _BUSY_REPLY
        return result

    async def _analysis_words(self, guild: discord.Guild) -> list[str]:
        """Kilka slow serwera ze slownika jako zawezenia do pytan."""
        entries = words.server_words(await self._words(guild.id), await self._names(guild.id))
        return random.sample([entry.word for entry in entries], min(3, len(entries)))

    @staticmethod
    def _analysis_channels(guild: discord.Guild) -> list[str]:
        names = [channel.name for channel in getattr(guild, "text_channels", ())]
        return random.sample(names, min(2, len(names)))

    async def _queued_analyses(self, guild_id: int) -> list[analysis.Analysis]:
        saved = json.loads(await self.memory.get_setting(f"analizy:{guild_id}") or "[]")
        return [analysis.Analysis.from_json(item) for item in saved]

    async def _save_analyses(self, guild_id: int, items: list[analysis.Analysis]) -> None:
        await self.memory.set_setting(
            f"analizy:{guild_id}", json.dumps([item.to_json() for item in items[-_ANALYSES_MAX:]], ensure_ascii=False)
        )

    async def _night_analyses(self, guild: discord.Guild) -> int | None:
        """Model wymysla pytania o czat i liczy je; wyniki czekaja w /analiza. None, gdy nie ma czego liczyc.

        Gdy modele leza i nic nie powstalo, rzuca _NO_MODEL.
        """
        queued = await self._queued_analyses(guild.id)
        count, _, _ = await self.archive.summary(guild.id)
        if count < _ANALYSES_MIN_MESSAGES or len(queued) >= _ANALYSES_MAX:
            return None
        asked_key = f"analizy_pytania:{guild.id}"
        asked: list[str] = json.loads(await self.memory.get_setting(asked_key) or "[]")
        text = await self.llm.write_script(
            analysis.QUESTIONS_PROMPT.format(
                count=_ANALYSES_PER_NIGHT, schema=await self._analysis_schema(guild, await self._analysis_voice(guild)),
                pieces=analysis.pieces_text(await self._analysis_words(guild), self._analysis_channels(guild)),
                asked="; ".join(asked[-40:]) or "nic",
            ),
            "Wymyśl pytania.", 300, background=True,
        )
        before = len(queued)
        for question in analysis.parse_questions(text, _ANALYSES_PER_NIGHT):
            result = await self._analyze(guild, question, background=True)
            if result == _BUSY_REPLY:
                if len(queued) == before:
                    raise NoModelError("modele padly, zanim policzyly choc jedna analize")
                break
            asked.append(question)
            if isinstance(result, analysis.Analysis) and result.rows:
                queued.append(result)
            log.info("analiza: gildia=%s %r -> %s", guild.id, question, "ok" if isinstance(result, analysis.Analysis) else result)
        await self.memory.set_setting(asked_key, json.dumps(asked[-100:], ensure_ascii=False))
        await self._save_analyses(guild.id, queued)
        return len(queued) - before
