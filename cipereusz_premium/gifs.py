"""Pojedynki na gify: co jest gifem, kiedy z wymiany gifow robi sie pojedynek i kto ile zebral.

Pojedynek to seria gifow na jednym kanale, w ktorej co najmniej dwie osoby wrzucily po dwa.
Wynik osoby to srednia ocena cipka (0-10) plus 2 punkty za kazda reakcje na gif, tez srednio, wiec sam spam nie wygrywa.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageDraw, ImageFont

from .memes import _FONT_DIR, _flat, _open

# taka przerwa miedzy gifami konczy serie, a potem bot czeka jeszcze na spoznione reakcje
GAP_SECONDS = 5 * 60
QUIET_SECONDS = 10 * 60
MIN_GIFS = 2
REACTION_POINTS = 2
WIN_POINTS = 3
RANKING_DAYS = 30
# tyle gifow naraz oglada model
MAX_JUDGED = 6

_LINK_RE = re.compile(r"https?://[^\s<>|]+", re.IGNORECASE)
_GIF_HOSTS = ("tenor.com", "giphy.com", "klipy.com")
_SCORE_RE = re.compile(r"^\W*(?:gif|numer|nr)?\W*(\d+)\W*[:=–-]\s*\**\s*(\d+(?:[.,]\d+)?)", re.IGNORECASE | re.MULTILINE)
_COMMENT_RE = re.compile(r"komentarz\W*?[:–-]\s*(.+)", re.IGNORECASE)
_CELL = (256, 192)
_LABEL = 56


@dataclass(slots=True)
class Gif:
    message_id: int
    channel_id: int
    user_id: int
    name: str
    at: float
    # slowa z adresu, np. "cat dance"; puste, gdy adres nic nie mowi
    about: str = ""
    # kto zareagowal, bez autora
    fans: set[int] = field(default_factory=set)


@dataclass(slots=True, frozen=True)
class Result:
    user_id: int
    name: str
    gifs: int
    # None, gdy model nie ocenil
    rating: float | None
    reactions: float
    won: bool = False

    @property
    def score(self) -> float:
        return (self.rating or 0) + self.reactions


@dataclass(slots=True)
class Standing:
    user_id: int
    name: str
    gifs: int = 0
    reactions: int = 0
    wins: int = 0
    duels: int = 0

    @property
    def points(self) -> int:
        return self.reactions + WIN_POINTS * self.wins


def _about(path: str) -> str:
    """Slowa z konca adresu; numery i losowe znaki odpadaja."""
    stem = re.sub(r"\.\w{3,4}$", "", unquote(path.rstrip("/").rsplit("/", 1)[-1]))
    words = [word for word in re.split(r"[^\w]+|_", stem) if word.isalpha() and word.lower() not in {"gif", "gifs", "giphy", "tenor"}]
    return " ".join(words)[:60].strip()


def find(text: str, files: Iterable[tuple[str, str]] = ()) -> str | None:
    """Opis pierwszego gifa z wiadomosci (moze byc pusty) albo None, gdy gifa nie ma. files: nazwa i typ zalacznika."""
    for name, kind in files:
        if name.lower().endswith(".gif") or kind.lower() == "image/gif":
            return _about(name)
    for url in _LINK_RE.findall(text):
        try:
            parts = urlsplit(url.rstrip(".,!?;:\"'*_`])"))
            host = (parts.hostname or "").lower()
        except ValueError:
            continue
        known = any(host == gif or host.endswith(f".{gif}") for gif in _GIF_HOSTS)
        if parts.path.lower().endswith(".gif") or (known and parts.path.strip("/")):
            return _about(parts.path)
    return None


def rounds(gifs: Iterable[Gif]) -> list[list[Gif]]:
    """Dzieli gify na serie: jeden kanal, bez dluzszych przerw."""
    found: list[list[Gif]] = []
    for gif in sorted(gifs, key=lambda gif: (gif.channel_id, gif.at)):
        last = found[-1][-1] if found else None
        if last is not None and last.channel_id == gif.channel_id and gif.at - last.at <= GAP_SECONDS:
            found[-1].append(gif)
        else:
            found.append([gif])
    return found


def duelists(series: Iterable[Gif]) -> dict[int, list[Gif]]:
    """Osoby, ktore wrzucily dosc gifow; puste, gdy to nie pojedynek."""
    people: dict[int, list[Gif]] = defaultdict(list)
    for gif in series:
        people[gif.user_id].append(gif)
    people = {user: gifs for user, gifs in people.items() if len(gifs) >= MIN_GIFS}
    return people if len(people) > 1 else {}


def to_judge(people: dict[int, list[Gif]]) -> list[Gif]:
    """Po tyle samo gifow od kazdego, najpierw te z reakcjami, w kolejnosci wrzucania."""
    each = max(1, min(min(map(len, people.values())), MAX_JUDGED // len(people)))
    best = [gif for gifs in people.values() for gif in sorted(gifs, key=lambda gif: -len(gif.fans))[:each]]
    return sorted(best, key=lambda gif: gif.message_id)


def results(people: dict[int, list[Gif]], ratings: dict[int, float]) -> list[Result]:
    """Wyniki od najlepszego. ratings: numer wiadomosci -> ocena; licza sie tylko, gdy kazdy ma chociaz jedna."""
    scored = {user: [ratings[gif.message_id] for gif in gifs if gif.message_id in ratings] for user, gifs in people.items()}
    judged = all(scored.values())
    found = [
        Result(
            user, gifs[-1].name, len(gifs), sum(scored[user]) / len(scored[user]) if judged else None,
            REACTION_POINTS * sum(len(gif.fans) for gif in gifs) / len(gifs),
        )
        for user, gifs in people.items()
    ]
    found.sort(key=lambda result: -result.score)
    # remis, gdy na ekranie byloby to samo
    if round(found[0].score, 1) > round(found[1].score, 1):
        best = found[0]
        found[0] = Result(best.user_id, best.name, best.gifs, best.rating, best.reactions, True)
    return found


def parse_verdict(text: str, count: int) -> tuple[dict[int, float], str]:
    """Oceny wedlug numerow z obrazka i jedno zdanie komentarza."""
    comment = _COMMENT_RE.search(text)
    scores = {
        int(number): min(10.0, float(score.replace(",", ".")))
        for number, score in _SCORE_RE.findall(text[:comment.start()] if comment else text)
        if 1 <= int(number) <= count
    }
    return scores, comment[1].strip(" *\"„”") if comment else ""


def standings(gifs: Iterable[Gif], duels: Iterable[tuple[int, bool]]) -> list[Standing]:
    """Ranking osob; duels: osoba i czy wygrala. Bez punktow nie ma miejsca w rankingu."""
    found: dict[int, Standing] = {}
    for gif in sorted(gifs, key=lambda gif: gif.at):
        person = found.setdefault(gif.user_id, Standing(gif.user_id, gif.name))
        person.name = gif.name
        person.gifs += 1
        person.reactions += len(gif.fans)
    for user, won in duels:
        if user in found:
            found[user].duels += 1
            found[user].wins += won
    return sorted(
        (person for person in found.values() if person.points),
        key=lambda person: (-person.points, -person.wins, person.gifs),
    )


def frames(data: bytes) -> list[Image.Image]:
    """Najwyzej trzy male klatki: z poczatku, ze srodka i z konca."""
    image = _open(data)
    count = getattr(image, "n_frames", 1)
    found = []
    for index in sorted({0, count // 2, count - 1}):
        image.seek(index)
        frame = _flat(image)
        frame.thumbnail((_CELL[0] - 8, _CELL[1] - 8))
        found.append(frame)
    return found


def sheet(rows: list[list[Image.Image]]) -> Image.Image:
    """Jeden obrazek dla modelu: kazdy gif to wiersz z numerem i klatkami."""
    width, height = _CELL
    canvas = Image.new("RGB", (_LABEL + max(map(len, rows)) * width, len(rows) * height), "white")
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.truetype(str(_FONT_DIR / "Anton-Regular.ttf"), 40)
    for row, pictures in enumerate(rows):
        draw.text((_LABEL / 2, (row + 0.5) * height), str(row + 1), font=font, fill="black", anchor="mm")
        for column, frame in enumerate(pictures):
            canvas.paste(frame, (
                _LABEL + column * width + (width - frame.width) // 2, row * height + (height - frame.height) // 2,
            ))
    return canvas
