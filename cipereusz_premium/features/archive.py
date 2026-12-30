"""Archiwum wiadomosci: zapis na biezaco, pobieranie starej historii i nocne zadania."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable

import discord
from discord.ext import bridge, tasks

from ..archive import ArchivedMessage
from ..config import POKE_END_HOUR, POKE_START_HOUR
from ..jobs import tracked
from .common import _get_local_tz, _now_local

log = logging.getLogger(__name__)

# co ile dni bot sam dociaga w nocy to, co mu ucieklo, np. gdy nie dzialal
_NIGHT_DOWNLOAD_DAYS = 3


class ArchiveMixin:
    def _register_archive_commands(self) -> None:
        @self.bridge_command(name="pobierz")
        @bridge.bridge_option("tylko_ten", bool, required=False, default=False, description="tylko ten kanal")
        async def pobierz(ctx: bridge.BridgeContext, tylko_ten: bool = False) -> None:
            """(admin) dociaga do archiwum stare wiadomosci ze wszystkich kanalow"""
            if ctx.author.id != self.config.admin_user_id or ctx.guild is None:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            if not self.archive.is_open:
                await ctx.respond("archiwum jest wyłączone (ARCHIVE_ENABLED=0)", ephemeral=True)
                return
            if ctx.guild.id in self._downloading:
                await ctx.respond("już pobieram, poczekaj", ephemeral=True)
                return
            channels = [ctx.channel] if tylko_ten else self._readable_channels(ctx.guild)
            await ctx.respond(f"pobieram historię z {len(channels)} kanałów, dam znać tutaj", ephemeral=True)
            # osobne zadanie, bo duzy serwer to kilkanascie minut, a odpowiedz na komende wygasa po 15
            self._downloading.add(ctx.guild.id)
            task = asyncio.create_task(self._download_history(ctx.guild, channels, ctx.channel))
            self._archive_tasks.add(task)
            task.add_done_callback(self._archive_tasks.discard)

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        content = payload.data.get("content")
        if content is None or not self.archive.is_open:
            return
        # surowa tresc ma oznaczenia <@id>, w archiwum jest "@nick", jak w zwyklej wiadomosci
        guild = self.get_guild(payload.guild_id) if payload.guild_id else None
        content = self._replace_numeric_mentions(re.sub(r"<@!?(\d+)>", r"@\1", str(content)).strip(), guild)
        try:
            await self.archive.edit(payload.message_id, content)
        except Exception:
            log.exception("archiwum: nie udalo sie poprawic wiadomosci %s", payload.message_id)

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self._archive_forget([payload.message_id])

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self._archive_forget(payload.message_ids)

    def _to_archive(self, message: discord.Message) -> ArchivedMessage | None:
        """Wiadomosc czlowieka do archiwum; komendy, systemowe i boty odpadaja."""
        if message.guild is None or message.author.bot:
            return None
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return None
        content = self._normalize_message_content(message)
        if content.startswith(str(self.command_prefix)):
            return None
        return ArchivedMessage(
            message.id, message.guild.id, message.channel.id, message.author.id,
            message.author.display_name, message.created_at.timestamp(), content,
        )

    async def _archive_live(self, message: discord.Message) -> None:
        row = self._to_archive(message) if self.archive.is_open else None
        if row is None:
            return
        try:
            await self.archive.add([row])
            await self.archive.answer_pokes(row.guild_id, row.at)
        except Exception:
            log.exception("archiwum: nie udalo sie zapisac wiadomosci %s", message.id)

    async def _archive_forget(self, message_ids: Iterable[int]) -> None:
        if not self.archive.is_open:
            return
        try:
            await self.archive.delete(message_ids)
        except Exception:
            log.exception("archiwum: nie udalo sie skasowac wiadomosci")

    def _readable_channels(self, guild: discord.Guild) -> list[Any]:
        me = guild.me
        return [
            channel for channel in guild.text_channels
            if me is None or (
                channel.permissions_for(me).view_channel and channel.permissions_for(me).read_message_history
            )
        ]

    @tracked("pobiera historię czatu")
    async def _download_history(self, guild: discord.Guild, channels: list[Any], report_channel: Any = None) -> bool:
        """Dociaga brakujace wiadomosci. Zwraca, czy obylo sie bez bledow.

        Z komendy zawsze cala historie, bo luka moze byc za dowolnie wieloma znanymi. Bez report_channel
        (w nocy) nic nie pisze i czyta kazdy kanal tylko od jego ostatniego pelnego przejrzenia.
        """
        quiet = report_channel is None
        self._downloading.add(guild.id)
        started = time.monotonic()
        added = seen = 0
        broken: list[str] = []
        status = None
        if not quiet:
            try:
                status = await report_channel.send("📥 pobieram historię…")
            except discord.HTTPException:
                pass

        async def progress(text: str) -> None:
            if status is None:
                return
            try:
                await status.edit(content=f"📥 {text}")
            except (discord.HTTPException, AttributeError):
                pass

        try:
            for index, channel in enumerate(channels, 1):
                try:
                    new, read = await self._download_channel(
                        channel, lambda read, i=index, c=channel: progress(
                            f"kanał {i}/{len(channels)} (#{c.name}), przejrzane {seen + read}"
                        ), only_new=quiet,
                    )
                except Exception:
                    log.exception("pobierz: kanal #%s przerwany (gildia=%s)", channel.name, guild.id)
                    broken.append(f"#{channel.name}")
                    continue
                added += new
                seen += read
                await progress(f"kanały {index}/{len(channels)}, przejrzane {seen}, nowe {added}")
        finally:
            self._downloading.discard(guild.id)
            self._corpus.pop(guild.id, None)
            self._seismo.pop(guild.id, None)
        total, first, _ = await self.archive.summary(guild.id)
        since = f", najstarsza z {datetime.fromtimestamp(first, _get_local_tz()):%d.%m.%Y}" if first else ""
        minutes = (time.monotonic() - started) / 60
        log.info("pobierz: gildia=%s przejrzane=%d nowe=%d razem=%d", guild.id, seen, added, total)
        if quiet:
            return not broken
        try:
            await report_channel.send(
                f"📚 archiwum: nowych {added}, razem {total}{since} ({minutes:.0f} min)"
                + (f"\n⚠️ przerwane błędem, puść /pobierz jeszcze raz: {', '.join(broken)}"[:1500] if broken else "")
            )
        except discord.HTTPException:
            log.warning("pobierz: nie da sie wyslac podsumowania", exc_info=True)
        return not broken

    async def _download_channel(
        self, channel: Any, progress: Callable[[int], Awaitable[None]], only_new: bool = False
    ) -> tuple[int, int]:
        added = read = 0
        # do kiedy kanal jest przejrzany w calosci; godzina zapasu na rozjechane zegary
        key, started = f"pobrane:{channel.id}", time.time() - 3600
        done = await self.memory.get_setting(key) if only_new else ""
        after = datetime.fromtimestamp(float(done), timezone.utc) if done else None
        batch: list[ArchivedMessage] = []
        try:
            async for message in channel.history(limit=None, after=after, oldest_first=False):
                read += 1
                row = self._to_archive(message)
                if row is not None:
                    batch.append(row)
                if len(batch) >= 200:
                    added += await self.archive.add(batch)
                    batch = []
                if read % 5000 == 0:
                    await progress(read)
        except discord.Forbidden:
            log.info("pobierz: brak dostepu do #%s", getattr(channel, "name", channel.id))
            return added + await self.archive.add(batch), read
        added += await self.archive.add(batch)
        await self.memory.set_setting(key, str(started))
        return added, read

    async def _start_night_download(self, guild: discord.Guild, now: datetime) -> None:
        """Co kilka dni miedzy 2 a 6 po cichu dociaga brakujace wiadomosci; po bledzie probuje nastepnej nocy."""
        key = f"nocne_pobieranie:{guild.id}"
        if not 2 <= now.hour < 6 or guild.id in self._downloading:
            return
        if f"{now:%Y-%m-%d}" < await self.memory.get_setting(key):
            return

        channels = self._readable_channels(guild)

        async def download() -> None:
            complete = await self._download_history(guild, channels)
            days = _NIGHT_DOWNLOAD_DAYS if complete else 1
            await self.memory.set_setting(key, f"{now + timedelta(days=days):%Y-%m-%d}")

        # osobne zadanie, bo pierwszy raz czyta cala historie, a reszta nocnych spraw nie moze na to czekac
        self._downloading.add(guild.id)
        task = asyncio.create_task(download())
        self._archive_tasks.add(task)
        task.add_done_callback(self._archive_tasks.discard)

    async def _note_voice(self, guild: discord.Guild) -> None:
        """Godzina, w ktorej na jakims kanale glosowym siedza co najmniej trzy osoby."""
        own_id = self.user.id if self.user is not None else 0
        for channel in guild.voice_channels:
            people = [
                user_id for user_id in channel.voice_states
                if user_id != own_id and not getattr(guild.get_member(user_id), "bot", False)
            ]
            if len(people) >= 3:
                await self.archive.add_voice_hour(guild.id, int(time.time() // 3600))
                return

    @tasks.loop(minutes=15)
    async def archive_watchdog(self) -> None:
        now = _now_local()
        for guild in self.guilds:
            try:
                await self._note_voice(guild)
                await self._start_night_download(guild, now)
                # nocny serwer moze pracowac cala dobe, wiec dzienne sprawy ida niezaleznie
                if self._night_window(2, 6) and await self._night_turn():
                    await self._night_jobs(guild, now)
                if POKE_START_HOUR <= now.hour <= POKE_END_HOUR:
                    await self._post_prophecy(guild)
                    await self._publish_science(guild)
                    if self.config.rhythm_enabled:
                        await self._check_rhythm(guild)
            except Exception:
                log.exception("archiwum: zadanie w tle nieudane (gildia=%s)", guild.id)
        # policzone slowa nie wisza w pamieci dluzej niz godzine
        for guild_id, (when, _) in list(self._corpus.items()):
            if time.time() - when > 3600:
                del self._corpus[guild_id]

    @archive_watchdog.before_loop
    async def _before_archive_watchdog(self) -> None:
        await self.wait_until_ready()

    @tracked("nocne zadania")
    async def _night_jobs(self, guild: discord.Guild, now: datetime) -> None:
        """Raz na noc: reguly skryby, slownik, przepowiednia i analizy; nieudane wracaja przy nastepnym obiegu."""
        key, today = f"noc:{guild.id}", f"{now:%Y-%m-%d}"
        if await self.memory.get_setting(key) == today:
            return
        jobs = {
            "gwara": lambda: self._refresh_grammar(guild.id, judge=True),
            "slownik": lambda: self._define_words(guild, background=True),
            "przepowiednia": lambda: self._night_prophecy(guild),
            "analizy": lambda: self._night_analyses(guild),
        }
        if not self.config.scribe_enabled:
            del jobs["gwara"]
        finished = True
        for name, job in jobs.items():
            # kazde zadanie odhacza sie osobno, wiec restart nie gubi reszty ani nie powtarza zrobionych
            if await self.memory.get_setting(f"{key}:{name}") == today:
                continue
            try:
                await job()
            except Exception:
                log.exception("nocne zadania: %s nieudane, sprobuje znowu (gildia=%s)", name, guild.id)
                finished = False
            else:
                await self.memory.set_setting(f"{key}:{name}", today)
        if finished:
            await self.memory.set_setting(key, today)

    def _night_window(self, start: int, end: int) -> bool:
        """Pora na robote w tle: godziny nocnego serwera, a bez niego podane."""
        if self.llm.night is not None:
            return self.llm.night.is_night()
        return start <= _now_local().hour < end

    async def _night_turn(self) -> bool:
        """Nocny serwer odpowiada albo zostala ostatnia godzina i robote przejmuje chmura."""
        night = self.llm.night
        return night is None or await night.ready() or night.last_hour()
