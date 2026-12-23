"""Glos bota: lokalny piper albo edge-tts (serwery microsoftu). Gdy jeden zawiedzie, mowi drugi."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import time
import wave
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

import edge_tts
import requests

if TYPE_CHECKING:
    from .config import BotConfig

log = logging.getLogger(__name__)

# edge-tts potrafi zawisnac na minute, a przez ten czas bot nikogo nie slucha
_EDGE_TIMEOUT = 8.0
_LOCAL_TIMEOUT = 20.0
# glosy *_wg_glos-medium sa poza oficjalna lista pipera
_WG_VOICES_URL = "https://huggingface.co/WitoldG/polish_piper_models/resolve/main"


def length_scale(rate: str) -> float:
    """Tempo zapisane jak w edge-tts ("+20%") na mnoznik dlugosci pipera (mniej = szybciej)."""
    match = re.fullmatch(r"\s*([+-]?\d+)\s*%\s*", rate)
    percent = max(-50, min(100, int(match.group(1)))) if match else 0
    return 1 / (1 + percent / 100)


class LocalVoice:
    """Piper na procesorze. Glos (ok. 60 MB) pobiera sie raz, przy pierwszym uzyciu."""

    def __init__(self, name: str, directory: str, rate: str) -> None:
        self.name = name
        self.directory = Path(directory)
        self.length_scale = length_scale(rate)
        self._voice: Any = None
        self._lock = asyncio.Lock()

    @property
    def ready(self) -> bool:
        return self._voice is not None

    def _load_sync(self) -> Any:
        if self._voice is None:
            from piper_tts import PiperVoice

            started = time.monotonic()
            self.directory.mkdir(parents=True, exist_ok=True)
            name = self.name
            if not (self.directory / f"{name}.onnx.json").exists() or not (self.directory / f"{name}.onnx").exists():
                name = self._download(name)
            self._voice = PiperVoice.load(self.directory / f"{name}.onnx", download_dir=self.directory)
            log.info("tts: lokalny glos %s gotowy w %.1fs", name, time.monotonic() - started)
        return self._voice

    def _download(self, name: str) -> str:
        if "_wg_glos" not in name:
            from piper_tts.download_voices import download_voice

            return download_voice(name, self.directory)
        for file_name in (f"{name}.onnx", f"{name}.onnx.json"):
            partial = self.directory / f"{file_name}.part"
            with requests.get(f"{_WG_VOICES_URL}/{file_name}", stream=True, timeout=30) as response:
                response.raise_for_status()
                with partial.open("wb") as file:
                    for chunk in response.iter_content(1 << 20):
                        file.write(chunk)
            # przerwane pobieranie nie moze udawac gotowego glosu
            partial.replace(self.directory / file_name)
        return name

    async def load(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._load_sync)

    def _save_sync(self, text: str, path: str) -> None:
        from piper_tts import SynthesisConfig

        voice = self._load_sync()
        with wave.open(path, "wb") as wav:
            voice.synthesize_wav(text, wav, syn_config=SynthesisConfig(length_scale=self.length_scale))

    async def save(self, text: str, path: str) -> None:
        async with self._lock:
            await asyncio.to_thread(self._save_sync, text, path)


class TextToSpeech:
    def __init__(self, config: "BotConfig") -> None:
        self.mode = "edge" if config.voice_tts == "edge" else "local"
        self.edge_voice = config.voice_tts_voice
        self.rate = config.voice_tts_rate
        self.model_dir = config.voice_tts_model_dir
        self.local = LocalVoice(config.voice_tts_local_voice, self.model_dir, self.rate)
        # dodatkowe glosy do radia, w pamieci tylko na czas audycji
        self._extra: dict[str, LocalVoice] = {}

    async def warm_up(self) -> None:
        """Wczytuje lokalny glos zawczasu, zeby pierwsza odpowiedz nie czekala na pobieranie."""
        if self.mode != "local":
            return
        try:
            await self.local.load()
        except Exception:
            log.exception("tts: nie udalo sie wczytac lokalnego glosu %s, zostaje edge-tts", self.local.name)

    async def load_extra(self, names: Iterable[str]) -> None:
        for name in names:
            voice = LocalVoice(name, self.model_dir, self.rate)
            try:
                await voice.load()
            except Exception:
                log.warning("tts: nie ma glosu %s, przeczyta go zwykly", name, exc_info=True)
            else:
                self._extra[name] = voice

    def drop_extra(self) -> None:
        self._extra.clear()

    async def _edge(self, text: str, path: str) -> None:
        await edge_tts.Communicate(text, voice=self.edge_voice, rate=self.rate).save(path)

    async def synthesize(self, text: str, voice: str | None = None) -> str | None:
        """Sciezka do pliku z mowa (usuwa go wywolujacy) albo None, gdy oba silniki zawiodly."""
        extra = self._extra.get(voice or "")
        engines = [("local", (extra or self.local).save, _LOCAL_TIMEOUT), ("edge", self._edge, _EDGE_TIMEOUT)]
        # dopoki lokalny glos sie pobiera, mowi ten z internetu
        if extra is None and (self.mode == "edge" or not self.local.ready):
            engines.reverse()

        for name, save, limit in engines:
            fd, path = tempfile.mkstemp(suffix=".wav" if name == "local" else ".mp3")
            os.close(fd)
            started = time.monotonic()
            try:
                async with asyncio.timeout(limit):
                    await save(text, path)
            except Exception as exc:
                log.warning("tts: %s zawiodl po %.1fs: %s", name, time.monotonic() - started, str(exc) or type(exc).__name__)
                Path(path).unlink(missing_ok=True)
                continue
            log.info("tts: %s czas=%.3fs znaki=%d", name, time.monotonic() - started, len(text))
            return path
        return None
