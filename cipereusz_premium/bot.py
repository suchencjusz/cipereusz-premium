from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any
import sys

import discord
from discord.ext import bridge, commands, tasks
from dotenv import load_dotenv

from .config import BotConfig, load_config
from .persona import NIGHT_END_HOUR, NIGHT_START_HOUR, TIMEZONE, get_persona_status
from .llm import GroqService
from .logging_setup import setup_logging
from .memory import MemoryStore
from .tools import create_default_tools
from .voice import VOICE_STACK_AVAILABLE, VoiceSession, contains_trigger

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _get_local_tz() -> ZoneInfo:
    name = os.getenv("TZ", "Europe/Warsaw")

    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


def _now_local() -> datetime:
    return datetime.now(_get_local_tz())


def _truncate_reply(text: str, limit: int) -> str:
    """Ucina tekst do limit znakow, ale na granicy slowa (spacji) zamiast w
    polowie wyrazu - poprzednio safe_reply[:limit] potrafilo urwac slowo w
    polowie, i co gorsza glos mowil caly nieucinany tekst podczas gdy na
    czacie leciala urwana wersja (dwie rozne dlugosci tej samej odpowiedzi).
    Teraz to jest jedyne miejsce ucinania - i tekst, i glos uzywaja wyniku
    tej funkcji, wiec zawsze sie zgadzaja.
    """
    text = text.strip()
    if len(text) <= limit:
        return text

    truncated = text[:limit]
    last_space = truncated.rfind(" ")
    # tnij na spacji tylko jesli nie ucina to za duzo (np. gdy spacja jest
    # blisko konca limitu) - inaczej lepiej twarde ciecie niz urwanie 30%+
    # tekstu
    if last_space > limit * 0.6:
        truncated = truncated[:last_space]

    return truncated.strip()


def _is_image_attachment(attachment: discord.Attachment) -> bool:
    content_type = (attachment.content_type or "").lower()

    if content_type.startswith("image/"):
        return True
    filename = attachment.filename.lower()

    return filename.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"))


_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
_IMAGE_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_NUMERIC_PING_RE = re.compile(r"(?<![\w/])@(\d{6,20})")
_KRANUS_IMAGES_URL = "https://kranus.pro/obrazki.html"


@dataclass(slots=True)
class MessageRecord:
    message_id: int
    channel_id: int
    user_id: str
    username: str
    content: str
    created_at: str


@dataclass(slots=True)
class ToolContext:
    guild_id: int
    channel_id: int
    target_user_id: int
    ping_used: bool = False
    image_used: bool = False


class CipekBot(bridge.Bot):
    def __init__(self, config: BotConfig) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        intents.members = True
        intents.messages = True
        intents.message_content = True

        super().__init__(
            command_prefix="!",
            intents=intents,
            help_command=None,
            max_messages=128,
            member_cache_flags=discord.MemberCacheFlags.none(),
            chunk_guilds_at_startup=False,
        )
        self.config = config
        self.memory = MemoryStore(config.database_path)
        self.tools = create_default_tools()
        self.llm = GroqService(
            api_key=config.groq_api_key,
            chat_model=config.groq_chat_model,
            vision_model=config.groq_vision_model,
            tools=self.tools,
            stt_model=config.groq_stt_model,
        )
        self.recent_messages: dict[int, deque[MessageRecord]] = defaultdict(
            lambda: deque(maxlen=self.config.memory_recent_messages)
        )
        # kolejka wiadomosci oczekujacych na ekstrakcje do teczki - NIE jest
        # ograniczona tak ciasno jak recent_messages (ktore sluzy tylko do
        # budowania krotkiego kontekstu odpowiedzi), zeby nic nie wypadalo
        # z pamieci zanim zdazy zostac przetworzone
        self.pending_memory: dict[int, list[MessageRecord]] = defaultdict(list)
        self.recent_participants: dict[int, deque[tuple[str, str]]] = defaultdict(lambda: deque(maxlen=64))
        self.recent_images: dict[int, deque[str]] = defaultdict(
            lambda: deque(maxlen=self.config.recent_images_max)
        )
        self.last_activity: dict[int, datetime] = {}
        self.last_proactive: dict[int, datetime] = {}
        self.message_counter: dict[int, int] = defaultdict(int)
        self.next_random_ping: dict[int, datetime] = {}
        self._summarize_inflight: set[int] = set()
        self._tool_context: ToolContext | None = None
        self._kranus_cache: list[str] = []
        self._kranus_cache_time: datetime | None = None
        self.voice_sessions: dict[int, VoiceSession] = {}
        self._initialized = False
        self._register_commands()
        self._register_tools()

    def _register_commands(self) -> None:
        @self.bridge_command(name="pomoc", aliases=["komendy", "help"])
        async def pomoc(ctx: bridge.BridgeContext) -> None:
            embed = discord.Embed(title="komendy", color=discord.Color.dark_teal())
            embed.add_field(name="info", value="/pomoc /teczka /api /tryb /dbtest /uczsie /dolacz /wyjdz /eksport /raport", inline=False)
            embed.set_footer(text="dziala tez z prefiksem !")
            await ctx.respond(embed=embed)

        @self.bridge_command(name="teczka", aliases=["db", "baza"])
        async def teczka(ctx: bridge.BridgeContext) -> None:
            if ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            stats = await self.memory.get_stats()
            user_dirt = await self.memory.get_user_dirt_count(str(ctx.author.id))
            embed = discord.Embed(title="teczka", color=discord.Color.dark_teal())
            embed.add_field(name="profile", value=str(stats["profiles"],), inline=True)
            embed.add_field(name="brudy", value=str(stats["dirt"],), inline=True)
            embed.add_field(name="twoje", value=str(user_dirt), inline=True)
            await ctx.respond(embed=embed)

        @self.bridge_command(name="dbtest", aliases=["bazatest", "testdb"])
        async def dbtest(ctx: bridge.BridgeContext) -> None:
            if ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            await ctx.defer(ephemeral=True)
            result = await self.memory.health_check()
            if result.get("ok"):
                message = (
                    f"db ok profile={result.get('profile_ok')} dirt={result.get('dirt_ok')}"
                )
            else:
                message = f"db fail {result.get('error', 'unknown')}"
            await ctx.respond(message, ephemeral=True)

        @self.bridge_command(name="uczsie", aliases=["learn", "historia"])
        async def uczsie(ctx: bridge.BridgeContext) -> None:
            if ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            if ctx.guild is None:
                await ctx.respond("brak gildii", ephemeral=True)
                return
            await ctx.defer(ephemeral=True)

            result = await self._learn_from_channel_history(ctx.channel, limit=1000)
            if result.get("status") == "busy":
                message = "pamiec zajeta sproboj za chwile"
            elif result.get("messages", 0) <= 0:
                message = "brak wiadomosci do nauki"
            else:
                message = (
                    "ok nauczone "
                    f"wiadomosci={result.get('messages')} "
                    f"batch={result.get('batches')} "
                    f"profile={result.get('profiles')} "
                    f"brudy={result.get('dirt')} "
                    f"fail={result.get('failures')}"
                )

            await ctx.respond(message, ephemeral=True)

        @self.bridge_command(name="dolacz", aliases=["join", "wejdz"])
        async def dolacz(ctx: bridge.BridgeContext) -> None:
            if not self.config.voice_enabled:
                await ctx.respond("funkcja glosu jest wylaczona")
                return
            if not VOICE_STACK_AVAILABLE:
                await ctx.respond("brakuje na serwerze bibliotek do glosu (py-cord[voice] / edge-tts)")
                return
            if self.config.voice_admin_only and ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie")
                return
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze")
                return

            author_voice = getattr(ctx.author, "voice", None)
            if author_voice is None or author_voice.channel is None:
                await ctx.respond("wejdz najpierw na kanal glosowy")
                return

            await ctx.defer()

            session = self.voice_sessions.get(ctx.guild.id)
            if session is not None and session.voice_client is not None:
                await session.disconnect()

            session = VoiceSession(self, ctx.guild, ctx.channel.id)
            self.voice_sessions[ctx.guild.id] = session

            try:
                await session.connect(author_voice.channel)
            except Exception as exc:
                log.exception("nie udalo sie dolaczyc do kanalu glosowego na gildii %s", ctx.guild.id)
                self.voice_sessions.pop(ctx.guild.id, None)
                await ctx.respond(f"nie udalo sie dolaczyc: {type(exc).__name__}")
                return

            triggers = "/".join(self.config.voice_trigger_words)
            message = (
                f"jestem na {author_voice.channel.name} - Discord ma teraz obowiazkowe "
                f"szyfrowanie E2EE (DAVE) na kanalach glosowych, ktorego py-cord jeszcze "
                f"nie wspiera przy odbiorze dzwieku, wiec NIE sluchamy kanalu. zamiast tego: "
                f"napisz na tym kanale \"{triggers}\" a odpowiem ci glosem"
            )
            await ctx.respond(message)

        @self.bridge_command(name="wyjdz", aliases=["leave", "rozlacz"])
        async def wyjdz(ctx: bridge.BridgeContext) -> None:
            if ctx.guild is None:
                return

            session = self.voice_sessions.pop(ctx.guild.id, None)
            if session is None or session.voice_client is None:
                await ctx.respond("nie jestem na zadnym kanale")
                return

            await session.disconnect()
            await ctx.respond("no to nara")

        @self.bridge_command(name="api", aliases=["apiinfo", "requests"])
        async def api(ctx: bridge.BridgeContext) -> None:
            stats = self.llm.stats
            embed = discord.Embed(title="api", color=discord.Color.dark_teal())
            embed.add_field(name="chat", value=str(stats.chat_requests), inline=True)
            embed.add_field(name="vision", value=str(stats.vision_requests), inline=True)
            embed.add_field(name="memory", value=str(stats.memory_requests), inline=True)
            embed.add_field(name="stt", value=str(stats.stt_requests), inline=True)
            embed.add_field(name="tts", value=str(stats.tts_requests), inline=True)
            embed.add_field(name="tool", value=str(stats.tool_calls), inline=True)
            embed.add_field(name="fail", value=str(stats.failures), inline=True)
            embed.add_field(name="tokens", value=str(stats.total_tokens), inline=True)
            embed.add_field(name="prompt", value=str(stats.prompt_tokens), inline=True)
            embed.add_field(name="completion", value=str(stats.completion_tokens), inline=True)
            embed.add_field(name="total time", value=f"{stats.total_time:.3f}s", inline=True)
            embed.add_field(name="queue", value=f"{stats.queue_time:.3f}s", inline=True)

            await ctx.respond(embed=embed)

        @self.bridge_command(name="tryb", aliases=["persona", "mode"])
        async def tryb(ctx: bridge.BridgeContext) -> None:
            mode, now_warsaw = get_persona_status()
            embed = discord.Embed(title="tryb", color=discord.Color.dark_teal())
            embed.add_field(name="persona", value=mode, inline=True)
            embed.add_field(name="czas", value=f"{now_warsaw.strftime('%H:%M')} ({TIMEZONE})", inline=True)
            embed.add_field(
                name="harmonogram",
                value=f"noc: {NIGHT_START_HOUR:02d}:00-{NIGHT_END_HOUR - 1:02d}:59 | dzien: {NIGHT_END_HOUR:02d}:00-{NIGHT_START_HOUR - 1:02d}:59",
                inline=False,
            )
            await ctx.respond(embed=embed)

        @self.bridge_command(name="eksport", aliases=["export", "backup"])
        async def eksport(ctx: bridge.BridgeContext) -> None:
            if ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return

            await ctx.defer(ephemeral=True)

            try:
                zip_path = await self._build_export_zip()
            except Exception:
                log.exception("eksport danych nieudany")
                await ctx.respond("eksport sie nie udal, sprawdz logi", ephemeral=True)
                return

            try:
                size = os.path.getsize(zip_path)
                # limit uploadu bota bez boosta serwera to zwykle 25MB, zostawiam margines
                if size > 24 * 1024 * 1024:
                    await ctx.respond(
                        f"eksport gotowy ({size / 1024 / 1024:.1f}MB) ale to za duzo zeby "
                        f"wyslac przez discorda - zabierz go recznie z kontenera: {zip_path}",
                        ephemeral=True,
                    )
                    return

                await ctx.respond(
                    "twoj eksport (baza danych + logi + statystyki api)",
                    file=discord.File(zip_path, filename=os.path.basename(zip_path)),
                    ephemeral=True,
                )
            finally:
                try:
                    os.remove(zip_path)
                except OSError:
                    pass

        @self.bridge_command(name="raport", aliases=["report", "summary"])
        @commands.cooldown(1, 180, commands.BucketType.user)
        async def raport(ctx: bridge.BridgeContext, ilosc=200) -> None:
            """raport z kanalu (ilosc = ile wiadomosci, domyslnie 200)"""
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze", ephemeral=True)
                return

            try:
                ilosc = int(ilosc)
            except (TypeError, ValueError):
                ilosc = 200
            ilosc = max(10, min(500, ilosc))
            await ctx.defer()

            records: list[str] = []
            try:
                async for msg in ctx.channel.history(limit=ilosc, oldest_first=False):
                    if msg.author.bot:
                        continue
                    content = self._normalize_message_content(msg)
                    if not content:
                        continue
                    ts = msg.created_at.strftime("%Y-%m-%d %H:%M")
                    records.append(f"[{ts}] {msg.author.display_name}: {content}")
            except Exception:
                log.exception("raport: blad pobierania historii kanalu")
                await ctx.respond("nie udalo sie pobrac historii kanalu")
                return

            if not records:
                await ctx.respond("brak wiadomosci do raportu")
                return

            # odwroc bo history(oldest_first=False) daje od najnowszych
            records.reverse()
            transcript = "\n".join(records)

            # ogranicz dlugosc transkryptu zeby nie przekroczyc limitu kontekstu
            if len(transcript) > 12000:
                transcript = transcript[-12000:]

            try:
                report_text = await self.llm.generate_report(transcript)
            except Exception:
                log.exception("raport: blad generowania raportu")
                await ctx.respond("nie udalo sie wygenerowac raportu")
                return

            if not report_text:
                await ctx.respond("raport wyszedl pusty, pewnie za malo materialu")
                return

            # discord ma limit 2000 znakow na wiadomosc
            if len(report_text) <= 1990:
                await ctx.respond(report_text)
            else:
                # dziel na chunki po ~1900 znakow na granicy linii
                chunks: list[str] = []
                current = ""
                for line in report_text.split("\n"):
                    if len(current) + len(line) + 1 > 1900:
                        chunks.append(current)
                        current = line
                    else:
                        current = f"{current}\n{line}" if current else line
                if current:
                    chunks.append(current)

                for i, chunk in enumerate(chunks):
                    if i == 0:
                        await ctx.respond(chunk)
                    else:
                        await ctx.channel.send(chunk)

    async def _build_export_zip(self) -> str:
        """Pakuje do jednego zip-a: bezpieczna kopie bazy danych, wszystkie
        pliki logow (glowny + rotowane) oraz krotki info.json ze statystykami.
        Nigdy nie pakuje .env / tokenow / kluczy api.
        """
        export_dir = tempfile.mkdtemp(prefix="cipereusz-export-")
        try:
            db_export_path = os.path.join(export_dir, "database.sqlite3")
            await self.memory.export_to(db_export_path)

            zip_path = os.path.join(tempfile.gettempdir(), f"cipereusz-eksport-{int(time.time())}.zip")
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(db_export_path, arcname="database.sqlite3")

                log_path = Path(self.config.log_file)
                if log_path.parent.exists():
                    for candidate in sorted(log_path.parent.glob(log_path.name + "*")):
                        if candidate.is_file():
                            zf.write(candidate, arcname=f"logs/{candidate.name}")

                stats = self.llm.stats
                info = {
                    "exported_at": _now().isoformat(),
                    "bot_user": str(self.user) if self.user else None,
                    "guild_ids": [guild.id for guild in self.guilds],
                    "api_stats": {
                        "chat_requests": stats.chat_requests,
                        "vision_requests": stats.vision_requests,
                        "memory_requests": stats.memory_requests,
                        "stt_requests": stats.stt_requests,
                        "tts_requests": stats.tts_requests,
                        "tool_calls": stats.tool_calls,
                        "failures": stats.failures,
                        "total_tokens": stats.total_tokens,
                        "prompt_tokens": stats.prompt_tokens,
                        "completion_tokens": stats.completion_tokens,
                    },
                }
                zf.writestr("info.json", json.dumps(info, indent=2, ensure_ascii=False))

            log.info("eksport danych gotowy: %s (%d bajtow)", zip_path, os.path.getsize(zip_path))
            return zip_path
        finally:
            shutil.rmtree(export_dir, ignore_errors=True)

    def _register_tools(self) -> None:
        @self.tools.register(
            name="ping_target",
            description="ping the current target user in the current channel",
            parameters={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        )
        async def ping_target(_args: dict[str, str]) -> str:
            context = self._tool_context

            if context is None:
                return "no_context"
            if context.ping_used:
                return "already_pinged"
            channel = self.get_channel(context.channel_id)
            if channel is None:
                return "no_channel"
            context.ping_used = True

            await channel.send(f"<@{context.target_user_id}>")
            
            return "ok"

        @self.tools.register(
            name="send_image",
            description="send an image or gif to the current channel",
            parameters={
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "enum": ["auto", "kranus", "recent", "url"],
                        "description": "Where to get the image",
                    },
                    "url": {"type": "string", "description": "Direct image URL when source=url"},
                    "caption": {"type": "string", "description": "Optional short caption"},
                    "ping_target": {"type": "boolean", "description": "Ping target user if available"},
                },
                "additionalProperties": False,
            },
        )
        async def send_image(args: dict[str, Any]) -> str:
            context = self._tool_context

            if context is None:
                return "no_context"

            channel = self.get_channel(context.channel_id)
            if channel is None:
                return "no_channel"

            source = str(args.get("source", "auto")).strip().lower() or "auto"
            caption = str(args.get("caption", "")).strip()
            ping_target = bool(args.get("ping_target", False))
            url = ""

            if source == "url":
                url = str(args.get("url", "")).strip()
                if not self._is_image_url(url):
                    return "bad_url"
            else:
                url = await self._pick_image_url(context.guild_id, source=source)

            if not url:
                return "no_image"

            content = url
            if caption:
                content = f"{caption} {url}".strip()
            if ping_target:
                content = f"<@{context.target_user_id}> {content}"

            await channel.send(content)
            context.image_used = True

            return "ok"

    async def setup_hook(self) -> None:
        # UWAGA: py-cord (w odroznieniu od discord.py 2.0+) najwyrazniej NIE
        # wola tego hooka wcale - std. baza danych nigdy sie nie otwierala
        # (AssertionError: self._connection is not None wszedzie). Dlatego
        # cala inicjalizacja jest w _initialize(), wolanym idempotentnie
        # zarowno stad (na wypadek gdyby jednak zadzialalo) jak i z on_ready
        # (ktore na pewno sie odpali).
        await self._initialize()

    async def _initialize(self) -> None:
        if self._initialized:
            return
        self._initialized = True

        await self.memory.open()

        self.idle_watchdog.start()
        self.random_ping_watchdog.start()

        await self.sync_commands()

    async def close(self) -> None:
        self.idle_watchdog.cancel()
        self.random_ping_watchdog.cancel()

        for session in list(self.voice_sessions.values()):
            try:
                await session.disconnect()
            except Exception:
                log.exception("blad przy rozlaczaniu sesji glosowej podczas zamykania bota")
        self.voice_sessions.clear()

        await self.memory.close()
        await super().close()

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return

        session = self.voice_sessions.get(member.guild.id)
        if session is None or session.voice_client is None:
            return

        channel = getattr(session.voice_client, "channel", None)
        if channel is None:
            return

        humans = [m for m in channel.members if not m.bot]
        if not humans:
            log.info("voice: kanal opustoszal, opuszczam (gildia=%s)", member.guild.id)
            await session.disconnect()
            self.voice_sessions.pop(member.guild.id, None)

    async def on_ready(self) -> None:
        print(f"logged in as {self.user}")
        await self._initialize()

    async def on_message(self, message: discord.Message) -> None:
        if message.guild is not None:
            self._track_images(message)


        if message.author.bot:
            if self.user is None or message.author.id == self.user.id:
                return
            should_reply = self.user.mentioned_in(message)
            if not should_reply:
                should_reply = await self._is_reply_to_self(message)
            if should_reply:
                await self._reply_to_mention(message)
            return

        voice_speak_session: VoiceSession | None = None

        if message.guild is not None:
            guild_id = message.guild.id
            self.last_activity[guild_id] = _now()
            uid = sys.intern(str(message.author.id))
            self.recent_participants[guild_id].append((uid, message.author.display_name))
            normalized_content = self._normalize_message_content(message)
            # ograniczenie dlugosci contentu w rekordzie - discord pozwala 4000
            # znakow, ale pending_memory trzyma setki rekordow; do kontekstu
            # i ekstrakcji pamieci wystarczy 500 znakow
            if len(normalized_content) > 500:
                normalized_content = normalized_content[:500]
            record = MessageRecord(
                message_id=message.id,
                channel_id=message.channel.id,
                user_id=uid,
                username=message.author.display_name,
                content=normalized_content,
                created_at=_now().isoformat(),
            )
            
            self.recent_messages[guild_id].append(record)
            self.pending_memory[guild_id].append(record)

            self.message_counter[guild_id] = (self.message_counter[guild_id] + 1) % 1_000_000
            if self.message_counter[guild_id] % self.config.memory_batch_size == 0:
                asyncio.create_task(self._summarize_recent_messages(guild_id))

            voice_session = self.voice_sessions.get(guild_id)
            if (
                voice_session is not None
                and voice_session.voice_client is not None
                and voice_session.channel is not None
                and message.channel.id == voice_session.text_channel_id
                and normalized_content
                and contains_trigger(normalized_content, self.config.voice_trigger_words)
            ):
                author_voice_state = getattr(message.author, "voice", None)
                author_channel = getattr(author_voice_state, "channel", None)
                if author_channel is not None and author_channel.id == voice_session.channel.id:
                    voice_speak_session = voice_session
                else:
                    log.info(
                        "voice: %s napisal slowo-klucz ale nie jest na kanale glosowym, nie mowie",
                        message.author.display_name,
                    )

        if message.content and str(message.content).startswith(self.command_prefix):
            await self.process_commands(message)
            return

        if message.guild is not None and message.attachments:
            image_attachment = next((attachment for attachment in message.attachments if _is_image_attachment(attachment)), None)
            if image_attachment is not None and self.user is not None and self.user.mentioned_in(message):
                await self._reply_with_vision(message, image_attachment)
                return

        if self.user is not None and self.user.mentioned_in(message):
            await self._reply_to_mention(message, voice_session=voice_speak_session)
            return

        if voice_speak_session is not None:
            await self._reply_to_mention(message, voice_session=voice_speak_session)
            return

        if message.guild is not None and random.random() < self.config.random_reply_chance:
            # losowe wtracanie sie tylko na dedykowanym kanale
            if self.config.random_channel_id and message.channel.id != self.config.random_channel_id:
                pass
            else:
                await self._random_interruption(message)

        await self.process_commands(message)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return

        if isinstance(error, commands.CommandOnCooldown):
            retry_after = max(1, int(error.retry_after))
            await ctx.send(f"spokojnie, za {retry_after}s")
            return
        
        await super().on_command_error(ctx, error)

    async def on_application_command_error(
        self, ctx: discord.ApplicationContext, error: discord.DiscordException
    ) -> None:
        if isinstance(error, commands.CommandOnCooldown):
            retry_after = max(1, int(error.retry_after))
            await ctx.respond(f"spokojnie, za {retry_after}s", ephemeral=True)
            return

        log.exception("blad w komendzie slash %s", getattr(ctx.command, "name", "?"), exc_info=error)

    async def _build_user_memory_context(self, user_id: str, discord_name: str) -> str:
        user_memory = await self.memory.get_user_memory(user_id)
        
        if user_memory is None:
            return f"cel: {discord_name}\nbraki w teczce"

        dirt = " | ".join(user_memory.dirt) if user_memory.dirt else "brak brudow"
        
        return (
            f"cel: {user_memory.discord_name}\n"
            f"general vibe: {user_memory.general_vibe}\n"
            f"brudy: {dirt}"
        )

    def _recent_context(self, guild_id: int, limit: int = 8) -> str:
        records = list(self.recent_messages[guild_id])[-limit:]
        
        if not records:
            return ""
        
        return "\n".join(f"{record.username}: {record.content}" for record in records if record.content)

    async def _reply_to_mention(
        self, message: discord.Message, *, voice_session: "VoiceSession | None" = None
    ) -> None:
        guild_id = message.guild.id if message.guild is not None else 0
      
        async with message.channel.typing():
            tool_context = ToolContext(
                guild_id=guild_id,
                channel_id=message.channel.id,
                target_user_id=message.author.id,
            )
            self._tool_context = tool_context
            try:
                memory_context = await self._build_user_memory_context(str(message.author.id), message.author.display_name)
                recent_context = self._recent_context(guild_id)
                normalized_content = self._normalize_message_content(message)
                system_prompt = self.llm.build_system_prompt(
                    memory_context=(
                        f"{memory_context}\n\n"
                        f"ostatni kanal:\n{recent_context}"
                        if recent_context
                        else memory_context
                    )
                )
                user_prompt = (
                    "odpisz krotko z humorem dobierz ton do sytuacji "
                    "czasem zlosliwie ale bez ciaglego bluzgania "
                    "jesli jest obrazek uwzglednij go a jak pasuje wrzuc gif\n\n"
                    f"{normalized_content}"
                )
                image_bytes = await self._first_image_bytes(message)
                if image_bytes is not None:
                    reply = await self.llm.analyze_image(
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        image_bytes=image_bytes,
                    )
                else:
                    reply = await self.llm.generate_reply(
                        model=self.config.groq_chat_model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        temperature=0.85,
                        max_tokens=160,
                    )
            finally:
                self._tool_context = None

        if tool_context.ping_used:
            return
   
        safe_reply = discord.utils.escape_mentions(reply)
        safe_reply = _truncate_reply(safe_reply, self.config.mention_reply_limit)
   
        await message.reply(safe_reply, mention_author=False)

        # ta sama, JUZ UCIETA tresc idzie na glos - wczesniej glos mowil caly
        # nieucinany "reply" podczas gdy na czacie leciala krotsza wersja,
        # przez co bot mowil wiecej niz napisal
        if voice_session is not None and voice_session.voice_client is not None:
            asyncio.create_task(voice_session.speak(safe_reply))

        if not tool_context.image_used:
            await self._maybe_send_image_reply(message, guild_id, chance=self.config.image_reply_chance)

    async def _reply_with_vision(self, message: discord.Message, attachment: discord.Attachment) -> None:
        guild_id = message.guild.id if message.guild is not None else 0
     
        async with message.channel.typing():
            tool_context = ToolContext(
                guild_id=guild_id,
                channel_id=message.channel.id,
                target_user_id=message.author.id,
            )
            self._tool_context = tool_context
            try:
                memory_context = await self._build_user_memory_context(str(message.author.id), message.author.display_name)
                recent_context = self._recent_context(guild_id)
                system_prompt = self.llm.build_system_prompt(
                    memory_context=(
                        f"{memory_context}\n\n"
                        f"ostatni kanal:\n{recent_context}"
                        if recent_context
                        else memory_context
                    )
                )
                image_bytes = await attachment.read()
                reply = await self.llm.analyze_image(
                    system_prompt=system_prompt,
                    user_prompt="skomentuj obrazek krotko z humorem nie zawsze zlosliwie",
                    image_bytes=image_bytes,
                )
            finally:
                self._tool_context = None
    
        if tool_context.ping_used:
            return
    
        safe_reply = discord.utils.escape_mentions(reply)
        safe_reply = _truncate_reply(safe_reply, self.config.mention_reply_limit)
    
        await message.reply(safe_reply, mention_author=False)

    async def _random_interruption(self, message: discord.Message) -> None:
        guild_id = message.guild.id if message.guild is not None else 0
        recent_context = self._recent_context(guild_id)
      
        if not recent_context:
            return
      
        tool_context = ToolContext(
            guild_id=guild_id,
            channel_id=message.channel.id,
            target_user_id=message.author.id,
        )
        self._tool_context = tool_context
      
        try:
            memory_context = await self._build_user_memory_context(str(message.author.id), message.author.display_name)
            system_prompt = self.llm.build_system_prompt(
                memory_context=(
                    f"{memory_context}\n\n"
                    f"ostatni kanal:\n{recent_context}"
                    if recent_context
                    else memory_context
                )
            )
            reply = await self.llm.generate_reply(
                model=self.config.groq_chat_model,
                system_prompt=system_prompt,
                user_prompt=(
                    "wtrac sie krotko do rozmowy dobierz humor do kontekstu "
                    "nie zawsze wulgarnie i jesli pasuje uzyj pamieci "
                    "mozesz tez wrzucic gif"
                ),
                temperature=0.95,
                max_tokens=40,
                enable_tools=True,
            )
        finally:
            self._tool_context = None
      
        if message.guild is not None and message.guild.me is not None:
            if message.channel.permissions_for(message.guild.me).send_messages:
                if tool_context.ping_used:
                    return

                safe_reply = discord.utils.escape_mentions(reply)
                
                await message.channel.send(safe_reply)

                if not tool_context.image_used:
                    await self._maybe_send_image_message(
                        message.channel,
                        guild_id,
                        chance=self.config.image_reply_chance,
                    )

    def _record_time(self, record: MessageRecord) -> datetime | None:
        try:
            return datetime.fromisoformat(record.created_at)
        except ValueError:
            return None

    def _recent_records(self, guild_id: int, since: datetime) -> list[MessageRecord]:
        records: list[MessageRecord] = []

        for record in self.recent_messages[guild_id]:

            if not record.content:
                continue

            record_time = self._record_time(record)

            if record_time is None or record_time < since:
                continue

            records.append(record)

        return records

    def _pick_recent_participant(self, guild_id: int, since: datetime) -> MessageRecord | None:
        current_bot_id = str(self.user.id) if self.user else ""
        records = self._recent_records(guild_id, since)

        if not records:
            return None

        latest_by_user: dict[str, MessageRecord] = {}

        for record in records:
            if record.user_id == current_bot_id:
                continue
            existing = latest_by_user.get(record.user_id)
            if existing is None:
                latest_by_user[record.user_id] = record
                continue
            existing_time = self._record_time(existing)
            record_time = self._record_time(record)
            if record_time is not None and existing_time is not None and record_time > existing_time:
                latest_by_user[record.user_id] = record

        if not latest_by_user:
            return None

        return random.choice(list(latest_by_user.values()))

    def _resolve_ping_channel(
        self,
        guild: discord.Guild,
        fallback: discord.abc.Messageable | None,
        preferred_channel_id: int,
    ) -> discord.abc.Messageable | None:
        channel = self.get_channel(preferred_channel_id) if preferred_channel_id else None

        if channel is None:
            channel = fallback

        if channel is None:
            return None

        me = guild.me
        if me is not None and hasattr(channel, "permissions_for"):
            if not channel.permissions_for(me).send_messages:
                return None

        return channel

    async def _maybe_ping_allowed_bot(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable | None,
    ) -> bool:
        bot_id = self.config.allowed_bot_id

        if not bot_id:
            return False
        if self.config.allowed_bot_ping_chance <= 0:
            return False
        if random.random() >= self.config.allowed_bot_ping_chance:
            return False
        if guild.get_member(bot_id) is None:
            return False

        resolved_channel = self._resolve_ping_channel(guild, channel, 0)
        if resolved_channel is None:
            return False

        await resolved_channel.send(f"<@{bot_id}>")

        return True

    def _next_random_time(self, base: datetime) -> datetime:
        min_seconds = self.config.random_ping_min_seconds
        max_seconds = self.config.random_ping_max_seconds
        start_hour = self.config.random_ping_start_hour
        end_hour = self.config.random_ping_end_hour

        delay_seconds = random.uniform(min_seconds, max_seconds)
        candidate = base + timedelta(seconds=delay_seconds)

        if start_hour <= candidate.hour <= end_hour:
            return candidate

        next_day = candidate.date()

        if candidate.hour > end_hour:
            next_day = (candidate + timedelta(days=1)).date()

        base_tz = base.tzinfo or timezone.utc
        start = datetime.combine(next_day, datetime.min.time(), tzinfo=base_tz)
        window_start = start.replace(hour=start_hour)
        window_length_seconds = max(3600, (end_hour - start_hour + 1) * 3600)

        return window_start + timedelta(seconds=delay_seconds % window_length_seconds)

    async def _run_random_ping(self, guild: discord.Guild | None, channel: discord.abc.Messageable | None) -> None:
        if guild is None:
            return

        now = _now()
        recent_window = timedelta(minutes=30)
        target_record = self._pick_recent_participant(guild.id, now - recent_window)
        if target_record is None:
            return

        resolved_channel = self._resolve_ping_channel(guild, channel, target_record.channel_id)
        if resolved_channel is None:
            return

        image_sent = await self._maybe_send_image_message(
            resolved_channel,
            guild.id,
            chance=self.config.random_image_chance,
            ping_user_id=target_record.user_id,
        )
        if image_sent:
            return

        await resolved_channel.send(f"<@{target_record.user_id}>")

    @tasks.loop(seconds=60)
    async def random_ping_watchdog(self) -> None:
        now = _now_local()

        if not self.config.random_ping_enabled:
            return

        start_hour = self.config.random_ping_start_hour
        end_hour = self.config.random_ping_end_hour
        if not (start_hour <= now.hour <= end_hour):
            return
       
        for guild in self.guilds:
            if guild.id not in self.next_random_ping:
                self.next_random_ping[guild.id] = self._next_random_time(now)
                continue
            if now < self.next_random_ping[guild.id]:
                continue
            # wymuszenie dedykowanego kanalu zamiast losowego
            if self.config.random_channel_id:
                channel = self.get_channel(self.config.random_channel_id)
            else:
                channel = self._pick_text_channel(guild)
            try:
                pinged = await self._maybe_ping_allowed_bot(guild, channel)
                if not pinged:
                    await self._run_random_ping(guild, channel)
            except Exception:
                pass
            self.next_random_ping[guild.id] = self._next_random_time(now)

    @random_ping_watchdog.before_loop
    async def _before_random_ping_watchdog(self) -> None:
        await self.wait_until_ready()

    async def _first_image_bytes(self, message: discord.Message) -> bytes | None:
        for attachment in message.attachments:
            if _is_image_attachment(attachment):
                return await attachment.read()

        for url in self._collect_message_image_urls(message):
            image_bytes = await self._fetch_image_bytes(url)
            if image_bytes is not None:
                return image_bytes
        return None

    def _trim_pending_memory(self, guild_id: int) -> None:
        cap = self.config.memory_pending_cap
        records = self.pending_memory.get(guild_id, [])
        if len(records) > cap:
            dropped = len(records) - cap
            log.warning(
                "teczka: kolejka pamieci dla gildii %s przekroczyla limit (%d), "
                "odrzucam %d najstarszych wiadomosci",
                guild_id, cap, dropped,
            )
            self.pending_memory[guild_id] = records[-cap:]

    async def _summarize_recent_messages(self, guild_id: int) -> int:
        if guild_id in self._summarize_inflight:
            return 0
        self._summarize_inflight.add(guild_id)

        try:
            records = list(self.pending_memory.get(guild_id, []))
            usable = [record for record in records if record.content]

            if len(usable) < 4:
                return 0

            transcript = "\n".join(
                f"user_id={record.user_id} name={record.username} text={record.content}"
                for record in usable
            )

            try:
                payload = await self.llm.extract_memory(transcript)
            except Exception:
                # NIE czyscimy kolejki - wiadomosci zostaja i zostana ponowione
                # przy nastepnej partii, zamiast bezpowrotnie przepasc
                log.warning(
                    "teczka: ekstrakcja nieudana dla gildii %s, zachowuje %d wiadomosci do ponowienia",
                    guild_id, len(records),
                )
                self._trim_pending_memory(guild_id)
                return 0

            profiles_added, dirt_added = await self._apply_memory_payload(payload)
            log.info(
                "teczka: gildia=%s przetworzono=%d profile=%d brudy=%d",
                guild_id, len(records), profiles_added, dirt_added,
            )

            # dopiero po sukcesie czyscimy przetworzona partie
            self.pending_memory[guild_id].clear()

            return len(records)
        finally:
            self._summarize_inflight.discard(guild_id)

    @tasks.loop(seconds=60)
    async def idle_watchdog(self) -> None:
        now = _now()
     
        for guild in self.guilds:
            if guild.id not in self.last_activity:
                continue
            if (now - self.last_activity[guild.id]).total_seconds() < self.config.idle_seconds:
                continue
            if (now - self.last_proactive.get(guild.id, datetime.fromtimestamp(0, tz=timezone.utc))).total_seconds() < self.config.idle_seconds:
                continue

            target = self._pick_active_participant(guild.id)
            if target is None:
                continue
            # wymuszenie dedykowanego kanalu zamiast losowego
            if self.config.random_channel_id:
                channel = self.get_channel(self.config.random_channel_id)
            else:
                channel = self._pick_text_channel(guild)
            if channel is None:
                continue

            memory_context = await self._build_user_memory_context(target[0], target[1])
            recent_context = self._recent_context(guild.id)
            system_prompt = self.llm.build_system_prompt(
                memory_context=(
                    f"{memory_context}\n\n"
                    f"ostatni kanal:\n{recent_context}"
                    if recent_context
                    else memory_context
                )
            )
            tool_context = None
            try:
                target_user_id = int(target[0])
                tool_context = ToolContext(
                    guild_id=guild.id,
                    channel_id=channel.id,
                    target_user_id=target_user_id,
                )
            except Exception:
                tool_context = None

            if tool_context is not None:
                self._tool_context = tool_context

            try:
                reply = await self.llm.generate_reply(
                    model=self.config.groq_chat_model,
                    system_prompt=system_prompt,
                    user_prompt=(
                        f"zaczep uzytkownika @{target[1]} krotko "
                        "dobierz humor do sytuacji nie zawsze wulgarnie "
                        "mozna tez wrzucic gif"
                    ),
                    temperature=1.0,
                    max_tokens=28,
                    enable_tools=True,
                )
            except Exception:
                continue
            finally:
                if tool_context is not None:
                    self._tool_context = None
            
            safe_reply = discord.utils.escape_mentions(reply)
            
            await channel.send(f"<@{target[0]}> {safe_reply}")
            
            self.last_proactive[guild.id] = now

    @idle_watchdog.before_loop
    async def _before_idle_watchdog(self) -> None:
        await self.wait_until_ready()

    def _pick_active_participant(self, guild_id: int) -> tuple[str, str] | None:
        current_bot_id = self.user.id if self.user else 0
        participants = [participant for participant in self.recent_participants[guild_id] if participant[0] != str(current_bot_id)]
        
        if not participants:
            return None
        
        return random.choice(participants)

    def _pick_text_channel(self, guild: discord.Guild):
        me = guild.me
  
        if me is None:
            return None
  
        channels = [channel for channel in guild.text_channels if channel.permissions_for(me).send_messages]
  
        if not channels:
            return None
        return random.choice(channels)

    def _normalize_message_content(self, message: discord.Message) -> str:
        content = (message.clean_content or message.content or "").strip()
        return self._replace_numeric_mentions(content, message.guild)

    def _replace_numeric_mentions(self, content: str, guild: discord.Guild | None) -> str:
        if not content:
            return ""
        if guild is None:
            return content

        def _replace(match: re.Match[str]) -> str:
            user_id = match.group(1)
            try:
                member = guild.get_member(int(user_id))
            except Exception:
                member = None
            if member is not None:
                return f"@{member.display_name}({user_id})"
            return f"@{user_id}"

        return _NUMERIC_PING_RE.sub(_replace, content)

    def _track_images(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        for url in self._collect_message_image_urls(message):
            self._remember_image(message.guild.id, url)

    def _remember_image(self, guild_id: int, url: str) -> None:
        if not url:
            return
        if not self._is_image_url(url):
            return
        cache = self.recent_images[guild_id]
        if url in cache:
            return
        cache.append(url)

    def _collect_message_image_urls(self, message: discord.Message) -> list[str]:
        urls: list[str] = []

        for attachment in message.attachments:
            if _is_image_attachment(attachment):
                urls.append(attachment.url)

        if message.content:
            urls.extend(self._extract_image_urls(message.content))

        for embed in message.embeds:
            image_url = getattr(getattr(embed, "image", None), "url", None)
            if image_url:
                urls.append(image_url)
            thumb_url = getattr(getattr(embed, "thumbnail", None), "url", None)
            if thumb_url:
                urls.append(thumb_url)

        deduped = list(dict.fromkeys(urls))
        return [url for url in deduped if self._is_image_url(url)]

    def _extract_image_urls(self, text: str) -> list[str]:
        if not text:
            return []
        urls: list[str] = []
        for match in _IMAGE_URL_RE.finditer(text):
            url = match.group(0).rstrip(")].,!?\"'")
            if self._is_image_url(url):
                urls.append(url)
        return list(dict.fromkeys(urls))

    def _is_image_url(self, url: str) -> bool:
        if not url:
            return False
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            return False
        path = parsed.path.lower()
        if any(path.endswith(ext) for ext in _IMAGE_EXTENSIONS):
            return True
        if "discordapp" in parsed.netloc:
            qs = urllib.parse.parse_qs(parsed.query)
            fmt = (qs.get("format", [""])[0] or "").lower()
            if fmt in {"png", "jpg", "jpeg", "gif", "webp"}:
                return True
        return False

    async def _fetch_image_bytes(self, url: str) -> bytes | None:
        if not self._is_image_url(url):
            return None

        max_bytes = self.config.max_image_bytes

        def _fetch() -> bytes | None:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Linux; DiscordBot)"},
            )
            with urllib.request.urlopen(req, timeout=10) as response:
                content_type = str(response.headers.get("Content-Type", "")).lower()
                if content_type and not content_type.startswith("image/"):
                    return None
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    return None
                return data

        try:
            return await asyncio.to_thread(_fetch)
        except Exception:
            return None

    async def _get_kranus_images(self) -> list[str]:
        now = _now()
        cache_age = timedelta(minutes=30)

        if self._kranus_cache and self._kranus_cache_time:
            if now - self._kranus_cache_time < cache_age:
                return self._kranus_cache

        def _fetch() -> str:
            req = urllib.request.Request(
                _KRANUS_IMAGES_URL,
                headers={"User-Agent": "Mozilla/5.0 (Linux; DiscordBot)"},
            )
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.read().decode("utf-8", errors="ignore")

        try:
            html_text = await asyncio.to_thread(_fetch)
        except Exception:
            return self._kranus_cache

        urls: list[str] = [
            f"https://kranus.pro/fotki/{index}.gif" for index in range(1, 76)
        ]
        for match in re.findall(r"(?:src|href)=[\"']([^\"']+)[\"']", html_text, flags=re.IGNORECASE):
            candidate = urllib.parse.urljoin(_KRANUS_IMAGES_URL, match)
            if self._is_image_url(candidate):
                urls.append(candidate)

        urls = list(dict.fromkeys(urls))[:150]
        if urls:
            self._kranus_cache = urls
            self._kranus_cache_time = now

        return self._kranus_cache

    async def _pick_image_url(self, guild_id: int, source: str = "auto") -> str:
        source = (source or "auto").lower()

        if source == "recent":
            recent = list(self.recent_images[guild_id])
            return random.choice(recent) if recent else ""

        if source == "kranus":
            kranus = await self._get_kranus_images()
            return random.choice(kranus) if kranus else ""

        if source == "auto":
            recent = list(self.recent_images[guild_id])
            kranus = await self._get_kranus_images()
            if recent and (not kranus or random.random() < 0.6):
                return random.choice(recent)
            if kranus:
                return random.choice(kranus)
            if recent:
                return random.choice(recent)

        return ""

    async def _maybe_send_image_reply(
        self,
        message: discord.Message,
        guild_id: int,
        *,
        chance: float,
    ) -> bool:
        return await self._maybe_send_image_message(
            message.channel,
            guild_id,
            chance=chance,
            reply_to=message,
        )

    async def _maybe_send_image_message(
        self,
        channel: discord.abc.Messageable,
        guild_id: int,
        *,
        chance: float,
        ping_user_id: str | int | None = None,
        reply_to: discord.Message | None = None,
        source: str = "auto",
        caption: str = "",
    ) -> bool:
        if chance <= 0 or random.random() >= chance:
            return False

        url = await self._pick_image_url(guild_id, source=source)
        if not url:
            return False

        content = url
        if caption:
            content = f"{caption} {url}".strip()
        if ping_user_id is not None:
            content = f"<@{ping_user_id}> {content}"

        if reply_to is not None:
            await reply_to.reply(content, mention_author=False)
        else:
            await channel.send(content)

        if self._tool_context is not None:
            self._tool_context.image_used = True

        return True

    async def _is_reply_to_self(self, message: discord.Message) -> bool:
        if self.user is None:
            return False
        if message.reference is None or message.reference.message_id is None:
            return False
        resolved = message.reference.resolved
        if isinstance(resolved, discord.Message):
            return resolved.author.id == self.user.id
        try:
            referenced = await message.channel.fetch_message(message.reference.message_id)
        except Exception:
            return False
        return referenced.author.id == self.user.id

    async def _apply_memory_payload(self, payload: dict[str, Any]) -> tuple[int, int]:
        profiles_added = 0
        dirt_added = 0

        for profile in payload.get("profiles", []):
            user_id = str(profile.get("user_id", "")).strip()
            discord_name = str(profile.get("discord_name", "")).strip()
            general_vibe = str(profile.get("general_vibe", "")).strip()
            if user_id and discord_name and general_vibe:
                try:
                    await self.memory.upsert_profile(user_id, discord_name, general_vibe)
                except Exception:
                    continue
                profiles_added += 1

        for dirt in payload.get("dirt", []):
            user_id = str(dirt.get("user_id", "")).strip()
            memory_text = str(dirt.get("memory_text", "")).strip()
            if user_id and memory_text:
                try:
                    await self.memory.add_dirt(user_id, memory_text)
                except Exception:
                    continue
                dirt_added += 1

        return profiles_added, dirt_added

    def _build_memory_batches(
        self,
        records: list[MessageRecord],
        max_chars: int = 6000,
        max_lines: int = 120,
    ) -> list[str]:
        batches: list[str] = []
        lines: list[str] = []
        size = 0

        for record in records:
            if not record.content:
                continue
            line = f"user_id={record.user_id} name={record.username} text={record.content}"
            if lines and (size + len(line) + 1 > max_chars or len(lines) >= max_lines):
                batches.append("\n".join(lines))
                lines = []
                size = 0
            lines.append(line)
            size += len(line) + 1

        if lines:
            batches.append("\n".join(lines))

        return batches

    async def _learn_from_channel_history(
        self,
        channel: discord.abc.Messageable,
        limit: int = 1000,
    ) -> dict[str, int | str]:
        guild_id = getattr(getattr(channel, "guild", None), "id", 0)
        if guild_id in self._summarize_inflight:
            return {"messages": 0, "batches": 0, "profiles": 0, "dirt": 0, "failures": 0, "status": "busy"}

        self._summarize_inflight.add(guild_id)

        records: list[MessageRecord] = []
        try:
            async for msg in channel.history(limit=limit, oldest_first=True):
                if msg.author.bot:
                    continue
                content = self._normalize_message_content(msg)
                if not content:
                    continue
                records.append(
                    MessageRecord(
                        message_id=msg.id,
                        channel_id=msg.channel.id,
                        user_id=str(msg.author.id),
                        username=msg.author.display_name,
                        content=content,
                        created_at=_now().isoformat(),
                    )
                )

            if not records:
                return {"messages": 0, "batches": 0, "profiles": 0, "dirt": 0, "failures": 0}

            batches = self._build_memory_batches(records)
            failures = 0
            total_profiles = 0
            total_dirt = 0

            for transcript in batches:
                try:
                    payload = await self.llm.extract_memory(transcript)
                except Exception:
                    failures += 1
                    continue
                profiles_added, dirt_added = await self._apply_memory_payload(payload)
                total_profiles += profiles_added
                total_dirt += dirt_added

            return {
                "messages": len(records),
                "batches": len(batches),
                "profiles": total_profiles,
                "dirt": total_dirt,
                "failures": failures,
            }
        finally:
            self._summarize_inflight.discard(guild_id)


def run_bot() -> None:
    load_dotenv()
    config = load_config()
    setup_logging(config.log_level, config.log_file)
    bot = CipekBot(config)
    # uwaga: py-cord (w odroznieniu od discord.py 2.4+) nie ma parametru
    # log_handler w run()/start() - logowanie mamy juz skonfigurowane wyzej
    # przez setup_logging(), wiec po prostu nie przekazujemy nic dodatkowego
    bot.run(config.discord_token)
