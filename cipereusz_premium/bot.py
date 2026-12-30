"""Rdzen bota: start, zamykanie i zdarzenia discorda. Komendy i reszta funkcji sa w features/."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import sys
import time
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path

import discord
from discord.ext import bridge, commands, tasks
from dotenv import load_dotenv

from . import anomaly, life, parallel, seismo, words
from .archive import Archive
from .config import BotConfig, load_config
from .gallery import Gallery
from .jobs import Jobs
from .llm import GroqService
from .logging_setup import setup_logging
from .memory import MemoryStore, MessageRecord
from .night import NightModel
from .persona import force_mode
from .poster import Posters
from .search import Embedder, SearchIndex
from .stt import SpeechToText, addresses_bot, tells_to_leave
from .text import ChatTurn, worth_learning
from .tools import create_default_tools
from .tts import TextToSpeech
from .voice import VoiceSession
from .voicelog import VoiceLog
from .features.common import _now, _now_local
from .features.admin import AdminMixin
from .features.analysis import AnalysisMixin
from .features.anomaly import AnomalyMixin
from .features.archive import ArchiveMixin
from .features.chain import ChainMixin
from .features.character import CharacterMixin, Talk
from .features.chat import ChatMixin
from .features.cosmos import CosmosMixin
from .features.court import CourtMixin
from .features.double import DoubleMixin
from .features.echo import EchoMixin
from .features.epidemic import EpidemicMixin
from .features.evolution import EvolutionMixin
from .features.gifs import GifsMixin
from .features.ideas import IdeasMixin
from .features.images import ImagesMixin
from .features.journeys import JourneysMixin
from .features.language import LanguageMixin
from .features.life import LifeMixin
from .features.memes import MemesMixin
from .features.memory import MemoryMixin
from .features.parallel import ParallelMixin
from .features.pings import PingsMixin
from .features.poster import PosterMixin, PosterView
from .features.prophecy import ProphecyMixin
from .features.radio import RadioMixin
from .features.report import ReportMixin
from .features.reminders import RemindersMixin
from .features.reposts import RepostsMixin
from .features.rhythm import RhythmMixin
from .features.science import ScienceMixin
from .features.seance import SeanceMixin
from .features.search import SearchMixin
from .features.seismo import SeismoMixin
from .features.slang import SlangMixin
from .features.stats import StatsMixin
from .features.status import StatusMixin
from .features.symbiosis import SymbiosisMixin
from .features.tools import ToolsMixin
from .features.voice import _BYE, VoiceMixin
from .features.voicelog import VoiceLogMixin
from .features.wreck import WreckMixin, WreckView

log = logging.getLogger(__name__)

# co ile sekund ponawia nieudany start
_START_RETRY_SECONDS = 60


class CipekBot(
    AdminMixin,
    ChatMixin,
    CharacterMixin,
    MemoryMixin,
    VoiceMixin,
    VoiceLogMixin,
    RadioMixin,
    CourtMixin,
    IdeasMixin,
    StatusMixin,
    ArchiveMixin,
    SlangMixin,
    ProphecyMixin,
    SeanceMixin,
    SearchMixin,
    RhythmMixin,
    ScienceMixin,
    SeismoMixin,
    EchoMixin,
    CosmosMixin,
    DoubleMixin,
    EpidemicMixin,
    SymbiosisMixin,
    ChainMixin,
    JourneysMixin,
    AnalysisMixin,
    ImagesMixin,
    LanguageMixin,
    MemesMixin,
    AnomalyMixin,
    EvolutionMixin,
    GifsMixin,
    LifeMixin,
    ParallelMixin,
    PingsMixin,
    PosterMixin,
    RemindersMixin,
    ReportMixin,
    RepostsMixin,
    StatsMixin,
    ToolsMixin,
    WreckMixin,
    bridge.Bot,
):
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
            # tylko osoby z kanalow glosowych: bez tego rozmowca na glosie jest samym id, bez nicku
            member_cache_flags=discord.MemberCacheFlags(voice=True, joined=False),
            chunk_guilds_at_startup=False,
        )
        self.config = config
        self.memory = MemoryStore(config.database_path)
        self.gallery = Gallery(self.memory, config.images_dir, config.images_max_bytes)
        # pomiary obrazkow z ostatniego tygodnia: gildia -> numer obrazka -> wyglad
        self._looks: dict[int, dict[int, anomaly.Look | None]] = {}
        self._archive_tasks: set[asyncio.Task] = set()
        self._describe_after = 0.0
        self._archive_slots = asyncio.Semaphore(2)
        self.tools = create_default_tools()
        self.llm = GroqService(
            api_key=config.groq_api_key,
            chat_model=config.groq_chat_model,
            vision_model=config.groq_vision_model,
            tools=self.tools,
            stt_model=config.groq_stt_model,
            fallback_model=config.groq_fallback_model,
            memory_model=config.groq_memory_model,
            openrouter_key=config.openrouter_api_key,
            openrouter_model=config.openrouter_model,
            openrouter_vision_model=config.openrouter_vision_model,
            openrouter_memory_model=config.openrouter_memory_model,
            openrouter_backup_models=config.openrouter_backup_models,
            openrouter_vision_backup_models=config.openrouter_vision_backup_models,
            openrouter_paid_models=config.openrouter_paid_models,
            reply_wait=config.reply_wait,
        )
        if config.night_llm_url and config.night_llm_model and config.night_hours:
            self.llm.night = NightModel(
                config.night_llm_url, config.night_llm_model, config.night_hours, _now_local,
                always_until=config.night_always_until, api_key=config.night_llm_key, wake_mac=config.night_wake_mac, wake_address=config.night_wake_address,
                think=config.night_think, vision_model=config.night_vision_model,
            )
        self.stt = SpeechToText(config, self.llm)
        self.tts = TextToSpeech(config)
        self.recent_messages: dict[int, deque[MessageRecord]] = defaultdict(
            lambda: deque(maxlen=self.config.memory_recent_messages)
        )
        # rozmowa per kanal, razem z wlasnymi wiadomosciami bota
        self.channel_history: dict[int, deque[ChatTurn]] = defaultdict(
            lambda: deque(maxlen=self.config.context_messages)
        )
        self._history_loaded: set[int] = set()
        self.recent_participants: dict[int, deque[tuple[str, str]]] = defaultdict(lambda: deque(maxlen=64))
        self.last_activity: dict[int, datetime] = {}
        self.last_proactive: dict[int, datetime] = {}
        self.message_counter: dict[int, int] = defaultdict(int)
        self.next_random_ping: dict[int, datetime] = {}
        self._summarize_inflight: set[int] = set()
        self._kranus_cache: list[str] = []
        self._kranus_cache_time: datetime | None = None
        self.voice_sessions: dict[int, VoiceSession] = {}
        self._ideas_lock = asyncio.Lock()
        self._double_lock = asyncio.Lock()
        self._evolution_lock = asyncio.Lock()
        self._character_lock = asyncio.Lock()
        # trwajaca rozmowa na kanale i wersja charakteru, ktora ja prowadzi
        self._talks: dict[int, Talk] = {}
        self._language_lock = asyncio.Lock()
        # swiaty z wlaczonym zyciem w kanalach, wczytane z bazy: gildia -> swiat
        self._worlds: dict[int, life.World] = {}
        self._life_lock = asyncio.Lock()
        # jeden obrazek naraz, zeby seria komend nie zajela calego procesora
        self._wreck_lock = asyncio.Lock()
        self._wreck_next: dict[int, float] = {}
        self.posters = Posters(Path(config.images_dir) / "plakaty")
        self._poster_lock = asyncio.Lock()
        self._poster_next: dict[int, float] = {}
        self.jobs = Jobs()
        self._started_at = time.time()
        # radio albo sad: jedna audycja naraz na serwerze
        self._radio_on: set[int] = set()
        self._radio_next: dict[int, float] = {}
        self.archive = Archive(config.archive_path)
        self.search_index = SearchIndex(os.path.join(config.search_dir, "indeks.sqlite3"))
        self.embedder = Embedder(config.search_dir)
        # gildia -> ile fragmentow rozmow czeka jeszcze na indeks
        self._search_left: dict[int, int] = {}
        self.voicelog = VoiceLog(config.voice_log_path)
        self._voicelog_lock = asyncio.Lock()
        self._voicelog_online = True
        # skala sejsmografu na dany dzien i ostatnio pobrane trzesienia Ziemi
        self._seismo: dict[int, tuple[str, seismo.Study]] = {}
        self._quakes: tuple[float, list[seismo.Quake]] = (float("-inf"), [])
        self._downloading: set[int] = set()
        # kiedy bot ostatnio wypomnial link: (gildia, link) -> chwila
        self._reposts_said: dict[tuple[int, str], float] = {}
        # kanal, na ktorym ostatnio ktos pisal: tam ida ogloszenia, gdy nie ma kanalu na zaczepki
        self._last_channel: dict[int, int] = {}
        # slowa archiwum liczone raz na jakis czas: gildia -> (kiedy, korpus)
        self._corpus: dict[int, tuple[float, words.Corpus]] = {}
        # wyuczony rownolegly serwer: gildia -> (kanaly, dzien, wynik)
        self._parallel: dict[int, tuple[frozenset[int], int, parallel.Study]] = {}
        self._parallel_lock = asyncio.Lock()
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._register_commands()
        self._register_tools()

    @staticmethod
    async def _needs_slash(ctx: bridge.BridgeContext, name: str) -> bool:
        """Odpowiedz na komende z prefiksem widza wszyscy, wiec prywatne wyniki daje tylko wersja z /."""
        if ctx.is_app:
            return False
        await ctx.respond(f"użyj /{name}, wtedy wynik zobaczysz tylko ty")
        return True

    def _register_commands(self) -> None:
        # pierwsza, bo reszta dopisuje sie do grupy przez self.admin_command
        self._register_admin_group()
        self._register_memory_commands()
        self._register_voice_commands()
        self._register_voicelog_commands()
        self._register_radio_commands()
        self._register_court_commands()
        self._register_ideas_commands()
        self._register_status_commands()
        self._register_archive_commands()
        self._register_slang_commands()
        self._register_prophecy_commands()
        self._register_seance_commands()
        self._register_search_commands()
        self._register_rhythm_commands()
        self._register_science_commands()
        self._register_seismo_commands()
        self._register_echo_commands()
        self._register_cosmos_commands()
        self._register_double_commands()
        self._register_epidemic_commands()
        self._register_symbiosis_commands()
        self._register_chain_commands()
        self._register_journeys_commands()
        self._register_parallel_commands()
        self._register_analysis_commands()
        self._register_memes_commands()
        self._register_anomaly_commands()
        self._register_evolution_commands()
        self._register_character_commands()
        self._register_language_commands()
        self._register_life_commands()
        self._register_wreck_commands()
        self._register_poster_commands()
        self._register_report_commands()
        self._register_reposts_commands()
        self._register_gifs_commands()

    async def setup_hook(self) -> None:
        # UWAGA: py-cord (w odroznieniu od discord.py 2.0+) najwyrazniej NIE
        # wola tego hooka wcale - std. baza danych nigdy sie nie otwierala
        # (AssertionError: self._connection is not None wszedzie). Dlatego
        # cala inicjalizacja jest w _initialize(), wolanym idempotentnie
        # zarowno stad (na wypadek gdyby jednak zadzialalo) jak i z on_ready
        # (ktore na pewno sie odpali).
        await self._initialize()

    async def _initialize(self) -> None:
        async with self._init_lock:
            if not self._initialized:
                await self._start_up()

    @staticmethod
    async def _open_store(store: MemoryStore | Archive | VoiceLog | SearchIndex) -> None:
        if store.is_open:
            return
        try:
            await store.open()
        except Exception:
            # polowicznie otwarta baza udawalaby gotowa przy nastepnej probie
            await store.close()
            raise

    async def _start_up(self) -> None:
        """Po bledzie mozna wywolac jeszcze raz: pomija to, co juz dziala."""
        def start(loop: tasks.Loop) -> None:
            if not loop.is_running():
                loop.start()

        await self._open_store(self.memory)
        force_mode(await self.memory.get_setting("mode"))
        if self.config.memes_enabled:
            await self.gallery.open()
            start(self.describe_images)
            start(self.evolution_watchdog)
            start(self.language_watchdog)

        start(self.idle_watchdog)
        start(self.random_ping_watchdog)
        start(self.reminders_watchdog)
        start(self.life_watchdog)
        if self.config.gif_duels_enabled:
            start(self.gif_watchdog)
        if self.config.voice_enabled and self.config.haunt_enabled:
            start(self.haunt_watchdog)
        if self.config.ideas_enabled:
            start(self.ideas_watchdog)
        if self.config.voice_log_enabled:
            await self._open_store(self.voicelog)
            start(self.voicelog_watchdog)
        if self.config.archive_enabled:
            await self._open_store(self.archive)
            start(self.archive_watchdog)
            start(self.double_watchdog)
            if self.config.seismograph_enabled:
                start(self.seismo_watchdog)
            if self.config.search_enabled:
                await self._open_store(self.search_index)
                start(self.search_watchdog)

        self.add_view(WreckView(self, store=True))
        self.add_view(PosterView(self, store=True))
        # przed synchronizacja: jej blad nie zatrzymuje bota, a ponawianie dobijaloby limity discorda
        self._initialized = True
        await self.sync_commands()

    async def close(self) -> None:
        self.idle_watchdog.cancel()
        self.random_ping_watchdog.cancel()
        self.reminders_watchdog.cancel()
        self.life_watchdog.cancel()
        self.gif_watchdog.cancel()
        self.haunt_watchdog.cancel()
        self.ideas_watchdog.cancel()
        self.archive_watchdog.cancel()
        self.voicelog_watchdog.cancel()
        self.seismo_watchdog.cancel()
        self.double_watchdog.cancel()
        self.search_watchdog.cancel()
        self.describe_images.cancel()
        self.evolution_watchdog.cancel()
        self.language_watchdog.cancel()
        for task in self._archive_tasks:
            task.cancel()

        for session in list(self.voice_sessions.values()):
            try:
                await session.disconnect()
            except Exception:
                log.exception("blad przy rozlaczaniu sesji glosowej podczas zamykania bota")
        self.voice_sessions.clear()

        await self.memory.close()
        await self.archive.close()
        await self.search_index.close()
        await self.voicelog.close()
        if self.llm.night is not None:
            await self.llm.night.client.close()
        await super().close()

    async def on_ready(self) -> None:
        print(f"logged in as {self.user}")
        self._voicelog_online = True
        while not self.is_closed():
            try:
                await self._initialize()
                return
            except Exception:
                log.exception("start: blad, sprobuje ponownie za %d s", _START_RETRY_SECONDS)
                await asyncio.sleep(_START_RETRY_SECONDS)

    async def on_message(self, message: discord.Message) -> None:
        self._record_turn(message)
        self._schedule_archive(message)

        if message.author.bot:
            if self.user is None or message.author.id == self.user.id:
                return
            # boty moga sie nakrecac tylko na kanale zaczepek; 0 = nigdzie
            if message.channel.id != self.config.random_channel_id:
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
            self._last_channel[guild_id] = message.channel.id
            await self._character_heard(message)
            uid = sys.intern(str(message.author.id))
            self.recent_participants[guild_id].append((uid, message.author.display_name))
            normalized_content = self._normalize_message_content(message)
            # ograniczenie dlugosci contentu w rekordzie - discord pozwala 4000
            # znakow, do ekstrakcji pamieci wystarczy 500
            if len(normalized_content) > 500:
                normalized_content = normalized_content[:500]
            record = MessageRecord(
                message_id=message.id,
                guild_id=guild_id,
                channel_id=message.channel.id,
                user_id=uid,
                username=message.author.display_name,
                content=normalized_content,
                created_at=_now().isoformat(),
            )
            
            self.recent_messages[guild_id].append(record)
            await self._archive_live(message)
            await self._check_repost(message)
            await self._note_gif(message)
            self._feed_life(message)
            queued = worth_learning(record.content)
            if queued and self.memory.is_open:
                try:
                    await self.memory.add_pending(record)
                except Exception:
                    log.exception("teczka: nie udalo sie dopisac wiadomosci do kolejki")

            self.message_counter[guild_id] = (self.message_counter[guild_id] + queued) % 1_000_000
            if queued and self.message_counter[guild_id] % self.config.memory_batch_size == 0:
                asyncio.create_task(self._summarize_recent_messages(guild_id))

            voice_session = self.voice_sessions.get(guild_id)
            if (
                voice_session is not None
                and voice_session.voice_client is not None
                and voice_session.channel is not None
                and message.channel.id == voice_session.text_channel_id
                and normalized_content
                and addresses_bot(normalized_content)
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

        if message.guild is not None and tells_to_leave(message.content or ""):
            if await self._leave_voice(message.guild.id):
                await message.reply(_BYE, mention_author=False)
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

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        # podglad linku do obrazka discord dokleja chwile po wyslaniu wiadomosci
        if after.embeds and not before.embeds:
            self._schedule_archive(after)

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

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self._character_reaction(payload)
        await self._gif_reaction(payload, True)
        await self._update_hit(payload)

    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self._gif_reaction(payload, False)
        await self._update_hit(payload)


def run_bot() -> None:
    load_dotenv()
    config = load_config()
    setup_logging(config.log_level, config.log_file)
    bot = CipekBot(config)
    # uwaga: py-cord (w odroznieniu od discord.py 2.4+) nie ma parametru
    # log_handler w run()/start() - logowanie mamy juz skonfigurowane wyzej
    # przez setup_logging(), wiec po prostu nie przekazujemy nic dodatkowego
    bot.run(config.discord_token)
