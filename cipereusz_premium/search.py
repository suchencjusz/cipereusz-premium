"""Szukanie po sensie: fragmenty rozmow zamienione na wektory malym polskim modelem na procesorze.

Pojedyncze wiadomosci sa za krotkie, zeby cos znaczyly, wiec jeden wektor opisuje kilka kolejnych z jednego kanalu.
Sam sens gubi rzadkie slowa i nicki, wiec fragment z tym samym slowem co pytanie dostaje dodatkowe punkty.
Indeks to osobny plik, ktory zawsze da sie odtworzyc z archiwum.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

import aiosqlite
import requests

from .archive import ArchivedMessage
from .text import content_words, speech_text, truncate_words, worth_learning

if TYPE_CHECKING:
    import numpy as np

log = logging.getLogger(__name__)

# mmlw-retrieval-roberta-base (apache-2.0) skwantowany do int8; wersja i sumy na sztywno, zeby nikt nie podmienil plikow
_MODEL_URL = "https://huggingface.co/dawidplaskowski/mmlw-retrieval-roberta-base_onnx/resolve/464ca1f2a74793b4c6e52fbc258001d48f6a115b/onnx/model_quantized.onnx"
_TOKENIZER_URL = "https://huggingface.co/sdadas/mmlw-retrieval-roberta-base/resolve/89ee2a6f4fc45ed2f16d8bd5d72397a8161d31e9/tokenizer.json"
_FILES = {
    "model.onnx": (_MODEL_URL, "97e17b5b590cafa7249ba9010c06d7a528a1d6b25e8f1723f4f2ff142cc25f2e"),
    "tokenizer.json": (_TOKENIZER_URL, "960a99603396cf4aafe133ca776e654ef12b6765e0175491cca9541dd3a4727c"),
}
# tak model byl uczony: pytanie z przedrostkiem, tekst bez
_QUESTION_PREFIX = "zapytanie: "
_MAX_TOKENS = 256

# po takiej przerwie zaczyna sie nowa rozmowa
GAP_SECONDS = 600
FRAGMENT_MESSAGES = 6
FRAGMENT_CHARS = 500
# przy mniejszej liczbie fragmentow srednia nic jeszcze nie mowi
_MIN_FOR_MEAN = 200
_BLOCK = 8192
# ile najwyzej dodaje wspolne slowo; podobienstwo dobrych trafien to ok. 0,3
_WORD_BONUS = 0.2


@dataclass(slots=True)
class Fragment:
    """Kilka kolejnych wiadomosci z jednego kanalu."""

    first_id: int
    last_id: int
    channel_id: int
    at: float
    last_at: float
    text: str

    @property
    def digest(self) -> bytes:
        return hashlib.blake2b(f"{self.last_id}\n{self.text}".encode(), digest_size=8).digest()


    @property
    def words(self) -> str:
        """Slowa bez polskich znakow, kazde ze spacja z przodu, zeby dalo sie szukac od poczatku slowa."""
        return "".join(f" {word}" for word in sorted(content_words(self.text)))


@dataclass(slots=True)
class Hit:
    first_id: int
    last_id: int
    channel_id: int
    at: float
    score: float


class Splitter:
    """Dzieli wiadomosci, podawane po kolei w czasie, na fragmenty; kazdy kanal osobno."""

    def __init__(self) -> None:
        self._open: dict[int, list[tuple[ArchivedMessage, str]]] = {}

    @staticmethod
    def _close(rows: list[tuple[ArchivedMessage, str]]) -> list[Fragment]:
        text = "\n".join(text for _, text in rows)
        if not worth_learning(text):
            return []
        first, last = rows[0][0], rows[-1][0]
        return [Fragment(first.id, last.id, first.channel_id, first.at, last.at, text)]

    def feed(self, messages: Iterable[ArchivedMessage]) -> list[Fragment]:
        done: list[Fragment] = []
        for message in messages:
            text = truncate_words(speech_text(message.content), FRAGMENT_CHARS)
            if not text:
                continue
            rows = self._open.setdefault(message.channel_id, [])
            if rows and (
                message.at - rows[-1][0].at > GAP_SECONDS
                or len(rows) >= FRAGMENT_MESSAGES
                or sum(len(known) for _, known in rows) + len(text) > FRAGMENT_CHARS
            ):
                done += self._close(rows)
                rows.clear()
            rows.append((message, text))
        return done

    def finish(self, now: float) -> list[Fragment]:
        """Koncowki rozmow; trwajace jeszcze poczekaja, bo zaraz i tak by sie zmienily."""
        ended = [rows for rows in self._open.values() if rows and now - rows[-1][0].at > GAP_SECONDS]
        return [fragment for rows in ended for fragment in self._close(rows)]


def pack(vectors: "np.ndarray") -> list[bytes]:
    """Wektory po bajcie na liczbe, cztery razy mniejsze, a kolejnosc wynikow zostaje praktycznie ta sama."""
    import numpy as np

    scaled = vectors / np.abs(vectors).max(axis=1, keepdims=True).clip(1e-9) * 127
    return [row.tobytes() for row in np.rint(scaled).astype(np.int8)]


def similarity(question: "np.ndarray", packed: list[bytes]) -> "np.ndarray":
    """Podobienstwo pytania do kazdego fragmentu, po odjeciu tego, co wspolne dla calego czatu.

    Bez odjecia sredniej wysoko wychodza fragmenty nijakie, podobne po trochu do wszystkiego.
    """
    import numpy as np

    matrix = np.frombuffer(b"".join(packed), dtype=np.int8).reshape(len(packed), -1)

    def blocks() -> Iterable["np.ndarray"]:
        # po kawalku, bo na float32 caly indeks zajalby cztery razy wiecej pamieci
        for start in range(0, len(matrix), _BLOCK):
            block = matrix[start : start + _BLOCK].astype(np.float32)
            yield block / np.linalg.norm(block, axis=1, keepdims=True).clip(1e-9)

    mean = np.zeros(matrix.shape[1], dtype=np.float32)
    if len(matrix) >= _MIN_FOR_MEAN:
        mean = sum(block.sum(axis=0) for block in blocks()) / len(matrix)
    question = question / np.linalg.norm(question).clip(1e-9) - mean
    question /= np.linalg.norm(question).clip(1e-9)
    scores = []
    for block in blocks():
        block -= mean
        scores.append(block @ question / np.linalg.norm(block, axis=1).clip(1e-9))
    return np.concatenate(scores)


def word_bonus(question: str, texts: list[str]) -> list[float]:
    """Punkty za slowa z pytania, takze odmienione; rzadkie slowo wazy wiecej niz takie, ktore pada wszedzie."""
    bonus = [0.0] * len(texts)
    found = 0
    for word in content_words(question):
        # tak samo ucina koncowki same_word(), a w tekstach slowa sa juz rozdzielone spacjami
        start = f" {word[: max(4, len(word) - 2)]}"
        having = [index for index, text in enumerate(texts) if start in text]
        if not having:
            continue
        found += 1
        weight = 1 - math.log(len(having)) / math.log(len(texts) + 1)
        for index in having:
            bonus[index] += weight
    return [_WORD_BONUS * points / max(1, found) for points in bonus]


def best(hits: list[Hit], limit: int) -> list[Hit]:
    """Najlepsze trafienia; z jednej rozmowy (ten sam kanal, ta sama godzina) tylko jedno."""
    chosen: list[Hit] = []
    for hit in sorted(hits, key=lambda hit: -hit.score):
        if all(hit.channel_id != other.channel_id or abs(hit.at - other.at) > 3600 for other in chosen):
            chosen.append(hit)
            if len(chosen) == limit:
                break
    return chosen


class Embedder:
    """Model na procesorze. Pliki (ok. 130 MB) pobieraja sie raz, a z pamieci znika, gdy nikt nie szuka."""

    def __init__(self, directory: str, threads: int = 2) -> None:
        self.directory = Path(directory)
        self.threads = threads
        self._loaded: tuple[Any, Any] | None = None
        self._used = 0.0
        self._lock = asyncio.Lock()

    def _download(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        for name, (url, expected) in _FILES.items():
            path = self.directory / name
            if path.exists():
                continue
            partial, digest = path.with_suffix(".part"), hashlib.sha256()
            with requests.get(url, stream=True, timeout=30) as response:
                response.raise_for_status()
                with partial.open("wb") as file:
                    for chunk in response.iter_content(1 << 20):
                        digest.update(chunk)
                        file.write(chunk)
            if digest.hexdigest() != expected:
                partial.unlink()
                raise RuntimeError(f"szukanie: plik {name} ma zla sume kontrolna")
            partial.replace(path)

    def _load_sync(self) -> tuple[Any, Any]:
        if self._loaded is None:
            import onnxruntime
            from tokenizers import Tokenizer

            started = time.monotonic()
            self._download()
            tokenizer = Tokenizer.from_file(str(self.directory / "tokenizer.json"))
            tokenizer.enable_truncation(_MAX_TOKENS)
            tokenizer.enable_padding(pad_id=tokenizer.token_to_id("<pad>"), pad_token="<pad>")
            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = self.threads
            # inaczej onnxruntime trzyma na zapas pamiec po najwiekszym zapytaniu
            options.enable_cpu_mem_arena = False
            session = onnxruntime.InferenceSession(
                str(self.directory / "model.onnx"), options, providers=["CPUExecutionProvider"]
            )
            self._loaded = tokenizer, session
            log.info("szukanie: model gotowy w %.1fs", time.monotonic() - started)
        return self._loaded

    def _encode_sync(self, texts: list[str]) -> "np.ndarray":
        import numpy as np

        tokenizer, session = self._load_sync()
        encoded = tokenizer.encode_batch(texts)
        states = session.run(None, {
            "input_ids": np.array([item.ids for item in encoded], dtype=np.int64),
            "attention_mask": np.array([item.attention_mask for item in encoded], dtype=np.int64),
        })[0]
        # ten model streszcza tekst w pierwszym tokenie
        return states[:, 0]

    async def encode(self, texts: list[str]) -> "np.ndarray":
        async with self._lock:
            self._used = time.monotonic()
            return await asyncio.to_thread(self._encode_sync, texts)

    async def question(self, text: str) -> "np.ndarray":
        return (await self.encode([_QUESTION_PREFIX + text]))[0]

    async def unload(self, idle: float = 0.0) -> None:
        async with self._lock:
            if time.monotonic() - self._used >= idle:
                self._loaded = None


class SearchIndex:
    def __init__(self, path: str) -> None:
        self.path = path
        self._connection: aiosqlite.Connection | None = None

    async def open(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = await aiosqlite.connect(self.path)
        await self._connection.execute("PRAGMA journal_mode=WAL")
        await self._connection.execute("PRAGMA synchronous=NORMAL")
        await self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS fragments (
                first_id INTEGER PRIMARY KEY,
                last_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                at REAL NOT NULL,
                digest BLOB NOT NULL,
                words TEXT NOT NULL,
                vector BLOB NOT NULL
            )
            """
        )
        await self._connection.commit()

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    @property
    def is_open(self) -> bool:
        return self._connection is not None

    @property
    def _db(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("indeks szukania nie jest otwarty")
        return self._connection

    async def digests(self, guild_id: int) -> dict[int, bytes]:
        async with self._db.execute("SELECT first_id, digest FROM fragments WHERE guild_id = ?", (guild_id,)) as cursor:
            return {int(first_id): digest for first_id, digest in await cursor.fetchall()}

    async def save(self, guild_id: int, fragments: list[Fragment], vectors: list[bytes]) -> None:
        await self._db.executemany(
            "INSERT OR REPLACE INTO fragments VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (f.first_id, f.last_id, guild_id, f.channel_id, f.at, f.digest, f.words, vector)
                for f, vector in zip(fragments, vectors, strict=True)
            ],
        )
        await self._db.commit()

    async def drop(self, first_ids: Iterable[int]) -> None:
        await self._db.executemany("DELETE FROM fragments WHERE first_id = ?", [(first_id,) for first_id in first_ids])
        await self._db.commit()

    async def search(
        self, guild_id: int, channels: Iterable[int], question: str, vector: "np.ndarray", limit: int
    ) -> list[Hit]:
        """Najblizsze pytaniu fragmenty, tylko z podanych kanalow."""
        ids = list(channels)
        marks = ",".join("?" * len(ids))
        async with self._db.execute(
            f"SELECT first_id, last_id, channel_id, at, vector, words FROM fragments WHERE guild_id = ? AND channel_id IN ({marks})",
            (guild_id, *ids),
        ) as cursor:
            rows = list(await cursor.fetchall())
        if not rows:
            return []

        def rank() -> list[Hit]:
            scores = similarity(vector, [row[4] for row in rows])
            bonus = word_bonus(question, [row[5] for row in rows])
            return best([Hit(*row[:4], float(score) + extra) for row, score, extra in zip(rows, scores, bonus)], limit)

        return await asyncio.to_thread(rank)
