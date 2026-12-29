"""Lancuch slow: co zwykle pada zaraz po danym slowie, potem po tych dwoch razem i tak dalej.

W odroznieniu od symbiozy liczy sie kolejnosc. Kazda sciezka na rysunku naprawde padla w calosci,
a nie jest sklejona z osobnych par slow.
"""

from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageDraw, ImageFont

from .archive import ArchivedMessage
from .epidemic import drawable, shorten
from .text import drop_urls
from .words import tokens

DAY = 86400
# ile najwyzej galezi wychodzi z kolejnych slow; dlugosc to zarazem dlugosc lancucha
_BRANCHES = (7, 3, 2, 2)
# tyle najczestszych tekstow na rysunku, zeby popularne slowo nie dalo plachty
_MAX_LINKS = 30
# rzadsze teksty to przypadek, a z jednego dnia jedna rozmowa
MIN_MESSAGES, _MIN_DAYS = 3, 2
# kropka i nowa linia koncza lancuch, przecinek nie
_SENTENCE_RE = re.compile(r"[.!?…;]+")


@dataclass(slots=True)
class Link:
    """Slowo w lancuchu: w ilu wiadomosciach padl caly tekst od poczatku do niego."""

    word: str
    count: int = 0
    days: int = 0
    last_day: int = -1
    children: list[Link] = field(default_factory=list)

    def leaves(self) -> int:
        return sum(child.leaves() for child in self.children) or 1

    def depth(self) -> int:
        return max((1 + child.depth() for child in self.children), default=0)


@dataclass(slots=True)
class WordChain:
    root: Link
    # w ilu wiadomosciach slowo konczylo zdanie
    endings: int

    def phrases(self) -> list[tuple[str, int]]:
        """Cale teksty z rysunku, co najmniej trzy slowa, od najczestszego."""
        found: list[tuple[str, int]] = []

        def walk(link: Link, words: tuple[str, ...]) -> None:
            words += (link.word,)
            if not link.children and len(words) >= 3:
                found.append((" ".join(words), link.count))
            for child in link.children:
                walk(child, words)

        walk(self.root, ())
        return sorted(found, key=lambda item: -item[1])


def sentences(content: str) -> list[list[str]]:
    lines = (drop_urls(line) for line in content.splitlines())
    return [tokens(part) for line in lines for part in _SENTENCE_RE.split(line)]


class Chains:
    """Zbiera, co pada po slowie."""

    def __init__(self, word: str) -> None:
        self.word = word
        self._links: dict[tuple[str, ...], Link] = {}
        self._endings = 0

    def add(self, messages: Iterable[ArchivedMessage]) -> None:
        """Wiadomosci od najstarszej; mozna podawac po kawalku."""
        for message in messages:
            # w jednej wiadomosci kazdy tekst liczy sie raz, zeby nie wygral spam
            seen: set[tuple[str, ...]] = set()
            ends = False
            for words in sentences(message.content):
                for start, word in enumerate(words):
                    if word != self.word:
                        continue
                    ends |= start == len(words) - 1
                    tail = words[start:start + len(_BRANCHES) + 1]
                    seen.update(tuple(tail[:size]) for size in range(1, len(tail) + 1))
            self._endings += ends
            day = int(message.at // DAY)
            for path in seen:
                link = self._links.get(path)
                if link is None:
                    link = self._links[path] = Link(path[-1])
                link.count += 1
                if link.last_day != day:
                    link.days += 1
                    link.last_day = day

    def result(self) -> WordChain | None:
        """Drzewo najczestszych tekstow; None, gdy slowo nie padlo."""
        root = self._links.get((self.word,))
        if root is None:
            return None
        often = [
            path for path, link in self._links.items()
            if len(path) > 1 and link.count >= MIN_MESSAGES and link.days >= _MIN_DAYS
        ]
        # dluzszy tekst nigdy nie jest czestszy od swojego poczatku, wiec poczatek zawsze trafia do drzewa pierwszy
        often.sort(key=lambda path: (-self._links[path].count, len(path), path))
        tree = {(self.word,): Link(self.word, root.count, root.days, root.last_day)}
        for path in often:
            parent = tree.get(path[:-1])
            if parent is None or len(parent.children) == _BRANCHES[len(path) - 2]:
                continue
            link = self._links[path]
            tree[path] = Link(link.word, link.count, link.days, link.last_day)
            parent.children.append(tree[path])
            if len(tree) > _MAX_LINKS:
                break
        return WordChain(tree[(self.word,)], self._endings)


# --- rysunek ---------------------------------------------------------------------

_FONT = Path(__file__).with_name("fonts") / "ComicNeue-Bold.ttf"
_BACKGROUND, _INK, _MUTED, _LINE = "#191919", "#efefef", "#9c9c9c", "#338ced"
_MARGIN, _TOP, _ROW, _COLUMN = 30, 110, 34, 215
_MIN_WIDTH = 700
# grubosc linii od najrzadszego do najczestszego tekstu
_THIN, _THICK = 1.5, 16.0


def render(chain: WordChain) -> bytes:
    """Drzewo od lewej do prawej: im grubsza linia, tym czestszy tekst."""
    scale = 2
    fonts = {size: ImageFont.truetype(str(_FONT), size * scale) for size in (15, 18, 24, 28)}
    root = chain.root
    width = max(_MIN_WIDTH, 2 * _MARGIN + _COLUMN * (root.depth() + 1))
    height = _TOP + root.leaves() * _ROW + 30
    image = Image.new("RGB", (width * scale, height * scale), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    most = max((child.count for child in root.children), default=1)

    def text(x: float, y: float, value: str, size: int, color: str, room: float) -> float:
        """Zwraca, gdzie tekst sie skonczyl."""
        value = shorten(drawable(value, fonts[size]), room * scale, fonts[size])
        draw.text((x * scale, y * scale), value, font=fonts[size], fill=color, anchor="lm")
        return x + fonts[size].getlength(value) / scale

    def curve(x1: float, y1: float, x2: float, y2: float, thickness: float) -> None:
        """Lagodne S o stalej grubosci, takze tam, gdzie jest strome."""
        upper, lower = [], []
        for step in range(61):
            t = step / 60
            x, y = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t * t * (3 - 2 * t)
            slope = (y2 - y1) * 6 * t * (1 - t) / (x2 - x1)
            across = thickness / 2 / math.hypot(1, slope)
            upper.append((x + slope * across, y - across))
            lower.append((x - slope * across, y + across))
        outline = upper + lower[::-1]
        draw.polygon([(x * scale, y * scale) for x, y in outline], fill=_LINE)

    def place(link: Link, level: int, first: float) -> float:
        """Rysuje galaz od wysokosci first w dol i zwraca wysokosc jej slowa."""
        middles, top = [], first
        for child in link.children:
            middles.append(place(child, level + 1, top))
            top += child.leaves() * _ROW
        y = (middles[0] + middles[-1]) / 2 if middles else first + _ROW / 2
        x = _MARGIN + level * _COLUMN
        count = str(link.count)
        room = _COLUMN - 75 - fonts[15].getlength(count) / scale
        end = text(x, y, link.word, 18 if level else 24, _INK, room)
        end = text(end + 7, y, count, 15, _MUTED, _COLUMN)
        for child, middle in zip(link.children, middles):
            thickness = max(_THIN, _THICK * child.count / most)
            curve(end + 10, y, x + _COLUMN - 10, middle, thickness)
        return y

    text(_MARGIN, 38, f"co pada po słowie „{root.word}”", 28, _INK, width - 2 * _MARGIN)
    text(_MARGIN, 74, "liczba przy słowie: w ilu wiadomościach padł cały tekst aż do niego", 15, _MUTED, width - 2 * _MARGIN)
    place(root, 0, _TOP)
    output = io.BytesIO()
    image.resize((width, height), Image.Resampling.LANCZOS).save(output, format="PNG")
    return output.getvalue()
