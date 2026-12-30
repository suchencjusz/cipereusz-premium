"""Rozpoznawanie mowy z kanalu glosowego: lokalny whisper, groq albo oba naraz."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
import unicodedata
import wave
from array import array
from typing import TYPE_CHECKING, Any

from .text import fold

if TYPE_CHECKING:
    from .config import BotConfig
    from .llm import GroqService

log = logging.getLogger(__name__)

# PCM z discorda: 48 kHz, stereo, 16 bit
SAMPLE_RATE = 48000
# podpowiedz dla whispera, zeby imie bota zapisywal zawsze tak samo
STT_PROMPT = "Cipereusz, cipek, cipuś."
STT_MODES = ("hybrid", "local", "groq")

# bot odpowiada na glos tylko, gdy ktos zwraca sie do niego po imieniu (w dowolnej odmianie)
_BOT_NAME_RE = re.compile(r"\b(?:c[iy]pereusz\w*|cipek|cipku|cipkiem|cipkowi|cipus\w*)\b")


def normalize(text: str) -> str:
    text = text.lower().strip()
    return "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))


def addresses_bot(text: str) -> bool:
    """Czy ktos mowi/pisze do bota: cipereusz, cipereuszu, cipek, cipku, cipus, cipusiu..."""
    return bool(text) and _BOT_NAME_RE.search(normalize(text)) is not None


# "wypad" to tez wycieczka, wiec liczy sie tylko na poczatku zdania albo zaraz po imieniu bota
_LEAVE_RE = re.compile(
    r"(?<!\bnie )\b(?:wyjdz|wypierdalaj|spierdalaj)\b"
    r"|(?:^|[,.!?]\s*|\b(?:c[iy]pereusz\w*|cipek|cipku|cipus\w*)\s+)(?:(?:no|to|juz|teraz)\s+)*wypad\b"
    r"(?!\s+(?:na|do|nad|w|we|ze?)\b(?!\s+(?:kanalu|glosow\w*|tad)))"
)


def tells_to_leave(text: str) -> bool:
    """Czy ktos wyprasza bota: imie i "wyjdz", "wypierdalaj", "spierdalaj" albo "wypad"."""
    return addresses_bot(text) and _LEAVE_RE.search(fold(text)) is not None


# lokalny whisper przekreca te slowa: "wypierdalej", "spier dalej", "Cipek, wejdź", "Cipek, wyjść z kanału"
_MISHEARD_LEAVE_RE = re.compile(
    r"(?<!\bnie )\b(?:z?wy|s|z)? ?pier ?d[ae]l(?:[ae]j|ai|a|e)?\b"
    r"|^\W*(?:c[iy]pereusz\w*|cipek|cipku|cipus\w*)\W+(?:w[ye]j(?:dz|sc|ci?)|wyc|\w?wypad?)(?:\s+(?:z\s+\w+|stad?))?\W*$"
)
# dluzsza wypowiedz to raczej opowiesc niz wypraszanie
_LEAVE_MAX_WORDS = 6


def _is_short(text: str) -> bool:
    return len(text.split()) <= _LEAVE_MAX_WORDS


def _sounds_like_leave(text: str) -> bool:
    return _is_short(text) and _MISHEARD_LEAVE_RE.search(fold(text)) is not None


def told_aloud_to_leave(text: str) -> bool:
    """Jak tells_to_leave, ale dla rozpoznanej mowy, wiec wybacza przekrecone slowa."""
    return tells_to_leave(text) or (addresses_bot(text) and _sounds_like_leave(text))


def _samples(pcm: bytes) -> array:
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    return samples


def peak(pcm: bytes) -> int:
    samples = _samples(pcm)
    return max(max(samples), -min(samples)) if samples else 0


def to_wav(pcm: bytes) -> bytes:
    """PCM z discorda -> wav mono (jeden kanal wystarczy i plik jest o polowe mniejszy)."""
    mono = _samples(pcm[: len(pcm) - len(pcm) % 4])[::2]
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(mono.tobytes())
    return buffer.getvalue()


def to_whisper_audio(pcm: bytes) -> Any:
    """PCM z discorda -> mono 16 kHz float32, czyli to, czego whisper uzywa w srodku."""
    import numpy as np

    mono = np.frombuffer(pcm[: len(pcm) - len(pcm) % 4], dtype=np.int16)[::2].astype(np.float32) / 32768.0
    # 48 kHz -> 16 kHz: srednia z trzech probek dziala tez jak prosty filtr
    mono = mono[: len(mono) - len(mono) % 3]
    return mono.reshape(-1, 3).mean(axis=1)


class LocalWhisper:
    """faster-whisper na procesorze. Model laduje sie przy pierwszym uzyciu (i pobiera, jesli go nie ma)."""

    def __init__(self, model: str, threads: int, download_root: str) -> None:
        self.model_name = model
        self.threads = threads
        self.download_root = download_root
        self._model: Any = None
        # jedna transkrypcja naraz: kilka rownoleglych tylko zadusiloby procesor
        self._lock = asyncio.Lock()

    def _load_sync(self) -> Any:
        if self._model is None:
            from faster_whisper import WhisperModel

            started = time.monotonic()
            self._model = WhisperModel(
                self.model_name,
                device="cpu",
                compute_type="int8",
                cpu_threads=self.threads,
                download_root=self.download_root,
            )
            log.info("stt: lokalny model %s gotowy w %.1fs", self.model_name, time.monotonic() - started)
        return self._model

    async def load(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._load_sync)

    def _transcribe_sync(self, audio: Any, language: str | None, prompt: str) -> str:
        segments, _info = self._load_sync().transcribe(
            audio,
            language=language,
            beam_size=1,
            initial_prompt=prompt or None,
            condition_on_previous_text=False,
            without_timestamps=True,
        )
        return " ".join(segment.text.strip() for segment in segments).strip()

    async def transcribe(self, pcm: bytes, language: str | None, prompt: str = STT_PROMPT) -> str:
        async with self._lock:
            return await asyncio.to_thread(self._transcribe_sync, to_whisper_audio(pcm), language, prompt)


class SpeechToText:
    """Zamienia wypowiedz na tekst i mowi, czy byla do bota.

    hybrid: lokalny model slucha wszystkiego i tylko wylapuje imie, dokladna tresc daje groq
            (gdy groq zawiedzie, zostaje lokalna transkrypcja)
    local:  tylko lokalny model, zero zapytan do api
    groq:   wszystko przez groq
    """

    def __init__(self, config: "BotConfig", llm: "GroqService") -> None:
        self.mode = config.voice_stt if config.voice_stt in STT_MODES else "hybrid"
        self.language = config.voice_stt_language or None
        self.llm = llm
        self.local = (
            LocalWhisper(config.voice_stt_local_model, config.voice_stt_threads, config.voice_stt_model_dir)
            if self.mode != "groq"
            else None
        )

    async def warm_up(self) -> None:
        """Laduje lokalny model zawczasu, zeby pierwsza wypowiedz nie czekala na pobieranie."""
        if self.local is None:
            return
        try:
            await self.local.load()
        except Exception:
            log.exception("stt: nie udalo sie zaladowac lokalnego modelu %s", self.local.model_name)

    async def _groq(self, pcm: bytes) -> str:
        return await self.llm.transcribe_audio(
            to_wav(pcm), filename="mowa.wav", language=self.language, prompt=STT_PROMPT
        )

    async def hear(self, pcm: bytes, *, only_leave: bool = False) -> str:
        """Tekst wypowiedzi, jesli ktos mowil do bota; w przeciwnym razie pusty.

        only_leave: bot jest zajety i liczy sie tylko wypraszanie, dluzsze wypowiedzi nie ida do groqa.
        """
        if self.local is None:
            text = await self._groq(pcm)
            return text if self._for_bot(text) else ""

        text = await self.local.transcribe(pcm, self.language)
        for_bot = self._for_bot(text)
        if for_bot and told_aloud_to_leave(text):
            return text
        # "wypierdalaj cipek" lokalny model slyszy jako "wypierdala i cipe", a "wypad" jako "wepak",
        # wiec krotkie wypowiedzi, ktore moga byc wypraszaniem, sprawdza jeszcze groq
        unsure = self.mode == "hybrid" and (
            only_leave and for_bot and _is_short(text)
            or _sounds_like_leave(text) and re.search(r"\bcip", fold(text)) is not None
        )
        if not unsure and (only_leave or not for_bot):
            log.debug("stt: lokalnie %d znakow, nie do bota", len(text))
            return ""
        if self.mode == "local":
            return text

        try:
            exact = await self._groq(pcm)
        except Exception:
            log.warning("stt: groq nie odpowiedzial, biore lokalna transkrypcje", exc_info=True)
            exact = ""
        if for_bot:
            return exact or text
        return exact if self._for_bot(exact) else ""

    @staticmethod
    def _for_bot(text: str) -> bool:
        # whisper potrafi w ciszy zwrocic sama podpowiedz
        return addresses_bot(text) and normalize(text) != normalize(STT_PROMPT)
