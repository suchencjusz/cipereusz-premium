from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import tempfile
import threading
import time
import unicodedata
import wave
from array import array
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import discord

try:
    import edge_tts
except ImportError:  # pragma: no cover - biblioteka jest opcjonalna
    edge_tts = None  # type: ignore[assignment]

from .text import speech_text

if TYPE_CHECKING:
    from .bot import CipekBot

log = logging.getLogger(__name__)

VOICE_STACK_AVAILABLE = edge_tts is not None

# Odbior glosu dziala z py-cord z PR #3159 (obsluga szyfrowania DAVE przy odbiorze).
# Wydany py-cord 2.8.1 tego nie umie i zamiast mowy dostaje cisze, dlatego
# SpeechCollector ostrzega w logu, gdy przychodzi sam dzwiek o zerowej glosnosci.

# PCM z discorda: 48 kHz, stereo, 16 bit
_SAMPLE_RATE = 48000
_BYTES_PER_SECOND = _SAMPLE_RATE * 2 * 2
# po tylu sekundach ciszy wypowiedz sie konczy
_SILENCE_AFTER = 0.8
# krotsze wypowiedzi (chrzakniecie, klik) nie ida do rozpoznawania mowy
_MIN_SPEECH = 0.6
# dluzsze sa ciete, zeby jedna osoba nie blokowala odpowiedzi w nieskonczonosc
_MAX_SPEECH = 15.0
# glosnosc probki (int16), ponizej ktorej to cisza albo szum
_LOUD = 600
# podpowiedz dla whispera, zeby imie bota zapisywal zawsze tak samo
STT_PROMPT = "Cipereusz, cipek, cipuś."

# bot odpowiada na glos tylko, gdy ktos zwraca sie do niego po imieniu (w dowolnej odmianie)
_BOT_NAME_RE = re.compile(r"\b(?:c[iy]pereusz\w*|cipek|cipku|cipkiem|cipkowi|cipus\w*)\b")


def _normalize(text: str) -> str:
    text = text.lower().strip()
    text = "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))
    return text


def addresses_bot(text: str) -> bool:
    """Czy ktos mowi/pisze do bota: cipereusz, cipereuszu, cipek, cipku, cipus, cipusiu..."""
    return bool(text) and _BOT_NAME_RE.search(_normalize(text)) is not None


def _samples(pcm: bytes) -> array:
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    return samples


def _peak(pcm: bytes) -> int:
    samples = _samples(pcm)
    return max(max(samples), -min(samples)) if samples else 0


def to_wav(pcm: bytes) -> bytes:
    """PCM z discorda -> wav mono (jeden kanal wystarczy i plik jest o polowe mniejszy)."""
    mono = _samples(pcm[: len(pcm) - len(pcm) % 4])[::2]
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(_SAMPLE_RATE)
        wav.writeframes(mono.tobytes())
    return buffer.getvalue()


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
        peak = _peak(pcm)
        loud = peak >= _LOUD
        with self._lock:
            self.received += seconds
            if peak == 0:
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
    Naraz jedna odpowiedz: kiedy bot odpowiada albo mowi, nowe wypowiedzi pomija.
    """

    def __init__(self, bot: "CipekBot", guild: discord.Guild, text_channel_id: int) -> None:
        self.bot = bot
        self.guild = guild
        self.text_channel_id = text_channel_id
        self.voice_client: discord.VoiceClient | None = None
        self.channel: discord.VoiceChannel | None = None
        self.collector = SpeechCollector()
        self.busy = False
        self._listen_task: asyncio.Task | None = None
        self._stt = asyncio.Semaphore(2)
        self._warned = False

    @property
    def config(self):
        return self.bot.config

    @property
    def listening(self) -> bool:
        return self._listen_task is not None and not self._listen_task.done()

    async def connect(self, channel: discord.VoiceChannel) -> None:
        if edge_tts is None:
            raise RuntimeError("brak biblioteki edge-tts na serwerze")

        self.voice_client = await channel.connect()
        self.channel = channel
        log.info("voice: dolaczono do kanalu '%s' (%s) na gildii %s", channel.name, channel.id, self.guild.id)

        if self.config.voice_listen:
            try:
                self.voice_client.start_recording(_ListenSink(self.collector))
            except Exception:
                log.exception("voice: nie udalo sie wlaczyc nasluchiwania, zostaje tylko mowienie")
            else:
                self._listen_task = asyncio.create_task(self._listen_loop())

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
                if not self.busy:
                    asyncio.create_task(self.handle_speech(user, pcm))
            if not self._warned and self.collector.looks_encrypted():
                self._warned = True
                log.warning("voice: przychodzi sama cisza, odszyfrowanie glosu (DAVE) chyba nie dziala")

    async def handle_speech(self, user: Any, pcm: bytes) -> None:
        """Rozpoznaje wypowiedz i odpowiada, jesli byla do bota."""
        async with self._stt:
            if self.busy:
                return
            try:
                text = await self.bot.llm.transcribe_audio(
                    to_wav(pcm), filename="mowa.wav", language=self.config.voice_stt_language or None,
                    prompt=STT_PROMPT,
                )
            except Exception:
                log.warning("voice: rozpoznawanie mowy nieudane", exc_info=True)
                return

        # whisper potrafi w ciszy zwrocic sama podpowiedz
        if not addresses_bot(text) or _normalize(text) == _normalize(STT_PROMPT):
            return
        if self.busy:
            return
        self.busy = True
        try:
            await self.bot.reply_to_voice(self, user, text)
        except Exception:
            log.exception("voice: odpowiedz na glos nieudana")
        finally:
            self.busy = False

    # --- mowienie odpowiedzi -------------------------------------------------
    # na glos idzie dokladnie ten sam tekst co na czat, bez osobnej generacji

    async def speak(self, text: str) -> bool:
        text = speech_text(text)
        if not text:
            return False
        return await self._speak(text)

    # --- text-to-speech -------------------------------------------------------

    async def _speak(self, text: str) -> bool:
        if self.voice_client is None:
            return False

        for _ in range(100):
            if not self.voice_client.is_playing():
                break
            await asyncio.sleep(0.1)

        path = await self._synthesize(text)
        if path is None:
            return False

        loop = asyncio.get_running_loop()
        done = asyncio.Event()

        def _after(error: Exception | None) -> None:
            if error:
                log.error("voice: blad odtwarzania audio: %s", error)
            loop.call_soon_threadsafe(done.set)
            try:
                os.remove(path)
            except OSError:
                pass

        try:
            source = discord.FFmpegPCMAudio(path)
            self.voice_client.play(source, after=_after)
        except Exception:
            log.exception("voice: nie udalo sie odtworzyc odpowiedzi glosowej")
            try:
                os.remove(path)
            except OSError:
                pass
            return False

        await done.wait()
        return True

    async def _synthesize(self, text: str) -> str | None:
        assert edge_tts is not None

        self.bot.llm.stats.tts_requests += 1
        started = time.monotonic()
        tmp_path = ""

        try:
            communicate = edge_tts.Communicate(
                text,
                voice=self.config.voice_tts_voice,
                rate=self.config.voice_tts_rate,
            )
            fd, tmp_path = tempfile.mkstemp(suffix=".mp3")
            os.close(fd)
            await communicate.save(tmp_path)
        except Exception:
            self.bot.llm.stats.failures += 1
            log.exception("voice: blad syntezy mowy (edge-tts, glos=%s)", self.config.voice_tts_voice)
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return None

        elapsed = time.monotonic() - started
        log.info("voice: tts done czas=%.3fs znaki=%d glos=%s", elapsed, len(text), self.config.voice_tts_voice)
        return tmp_path
