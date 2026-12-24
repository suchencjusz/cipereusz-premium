"""Kod serwera: "ukryte przepowiednie" w czacie, metoda slynnego "kodu Biblii".

Litery czatu ida w jeden ciag bez polskich znakow. Pierwsze slowo szukamy co k-ta litera
(najmniejsze k), ciag zawijamy na kratke o szerokosci k, wiec to slowo stoi pionowo,
a drugie szukamy obok w osmiu kierunkach, jak w wykreslance.
To czysty przypadek: McKay i inni (Statistical Science, 1999) znalezli tak samo "przepowiednie"
w "Wojnie i pokoju", wiec bot na koniec sprawdza tez "Pana Tadeusza".
"""

from __future__ import annotations

import bisect
import gzip
import io
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Sequence

from PIL import Image, ImageDraw, ImageFont

from .text import fold

MIN_SKIP = 8
MAX_SKIP = 700
MIN_WORD = 3
MAX_WORD = 12
# tyle najnowszych liter czatu przeszukujemy, wiecej to sekundy liczenia
MAX_LETTERS = 250_000
# tyle wierszy i kolumn moze miec obrazek, inaczej to juz nie "obok siebie"
_MAX_BOX = 26
_MARGIN = 2
_A_TRIES = 30

_DATA = Path(__file__).with_name("dane")
_FONT = Path(__file__).with_name("fonts") / "PressStart2P-Regular.ttf"

# wyroczni nie wolno laczyc nikogo ze smiercia, choroba ani wygladem (poczatki slow po fold())
_BANNED_STEMS = (
    "trup", "zgon", "smierc", "umar", "umier", "umrz", "zabi", "zabo", "zamord", "morder", "grob",
    "pogrzeb", "nekrolog", "nowotw", "samobo", "powies", "wisiel", "grub", "tlust", "otyl", "brzyd",
    "szpet", "kalek", "zwlok", "trumn", "cmentarz", "chorob", "gwalt", "pedof", "rakow",
)
_BANNED_WORDS = {"rak", "raka", "chory", "chora", "chorzy", "chore", "zdech", "zdechl", "zdechnie", "trumna"}

# niewinne "przepowiednie" do nocnego szukania
PROPHECY_WORDS = (
    "kebab", "pizza", "piwo", "wodka", "impreza", "wesele", "slub", "kasa", "milion", "lotto", "wygrana",
    "wakacje", "awans", "szef", "randka", "milosc", "zdrada", "kac", "ufo", "kosmos", "smok", "krol",
    "skarb", "zloto", "jacht", "tesla", "sushi", "grill", "mecz", "gol", "medal", "fortuna", "spadek",
    "laska", "dzik", "kot", "pies", "sejm", "prezes", "zamek", "wojsko", "pociag", "paryz", "rzym",
)
# w nocy tylko slowa od tylu liter: krotkie znajduja sie wszedzie, wiec nikogo nie dziwia
NIGHT_MIN_WORD = 5


@dataclass(slots=True)
class Hit:
    """Slowo w kratce: kolejne pozycje liter w ciagu."""

    word: str
    cells: list[int]

    @property
    def skip(self) -> int:
        return self.cells[1] - self.cells[0] if len(self.cells) > 1 else 1


@dataclass(slots=True)
class Prophecy:
    first: Hit
    second: Hit
    width: int
    letters: str
    rows: tuple[int, int]
    cols: tuple[int, int]

    @property
    def area(self) -> int:
        return (self.rows[1] - self.rows[0] + 1) * (self.cols[1] - self.cols[0] + 1)


class Text:
    """Ciag liter i to, z ktorej wiadomosci pochodzi kazda litera."""

    def __init__(self, parts: Sequence[str], labels: Sequence[object] = ()) -> None:
        chunks: list[str] = []
        self.starts: list[int] = []
        self.labels = list(labels)
        size = 0
        for part in parts:
            self.starts.append(size)
            chunk = letters_of(part)
            chunks.append(chunk)
            size += len(chunk)
        self.letters = "".join(chunks)

    def label_at(self, position: int) -> object:
        if not self.labels:
            return None
        return self.labels[max(0, bisect.bisect_right(self.starts, position) - 1)]


def letters_of(text: str) -> str:
    return re.sub(r"[^a-z]", "", fold(text))


def clean_word(word: str) -> str:
    return letters_of(word)


def is_banned(word: str) -> bool:
    folded = clean_word(word)
    return folded in _BANNED_WORDS or any(folded.startswith(stem) for stem in _BANNED_STEMS)


def find_words(letters: str, word: str, limit: int = _A_TRIES) -> list[Hit]:
    """Wystapienia slowa co k-ta litera (takze wspak), od najmniejszego k."""
    hits: list[Hit] = []
    size = len(word)
    backwards = word[::-1]
    for skip in range(MIN_SKIP, MAX_SKIP + 1):
        if (size - 1) * skip >= len(letters):
            break
        for residue in range(skip):
            line = letters[residue::skip]
            for pattern, reverse in ((word, False), (backwards, True)) if word != backwards else ((word, False),):
                index = line.find(pattern)
                while index != -1:
                    cells = [residue + (index + offset) * skip for offset in range(size)]
                    hits.append(Hit(word, cells[::-1] if reverse else cells))
                    if len(hits) >= limit:
                        return hits
                    index = line.find(pattern, index + 1)
    return hits


def _lines_near(letters: str, width: int, rows: tuple[int, int], word: str) -> list[Hit]:
    """Slowo w osmiu kierunkach w pasie wierszy kratki o danej szerokosci."""
    start = rows[0] * width
    end = min(len(letters), (rows[1] + 1) * width)
    size = len(word)
    found: list[Hit] = []
    # (krok w ciagu, krok kolumny): poziomo, pionowo i dwie przekatne
    for step, column_step in ((1, 1), (width, 0), (width + 1, 1), (width - 1, -1)):
        if step <= 0 or (size - 1) * step >= end - start:
            continue
        for pattern, reverse in ((word, False), (word[::-1], True)):
            for residue in range(min(step, end - start)):
                line = letters[start + residue:end:step]
                index = line.find(pattern)
                while index != -1:
                    cells = [start + residue + (index + offset) * step for offset in range(size)]
                    columns = [cell % width for cell in cells]
                    # bez przeskoku na drugi brzeg kratki
                    if all(b - a == column_step for a, b in zip(columns, columns[1:])):
                        found.append(Hit(word, cells[::-1] if reverse else cells))
                    index = line.find(pattern, index + 1)
    return found


def _box(cells: Sequence[int], width: int) -> tuple[tuple[int, int], tuple[int, int]]:
    rows = [cell // width for cell in cells]
    cols = [cell % width for cell in cells]
    return (min(rows), max(rows)), (min(cols), max(cols))


def search(letters: str, first: str, second: str, first_hits: list[Hit] | None = None) -> Prophecy | None:
    """Najciasniejsza para: pierwsze slowo co k-ta litera, drugie obok niego w kratce o szerokosci k."""
    first, second = clean_word(first), clean_word(second)
    if not (MIN_WORD <= len(first) <= MAX_WORD and MIN_WORD <= len(second) <= MAX_WORD):
        return None
    best: Prophecy | None = None
    for hit in first_hits if first_hits is not None else find_words(letters, first):
        width = abs(hit.skip)
        (top, bottom), _ = _box(hit.cells, width)
        band = (max(0, top - _MAX_BOX // 2), bottom + _MAX_BOX // 2)
        for other in _lines_near(letters, width, band, second):
            rows, cols = _box([*hit.cells, *other.cells], width)
            if rows[1] - rows[0] >= _MAX_BOX or cols[1] - cols[0] >= _MAX_BOX:
                continue
            found = Prophecy(hit, other, width, letters, rows, cols)
            if best is None or found.area < best.area:
                best = found
    return best


@lru_cache(maxsize=1)
def pan_tadeusz() -> str:
    with gzip.open(_DATA / "pan_tadeusz.txt.gz", "rt", encoding="utf-8") as file:
        return letters_of(file.read())


def render(prophecy: Prophecy) -> bytes:
    """Kawalek kratki jako png: pierwsze slowo w czerwonych kolkach, drugie w niebieskich ramkach."""
    width = prophecy.width
    top = max(0, prophecy.rows[0] - _MARGIN)
    bottom = prophecy.rows[1] + _MARGIN
    left = max(0, prophecy.cols[0] - _MARGIN)
    right = min(width - 1, prophecy.cols[1] + _MARGIN)
    cell = 34
    image = Image.new("RGB", ((right - left + 1) * cell + 16, (bottom - top + 1) * cell + 16), (250, 245, 230))
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(str(_FONT), 16)
    first, second = set(prophecy.first.cells), set(prophecy.second.cells)
    for row in range(top, bottom + 1):
        for col in range(left, right + 1):
            position = row * width + col
            if position >= len(prophecy.letters):
                continue
            x, y = 8 + (col - left) * cell, 8 + (row - top) * cell
            if position in second:
                draw.rectangle((x + 2, y + 2, x + cell - 3, y + cell - 3), outline=(40, 90, 200), width=3)
            if position in first:
                draw.ellipse((x + 3, y + 3, x + cell - 4, y + cell - 4), outline=(200, 30, 30), width=3)
            bold = position in first or position in second
            draw.text(
                (x + cell / 2, y + cell / 2), prophecy.letters[position].upper(), anchor="mm", font=font,
                fill=(20, 20, 20) if bold else (150, 140, 125),
            )
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
