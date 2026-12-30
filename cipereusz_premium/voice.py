from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord

from .stt import SAMPLE_RATE, peak, told_aloud_to_leave
from .text import speech_text

if TYPE_CHECKING:
    from .bot import CipekBot
    from .radio import Segment

log = logging.getLogger(__name__)

# Odbior glosu dziala z py-cord z PR #3159 (obsluga szyfrowania DAVE przy odbiorze).
# Wydany py-cord 2.8.1 tego nie umie i zamiast mowy dostaje cisze, dlatego
# SpeechCollector ostrzega w logu, gdy przychodzi sam dzwiek o zerowej glosnosci.

_BYTES_PER_SECOND = SAMPLE_RATE * 2 * 2
# po tylu sekundach ciszy wypowiedz sie konczy
_SILENCE_AFTER = 0.8
# krotsze wypowiedzi (chrzakniecie, klik) nie ida do rozpoznawania mowy
_MIN_SPEECH = 0.4
# dluzsze sa ciete, zeby jedna osoba nie blokowala odpowiedzi w nieskonczonosc
_MAX_SPEECH = 15.0
# glosnosc probki (int16), ponizej ktorej to cisza albo szum
_LOUD = 600
# ile wypowiedzi moze czekac na rozpoznanie; reszta przepada, zeby bot nie odpowiadal z opoznieniem
_MAX_WAITING = 3


@dataclass(slots=True)
class _Speech:
    user: Any
    pcm: bytearray = field(default_factory=bytearray)
    voiced: float = 0.0
    last_voice: float = 0.0


class SpeechCollector:
    """Skleja dzwiek kazdej osoby w wypowiedzi: od pierwszego glosu do chwili ciszy.

    feed() wola watek odbioru py-corda, ready() petla asyncio, stad blokada.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._speech: dict[int, _Speech] = {}
        self.received = 0.0
        self.silent = 0.0

    def feed(self, user: Any, pcm: bytes, now: float) -> None:
        seconds = len(pcm) / _BYTES_PER_SECOND
        level = peak(pcm)
        loud = level >= _LOUD
        with self._lock:
            self.received += seconds
            if level == 0:
                self.silent += seconds
            speech = self._speech.get(user.id)
            if speech is None:
                if not loud:
                    return
                speech = self._speech[user.id] = _Speech(user)
            speech.pcm.extend(pcm)
            if loud:
                speech.voiced += seconds
                speech.last_voice = now

    def ready(self, now: float) -> list[tuple[Any, bytes]]:
        """Zakonczone wypowiedzi; za krotkie odrzuca."""
        done: list[tuple[Any, bytes]] = []
        with self._lock:
            for user_id, speech in list(self._speech.items()):
                too_long = len(speech.pcm) >= _MAX_SPEECH * _BYTES_PER_SECOND
                if now - speech.last_voice < _SILENCE_AFTER and not too_long:
                    continue
                del self._speech[user_id]
                if speech.voiced >= _MIN_SPEECH:
                    done.append((speech.user, bytes(speech.pcm)))
        return done

    def looks_encrypted(self) -> bool:
        """Kilkanascie sekund samych zer: odszyfrowanie (DAVE) nie dziala."""
        return self.received >= 15 and self.silent >= self.received * 0.99


class _ListenSink(discord.sinks.Sink):
    """Przekazuje dzwiek ludzi (nie botow) do SpeechCollector, nic nie zapisuje na dysk."""

    def __init__(self, collector: SpeechCollector) -> None:
        super().__init__()
        self.collector = collector

    def write(self, data: Any, user: Any) -> None:
        if user is None or getattr(user, "bot", False):
            return
        pcm = getattr(data, "pcm", data)
        if pcm:
            self.collector.feed(user, pcm, time.monotonic())

    def cleanup(self) -> None:
        self.finished = True


class VoiceSession:
    """Jedna sesja bota na kanale glosowym w jednej gildii.

    Bot slucha kanalu od razu po dolaczeniu, zamienia wypowiedzi na tekst
    i odpowiada (na czat i glosem) tylko tym, ktorzy zwracaja sie do niego po imieniu.
    Naraz jedna odpowiedz: kiedy bot odpowiada albo mowi, slucha tylko tego, czy ktos go nie wyprasza.
    """

    def __init__(self, bot: "CipekBot", guild: discord.Guild, text_channel_id: int) -> None:
        self.bot = bot
        self.guild = guild
        self.text_channel_id = text_channel_id
        self.voice_client: discord.VoiceClient | None = None
        self.channel: discord.VoiceChannel | None = None
        self.collector = SpeechCollector()
        self.busy = False
        self.on_air = False
        # jeden dzwiek naraz
        self._playing = asyncio.Lock()
        self._listen_task: asyncio.Task | None = None
        self._waiting = 0
        self._warned = False

    @property
    def config(self):
        return self.bot.config

    @property
    def listening(self) -> bool:
        return self._listen_task is not None and not self._listen_task.done()

    async def connect(self, channel: discord.VoiceChannel, *, listen: bool = True) -> None:
        self.voice_client = await channel.connect()
        self.channel = channel
        log.info("voice: dolaczono do kanalu '%s' (%s) na gildii %s", channel.name, channel.id, self.guild.id)

        asyncio.create_task(self.bot.tts.warm_up())
        if listen and self.config.voice_listen:
            try:
                self.voice_client.start_recording(_ListenSink(self.collector))
            except Exception:
                log.exception("voice: nie udalo sie wlaczyc nasluchiwania, zostaje tylko mowienie")
            else:
                self._listen_task = asyncio.create_task(self._listen_loop())
                asyncio.create_task(self.bot.stt.warm_up())

    async def disconnect(self) -> None:
        if self._listen_task is not None:
            self._listen_task.cancel()
            self._listen_task = None
        if self.voice_client is not None:
            try:
                if self.voice_client.is_recording():
                    self.voice_client.stop_recording()
            except Exception:
                log.debug("voice: blad przy wylaczaniu nasluchiwania", exc_info=True)
            try:
                await self.voice_client.disconnect(force=True)
            except Exception:
                log.exception("voice: blad przy rozlaczaniu")
            self.voice_client = None

        self.channel = None
        log.info("voice: opuszczono kanal glosowy na gildii %s", self.guild.id)

    # --- sluchanie -------------------------------------------------------------

    async def _listen_loop(self) -> None:
        while self.voice_client is not None:
            await asyncio.sleep(0.2)
            for user, pcm in self.collector.ready(time.monotonic()):
                asyncio.create_task(self.handle_speech(user, pcm))
            if not self._warned and self.collector.looks_encrypted():
                self._warned = True
                log.warning("voice: przychodzi sama cisza, odszyfrowanie glosu (DAVE) chyba nie dziala")

    async def handle_speech(self, user: Any, pcm: bytes) -> None:
        """Rozpoznaje wypowiedz i odpowiada, jesli byla do bota."""
        if self._waiting >= _MAX_WAITING:
            return
        self._waiting += 1
        try:
            text = await self.bot.stt.hear(pcm, only_leave=self.busy)
        except Exception:
            log.warning("voice: rozpoznawanie mowy nieudane", exc_info=True)
            return
        finally:
            self._waiting -= 1

        if not text:
            return
        if told_aloud_to_leave(text):
            await self.bot.leave_when_told(self, await self._full_member(user), text)
            return
        if self.busy:
            return
        self.busy = True
        try:
            user = await self._full_member(user)
            if not getattr(user, "bot", False):
                await self.bot.reply_to_voice(self, user, text)
        except Exception:
            log.exception("voice: odpowiedz na glos nieudana")
        finally:
            self.busy = False

    async def _full_member(self, user: Any) -> Any:
        """Osoby spoza pamieci podrecznej py-cord oddaje jako discord.Object (samo id), wiec trzeba o nie dopytac."""
        if hasattr(user, "display_name"):
            return user
        try:
            return self.guild.get_member(user.id) or await self.guild.fetch_member(user.id)
        except discord.HTTPException as exc:
            log.warning("voice: nie znam nicku osoby %s: %s", user.id, exc)
            return user

    # --- mowienie odpowiedzi -------------------------------------------------
    # na glos idzie dokladnie ten sam tekst co na czat, bez osobnej generacji

    async def speak(self, text: str) -> bool:
        text = speech_text(text)
        if not text or self.on_air:
            return False
        async with self._playing:
            return await self._play(await self._synthesize(text))

    async def broadcast(self, segments: list[Segment], jingle: str) -> bool:
        """Audycja radiowa: dzyngiel i kolejne glosy. W jej trakcie bot nikogo nie slucha."""
        was_busy, self.busy, self.on_air = self.busy, True, True
        following: asyncio.Task | None = None
        try:
            async with self._playing:
                following = asyncio.create_task(self._synthesize(segments[0].text, segments[0].voice))
                heard = await self._play(jingle)
                for index in range(len(segments)):
                    path = await following
                    # nastepny glos powstaje, kiedy gra poprzedni, zeby nie bylo dziur
                    following = None
                    if index + 1 < len(segments) and self.on_air:
                        upcoming = segments[index + 1]
                        following = asyncio.create_task(self._synthesize(upcoming.text, upcoming.voice))
                    if not self.on_air or self.voice_client is None:
                        self._remove(path)
                        break
                    heard = await self._play(path) or heard
                return heard
        finally:
            if following is not None:
                following.add_done_callback(lambda task: self._remove(None if task.cancelled() else task.result()))
            self.busy, self.on_air = was_busy, False

    def stop_broadcast(self) -> bool:
        if not self.on_air:
            return False
        self.on_air = False
        if self.voice_client is not None:
            self.voice_client.stop()
        return True

    async def _synthesize(self, text: str, voice: str | None = None) -> str | None:
        self.bot.llm.stats.tts_requests += 1
        path = await self.bot.tts.synthesize(speech_text(text), voice)
        if path is None:
            self.bot.llm.stats.failures += 1
        return path

    @staticmethod
    def _remove(path: str | None) -> None:
        if path is not None:
            Path(path).unlink(missing_ok=True)

    async def _play(self, path: str | None, effect: str = "") -> bool:
        """Odtwarza plik do konca i go usuwa."""
        if path is None or self.voice_client is None:
            self._remove(path)
            return False

        loop = asyncio.get_running_loop()
        done = asyncio.Event()

        def _after(error: Exception | None) -> None:
            if error:
                log.error("voice: blad odtwarzania audio: %s", error)
            loop.call_soon_threadsafe(done.set)
            self._remove(path)

        try:
            source = discord.FFmpegPCMAudio(path, options=f"-af {effect}" if effect else None)
            self.voice_client.play(source, after=_after)
        except Exception:
            log.exception("voice: nie udalo sie odtworzyc dzwieku")
            self._remove(path)
            return False

        await done.wait()
        return True

    async def haunt(self, channel: discord.VoiceChannel, path: str, effect: str) -> None:
        """Wchodzi, chwile milczy, mowi jedno zdanie i wychodzi."""
        try:
            await self.connect(channel, listen=False)
            await asyncio.sleep(3)
            await self._play(path, effect)
            await asyncio.sleep(1)
        finally:
            self._remove(path)
            await self.disconnect()
