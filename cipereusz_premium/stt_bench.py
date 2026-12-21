"""Ile czasu lokalny whisper potrzebuje na jedna wypowiedz na tym serwerze.

docker compose run --rm cipereusz-premium python -m cipereusz_premium.stt_bench
docker compose run --rm cipereusz-premium python -m cipereusz_premium.stt_bench --modele tiny base small --watki 4
wlasne nagrania (wav/mp3/ogg) daja wynik blizszy prawdzie niz syntezator:
docker compose run --rm -v ./nagrania:/nagrania cipereusz-premium python -m cipereusz_premium.stt_bench --plik /nagrania/a.ogg
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import tempfile
import time

from dotenv import load_dotenv

from .config import load_config
from .stt import STT_PROMPT, LocalWhisper, addresses_bot

SENTENCES = (
    "Cipereuszu, co sądzisz o pizzy z ananasem?",
    "No i wtedy poszliśmy do sklepu, ale okazało się, że było już zamknięte.",
    "Cipek, powiedz coś śmiesznego o Zenobim, bo się nudzimy.",
)


async def _synthesize(text: str, voice: str) -> str:
    import edge_tts

    fd, path = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    await edge_tts.Communicate(text, voice=voice).save(path)
    return path


def _decode(path: str):
    """Plik audio -> mono 16 kHz float32 przez ffmpeg (decode_audio z faster-whisper psuje sie na nowym PyAV)."""
    import numpy as np

    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
        check=True, capture_output=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


async def main() -> None:
    load_dotenv()
    config = load_config()
    parser = argparse.ArgumentParser(description="pomiar lokalnego rozpoznawania mowy")
    parser.add_argument("--modele", nargs="+", default=["base", "small"])
    parser.add_argument("--watki", type=int, default=config.voice_stt_threads)
    parser.add_argument("--plik", action="append", default=[], help="wlasne nagranie, mozna podac kilka razy")
    args = parser.parse_args()

    paths = list(args.plik)
    if not paths:
        print("generuje probki mowy przez edge-tts...")
        paths = [await _synthesize(text, config.voice_tts_voice) for text in SENTENCES]
    samples = [(os.path.basename(path), _decode(path)) for path in paths]

    print(f"watki: {args.watki}, procesory widoczne: {os.cpu_count()}, modele w: {config.voice_stt_model_dir}\n")
    for name in args.modele:
        whisper = LocalWhisper(name, args.watki, config.voice_stt_model_dir)
        started = time.monotonic()
        whisper._load_sync()
        print(f"== {name}: ladowanie {time.monotonic() - started:.1f}s")

        total_audio = total_time = 0.0
        for label, audio in samples:
            seconds = len(audio) / 16000
            started = time.monotonic()
            text = whisper._transcribe_sync(audio, config.voice_stt_language or None, STT_PROMPT)
            took = time.monotonic() - started
            total_audio += seconds
            total_time += took
            mark = "DO BOTA" if addresses_bot(text) else "-"
            print(f"  {seconds:4.1f}s mowy -> {took:4.2f}s  [{mark}] {text}")
        print(f"  razem: {total_time / total_audio:.2f}s liczenia na 1s mowy\n")

    print("ponizej ok. 0.3s na 1s mowy: bot odpowiada plynnie")
    print("powyzej 1s na 1s mowy: model nie nadaza, wez mniejszy albo wiecej watkow")


if __name__ == "__main__":
    asyncio.run(main())
