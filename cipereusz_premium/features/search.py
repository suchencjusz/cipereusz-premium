"""Szukanie po sensie: komenda /szukaj, to samo dla modelu w rozmowie i indeks uzupelniany w tle."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any

import discord
from discord.ext import bridge, commands, tasks

from ..archive import ArchivedMessage
from ..search import Fragment, Hit, Splitter, pack
from ..text import truncate_words
from .common import FOUND_MARK, ToolContext, _get_local_tz

log = logging.getLogger(__name__)

RESULTS = 5
_BATCH = 16
# model zajmuje ok. 300 MB, wiec po tylu sekundach bez pytan znika z pamieci
_IDLE_SECONDS = 600
_QUESTION_MAX = 300
_OFF = "szukanie jest wyłączone (SEARCH_ENABLED=0 albo ARCHIVE_ENABLED=0)"
_NOT_READY = "jeszcze czytam stare rozmowy, spróbuj za parę minut"
_BROKEN = "nie udało się wczytać modelu do szukania, spróbuj później"


class SearchMixin:
    def _register_search_commands(self) -> None:
        @self.bridge_command(name="szukaj")
        @bridge.bridge_option("pytanie", str, description="o czym byla rozmowa, wlasnymi slowami")
        @commands.cooldown(1, 5, commands.BucketType.user)
        async def szukaj(ctx: bridge.BridgeContext, *, pytanie: str) -> None:
            """znajduje dawna rozmowe po sensie, nawet gdy nie padly w niej te same slowa"""
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._search_reply(ctx.guild.id, ctx.channel, pytanie))

    async def _search(self, guild_id: int, channel: Any, question: str) -> list[tuple[Hit, list[ArchivedMessage]]] | str:
        """Trafienia z trescia, tylko z kanalow, ktore widza wszyscy czytajacy odpowiedz; tekst, gdy nie ma czego pokazac."""
        question = truncate_words(" ".join(question.split()), _QUESTION_MAX)
        if not question:
            return "napisz, o czym była rozmowa"
        if not self.search_index.is_open or not self.archive.is_open:
            return _OFF
        visible = {
            channel_id for channel_id in await self.archive.channels(guild_id) if self._can_show_from(channel_id, channel)
        }
        with self.jobs.track("szuka rozmowy po sensie"):
            try:
                vector = await self.embedder.question(question)
            except Exception:
                log.exception("szukanie: model nie dziala")
                return _BROKEN
            hits = await self.search_index.search(guild_id, visible, question, vector, RESULTS)
            found = []
            for hit in hits:
                # tresc zawsze z archiwum, wiec skasowana wiadomosc nie wyjdzie, zanim indeks to zauwazy
                messages = await self.archive.between(hit.channel_id, hit.first_id, hit.last_id)
                if messages:
                    found.append((hit, messages))
        if not found:
            return _NOT_READY if self._search_left.get(guild_id) else "nic takiego tu nie znalazłem"
        return found

    async def _search_reply(self, guild_id: int, channel: Any, question: str) -> dict[str, Any]:
        found = await self._search(guild_id, channel, question)
        if isinstance(found, str):
            return {"content": found}
        parts = []
        for _hit, messages in found:
            first = messages[0]
            lines = [f"[<t:{int(first.at)}:f>]({self._search_link(first)}) na <#{first.channel_id}>"]
            for message in messages:
                text = discord.utils.escape_markdown(truncate_words(" ".join(message.content.split()), 100))
                lines.append(f"> **{discord.utils.escape_markdown(message.author)}**: {text}")
            parts.append("\n".join(lines))
        title = discord.utils.escape_markdown(truncate_words(" ".join(question.split()), 200))
        embed = discord.Embed(title=f"🔎 {title}", color=discord.Color.dark_teal())
        # cale wyniki, bo uciety w polowie link zepsulby reszte
        while len("\n\n".join(parts)) > 4000:
            parts.pop()
        embed.description = "\n\n".join(parts)
        footer = "najbardziej podobne rozmowy, od najlepszej; szukam sensu, więc bywa, że pudłuję"
        left = self._search_left.get(guild_id)
        if left:
            footer += f". jeszcze czytam archiwum, zostało fragmentów: {left}"
        embed.set_footer(text=footer)
        return {"embed": embed}

    async def _search_facts(self, context: ToolContext, question: str) -> str:
        """To samo co /szukaj, ale zwyklym tekstem dla modelu; linki dokleja kod, bo model by je przekrecil."""
        found = await self._search(context.guild_id, context.channel, question)
        if isinstance(found, str):
            return found
        lines = ["rozmowy najbardziej podobne do pytania, od najlepszej; mogą być nie na temat, wtedy powiedz, że nie znalazłeś:"]
        links = []
        for number, (_hit, messages) in enumerate(found[:3], 1):
            first = messages[0]
            moment = datetime.fromtimestamp(first.at, _get_local_tz())
            lines.append(f"{number}. {moment:%d.%m.%Y %H:%M}")
            lines += [f"{m.author}: {truncate_words(' '.join(m.content.split()), 150)}" for m in messages]
            links.append(f"[{number}. {moment:%d.%m.%Y}]({self._search_link(first)})")
        lines.append("linki do tych rozmów dokleją się same pod odpowiedzią")
        context.found_line = f"{FOUND_MARK} {' · '.join(links)}"
        return "\n".join(lines)

    @staticmethod
    def _search_link(message: ArchivedMessage) -> str:
        return f"https://discord.com/channels/{message.guild_id}/{message.channel_id}/{message.id}"

    # --- indeks w tle --------------------------------------------------------

    @tasks.loop(minutes=30)
    async def search_watchdog(self) -> None:
        for guild in self.guilds:
            try:
                await self._update_search(guild.id)
            except Exception:
                log.exception("szukanie: indeks nieuzupelniony, sprobuje za pol godziny (gildia=%s)", guild.id)
        await self.embedder.unload(_IDLE_SECONDS)

    @search_watchdog.before_loop
    async def _before_search_watchdog(self) -> None:
        await self.wait_until_ready()

    async def _update_search(self, guild_id: int) -> None:
        """Dzieli archiwum od nowa i liczy tylko to, co doszlo albo sie zmienilo; po skasowanych wiadomosciach sprzata."""
        known = await self.search_index.digests(guild_id)
        missing: list[Fragment] = []
        current: set[int] = set()
        splitter = Splitter()

        def sort_out(fragments: list[Fragment]) -> None:
            for fragment in fragments:
                if known.get(fragment.first_id) == fragment.digest:
                    current.add(fragment.first_id)
                else:
                    missing.append(fragment)

        async for page in self.archive.pages(guild_id, await self.archive.channels(guild_id)):
            sort_out(await asyncio.to_thread(splitter.feed, page))
        sort_out(splitter.finish(time.time()))
        await self.search_index.drop(known.keys() - current)
        if not missing:
            return
        # od najnowszych, bo o nie ludzie pytaja najczesciej, a pierwszy raz trwa dlugo
        missing.reverse()
        try:
            with self.jobs.track("czyta rozmowy do /szukaj"):
                for start in range(0, len(missing), _BATCH):
                    self._search_left[guild_id] = len(missing) - start
                    batch = missing[start : start + _BATCH]
                    started = time.monotonic()
                    vectors = await self.embedder.encode([fragment.text for fragment in batch])
                    await self.search_index.save(guild_id, batch, pack(vectors))
                    # druga polowa czasu dla reszty bota, zwlaszcza dla glosu
                    await asyncio.sleep(time.monotonic() - started)
        finally:
            self._search_left.pop(guild_id, None)
        log.info("szukanie: gildia=%s nowe fragmenty=%d", guild_id, len(missing))
