"""Zabawy na slowach z archiwum: superwyraz, skryba (/gramatyka), slownik serwera i cmentarz slow.

Wszystko liczone bez modelu jezykowego, na slowach po fold() (male litery, bez polskich znakow).
"Normalna polszczyzna" to lista czestosci slow z napisow filmowych (dane/slowa_pl.tsv.gz).
"""

from __future__ import annotations

import gzip
import math
import random
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Sequence

from .text import _STOPWORDS, drop_urls, fold, same_word

_DATA = Path(__file__).with_name("dane")
_MENTION_RE = re.compile(r"<(?:@[!&]?|#|a?:\w+:)\d+>|@\S+")
# trzy i wiecej tych samych liter to przeciaganie ("nieeee"), nie pisownia
_STRETCH_RE = re.compile(r"([a-z])\1{2,}")
_LAUGH_RE = re.compile(r"x+d+|(?:ha|he|hi|ah|eh)+h?|lo+l|o+k|hm+|e+lo|ej+|o+|a+|y+|e+")


def tokens(text: str) -> list[str]:
    """Slowa wiadomosci: bez linkow, oznaczen, emotek i przeciagnietych liter."""
    text = _MENTION_RE.sub(" ", drop_urls(text))
    return [_STRETCH_RE.sub(r"\1", word) for word in re.findall(r"[a-z]+", fold(text))]


def is_form(word: str, base: str) -> bool:
    """Slowo albo jego odmiana; krotkie slowa tylko dokladnie, bo "kot" to nie "kotlet"."""
    return word == base or (len(base) >= 5 and word.startswith(base[:-1]) and len(word) <= len(base) + 3)


def is_noise(word: str) -> bool:
    return len(word) < 3 or bool(_LAUGH_RE.fullmatch(word)) or "xd" in word


@lru_cache(maxsize=1)
def reference() -> dict[str, int]:
    """Slowo -> ile razy padlo w polskich napisach filmowych."""
    with gzip.open(_DATA / "slowa_pl.tsv.gz", "rt", encoding="utf-8") as file:
        return {word: int(count) for word, count in (line.split("\t") for line in file if "\t" in line)}


@lru_cache(maxsize=1)
def _reference_total() -> int:
    return sum(reference().values())


def per_million(word: str) -> float:
    return 1e6 * reference().get(word, 0) / _reference_total()


@dataclass(slots=True)
class WordStats:
    word: str
    count: int = 0
    authors: set[int] = field(default_factory=set)
    days: set[int] = field(default_factory=set)
    first: float = 0.0
    last: float = 0.0
    last_author: str = ""
    # kilka wiadomosci z tym slowem, dla modelu piszacego definicje
    examples: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Corpus:
    """Slowa archiwum policzone raz dla slownika, cmentarza i skryby."""

    stats: dict[str, WordStats]
    total: int
    last_at: float

    @classmethod
    def build(cls, messages: Iterable[tuple[int, str, float, str]], examples: int = 3) -> "Corpus":
        """messages: (id autora, nick, chwila, tresc)."""
        stats: dict[str, WordStats] = {}
        total = 0
        last_at = 0.0
        for author_id, author, at, content in messages:
            last_at = max(last_at, at)
            day = int(at // 86400)
            seen: set[str] = set()
            for word in tokens(content):
                total += 1
                if is_noise(word):
                    continue
                entry = stats.get(word)
                if entry is None:
                    entry = stats[word] = WordStats(word, first=at)
                entry.count += 1
                entry.authors.add(author_id)
                entry.days.add(day)
                entry.last = max(entry.last, at)
                if entry.last == at:
                    entry.last_author = author
                if word not in seen and len(entry.examples) < examples and len(content) <= 200:
                    entry.examples.append(content)
                seen.add(word)
        return cls(stats, total, last_at)

    def lift(self, word: str) -> float:
        """Ile razy (log2) czesciej to slowo pada u was niz w normalnej polszczyznie."""
        ours = 1e6 * self.stats[word].count / max(1, self.total)
        return math.log2((ours + 1) / (per_million(word) + 1))


# zwykle polskie slowa (dom, dobry, znowu) w malym archiwum tez wychodza "czestsze niz w polszczyznie"
COMMON_PER_MILLION = 100.0


def _banned(word: str, names: set[str]) -> bool:
    return per_million(word) >= COMMON_PER_MILLION or word in _STOPWORDS or word in names or any(len(name) >= 4 and word.startswith(name) for name in names)


def server_words(corpus: Corpus, names: Iterable[str] = (), limit: int = 15) -> list[WordStats]:
    """Slownik serwera: slowa uzywane przez kilka osob, duzo czesciej niz w normalnej polszczyznie."""
    banned = {fold(name) for name in names}
    found = [
        entry for word, entry in corpus.stats.items()
        if entry.count >= 10 and len(entry.authors) >= 3 and len(entry.days) >= 3
        and not _banned(word, banned) and corpus.lift(word) >= 3
    ]
    found.sort(key=lambda entry: corpus.lift(entry.word) * math.log(entry.count), reverse=True)
    return found[:limit]


def dead_words(corpus: Corpus, names: Iterable[str] = (), days: int = 60, limit: int = 8) -> list[WordStats]:
    """Cmentarz: wasze slowa, ktore kiedys padaly czesto, a od dawna nikt ich nie uzyl."""
    banned = {fold(name) for name in names}
    cutoff = corpus.last_at - days * 86400
    found = [
        entry for word, entry in corpus.stats.items()
        if entry.last <= cutoff and entry.count >= 12 and len(entry.authors) >= 2 and len(entry.days) >= 5
        and not _banned(word, banned) and corpus.lift(word) >= 2
    ]
    found.sort(key=lambda entry: entry.count, reverse=True)
    return found[:limit]


# --- superwyraz ----------------------------------------------------------------

def superword(texts: Iterable[str], *, budget: float = 0.3, seed: int | None = None) -> tuple[str, list[str]]:
    """Najdluzszy lancuch slow z rozmowy, w ktorym kazde zaczyna sie koncowka poprzedniego.

    Jak "portmantout" Toma Murphy'ego (SIGBOVIK 2015), tylko z waszych slow:
    szambo + borsuk + sukienka = szamborsukienka. Zwraca slowo i jego skladniki.
    """
    counts = Counter(
        word for text in texts for word in tokens(text)
        if 4 <= len(word) <= 12 and not is_noise(word) and word not in _STOPWORDS
    )
    words = [word for word, _ in counts.most_common(400)]
    starts: dict[str, list[str]] = defaultdict(list)
    for word in words:
        for size in range(2, 6):
            starts[word[:size]].append(word)

    def links(word: str) -> list[tuple[str, int]]:
        found: dict[str, int] = {}
        for size in range(min(5, len(word) - 1), 1, -1):
            for other in starts.get(word[-size:], ()):
                if other != word and size < len(other) and other not in word and word not in other:
                    found.setdefault(other, size)
        return list(found.items())

    graph = {word: links(word) for word in words}
    rng = random.Random(seed)
    best: list[tuple[str, int]] = []
    deadline = time.monotonic() + budget
    starters = [word for word in words if graph[word]]
    while starters and time.monotonic() < deadline:
        chain = [(rng.choice(starters), 0)]
        used = {chain[0][0]}
        while len(chain) < 12:
            options = [(other, size) for other, size in graph[chain[-1][0]] if other not in used]
            if not options:
                break
            # wybieramy slowa, z ktorych da sie isc dalej
            options.sort(key=lambda item: len([o for o, _ in graph[item[0]] if o not in used]) + rng.random() * 3, reverse=True)
            step = options[0] if rng.random() < 0.7 else rng.choice(options)
            chain.append(step)
            used.add(step[0])
        if (len(chain), -sum(size for _, size in chain)) > (len(best), -sum(size for _, size in best)):
            best = chain
    if len(best) < 3:
        return "", []
    glued = best[0][0] + "".join(word[size:] for word, size in best[1:])
    return glued, [word for word, _ in best]


# --- skryba ----------------------------------------------------------------------

@dataclass(slots=True)
class Rule:
    """Jedno przekrecenie: co bylo (old) i co jest (new) w danym miejscu slowa."""

    place: str
    old: str
    new: str
    pairs: list[tuple[str, str]] = field(default_factory=list)
    uses: int = 0
    authors: set[int] = field(default_factory=set)

    @property
    def key(self) -> tuple[str, str, str]:
        return self.place, self.old, self.new

    @property
    def families(self) -> int:
        """Ile roznych slow, a nie ich odmian: klucznik, klucznika i klucznikiem to jedno."""
        heads: list[str] = []
        for _, word in self.pairs:
            if not any(same_word(head, word) for head in heads):
                heads.append(word)
        return len(heads)

    def describe(self) -> str:
        if self.place == "koniec":
            return f"dopisujecie „-{self.new}” na końcu" if not self.old else (
                f"ucinacie końcówkę „-{self.old}”" if not self.new else f"zamieniacie końcówkę „-{self.old}” na „-{self.new}”"
            )
        if self.place == "poczatek":
            return f"doklejacie „{self.new}-” z przodu" if not self.old else (
                f"ucinacie „{self.old}-” z przodu" if not self.new else f"zamieniacie początek „{self.old}-” na „{self.new}-”"
            )
        if self.place == "zamiana":
            return f"zamieniacie „{self.old}” na „{self.new}”"
        if not self.old:
            return f"wciskacie „{self.new}” w środek"
        if not self.new:
            return f"wyrzucacie „{self.old}” ze środka"
        return f"zamieniacie „{self.old}” na „{self.new}” w środku"


def edit(base: str, word: str) -> tuple[str, str, str] | None:
    """Jedna zmiana jednego kawalka slowa: (miejsce, bylo, jest), albo None."""
    size = min(len(base), len(word))
    prefix = 0
    while prefix < size and base[prefix] == word[prefix]:
        prefix += 1
    suffix = 0
    while suffix < size - prefix and base[-1 - suffix] == word[-1 - suffix]:
        suffix += 1
    old, new = base[prefix:len(base) - suffix], word[prefix:len(word) - suffix]
    if old == new or len(old) > 3 or len(new) > 3 or prefix + suffix < 3:
        return None

    place = "koniec" if suffix == 0 else "poczatek" if prefix == 0 else "srodek"
    if place != "poczatek" and len(old) + len(new) >= 4 and old and new:
        # dluzsza zamiana (ch -> ff) to ten sam zwyczaj w srodku i na koncu slowa
        place = "zamiana"
    # pojedyncza litera w srodku i zamienione miejscami litery to zwykle literowki, nie zwyczaj
    if place == "srodek" and (len(old) + len(new) < 2 or (len(old) == len(new) == 1)):
        return None
    if len(old) == 2 and old == new[::-1]:
        return None
    return place, old, new


@lru_cache(maxsize=4096)
def _reference_rate(rule: tuple[str, str, str], vocabulary: frozenset[str]) -> float:
    """Jaka czesc normalnych slow ma pare z ta sama zmiana (odmiana, a nie wasz zwyczaj)."""
    place, old, new = rule
    hits = 0

    def hits_one(word: str, index: int) -> bool:
        return word[:index] + old + word[index + len(new):] in vocabulary

    for word in vocabulary:
        if place == "koniec":
            if word.endswith(new) and len(word) - len(new) >= 3:
                hits += word[: len(word) - len(new)] + old in vocabulary
        elif place == "poczatek":
            if word.startswith(new) and len(word) - len(new) >= 3:
                hits += old + word[len(new):] in vocabulary
        elif place == "zamiana":
            index = word.find(new)
            while index != -1 and not hits_one(word, index):
                index = word.find(new, index + 1)
            hits += index != -1
        elif new:
            index = word.find(new, 1)
            if 0 < index < len(word) - len(new):
                hits += word[:index] + old + word[index + len(new):] in vocabulary
        else:
            for index in range(1, len(word)):
                if word[:index] + old + word[index:] in vocabulary:
                    hits += 1
                    break
    return hits / max(1, len(vocabulary))


@lru_cache(maxsize=1)
def _reference_vocabulary() -> frozenset[str]:
    return frozenset(word for word in reference() if len(word) >= 3)


def scribe_rules(corpus: Corpus, limit: int = 10, min_pairs: int = 4, min_authors: int = 2) -> list[Rule]:
    """Reguly przekrecania slow, ktorych uzywa co najmniej dwoch ludzi.

    Pomysl z rozpoznawania kopistow rekopisu Wojnicza (arXiv 2612.21159): kazde nowe slowo
    to kopia slowa juz istniejacego z jedna zmiana. Tu zrodlem jest normalne slowo,
    a kopia to wasze slowo, ktorego nie ma w normalnej polszczyznie. Zmiany, ktore
    zdarzaja sie tez w normalnej polszczyznie (odmiana), odpadaja.
    """
    known = reference()
    vocabulary = _reference_vocabulary()
    chat = {word: entry for word, entry in corpus.stats.items() if len(word) >= 3}
    # zrodlo to normalne slowo, ktore rozni sie od kopii najwyzej trzema literami
    # na koncu, na poczatku albo w srodku; wasze slowa jako zrodlo dawaly lancuchy przekrecen
    heads: dict[str, list[str]] = defaultdict(list)
    tails: dict[str, list[str]] = defaultdict(list)
    middles: dict[tuple[str, str, int], list[str]] = defaultdict(list)
    for word in vocabulary:
        for cut in range(4):
            if len(word) - cut >= 3:
                heads[word[: len(word) - cut]].append(word)
                tails[word[cut:]].append(word)
        middles[word[0], word[-1], len(word)].append(word)

    def sources(word: str) -> set[str]:
        found: set[str] = set()
        for cut in range(4):
            if len(word) - cut >= 3:
                found.update(heads.get(word[: len(word) - cut], ()))
                found.update(tails.get(word[cut:], ()))
        for size in range(len(word) - 3, len(word) + 4):
            found.update(middles.get((word[0], word[-1], size), ()))
        found.discard(word)
        return found

    options: dict[str, list[tuple[str, tuple[str, str, str]]]] = {}
    for word in chat:
        if word in known:
            continue
        found = [(base, change) for base in sources(word) if (change := edit(base, word)) is not None]
        if found:
            options[word] = found

    # jak EM w pracy o kopistach: slowo przypisujemy do tej zmiany, ktora tlumaczy najwiecej slow
    weights: Counter[tuple[str, str, str]] = Counter()
    for found in options.values():
        for _, change in found:
            weights[change] += 1 / len(found)
    for _ in range(2):
        chosen = {
            word: max(found, key=lambda option: (weights[option[1]], -len(option[1][1] + option[1][2]), known.get(option[0], 0)))
            for word, found in options.items()
        }
        weights = Counter(change for _, change in chosen.values())

    rules: dict[tuple[str, str, str], Rule] = {}
    for word, (base, change) in chosen.items():
        rule = rules.setdefault(change, Rule(*change))
        rule.pairs.append((base, word))
        rule.uses += chat[word].count
        rule.authors |= chat[word].authors

    candidates = [
        rule for rule in rules.values()
        if len(rule.pairs) >= min_pairs and len(rule.authors) >= min_authors and rule.uses >= 2 * min_pairs
        and rule.families >= min_pairs
    ]
    candidates.sort(key=lambda rule: rule.uses, reverse=True)
    kept = []
    for rule in candidates:
        ours = len(rule.pairs) / max(1, len(chat))
        if ours >= 5 * _reference_rate(rule.key, vocabulary):
            rule.pairs.sort(key=lambda pair: chat[pair[1]].count, reverse=True)
            kept.append(rule)
        if len(kept) == limit:
            break
    return kept


def slang_note(rules: Sequence[tuple[str, Sequence[str]]]) -> str:
    """Linijka do persony, zeby bot czasem mowil jak serwer. rules: (opis, przyklady)."""
    if not rules:
        return ""
    lines = [f"- {text}, np. {', '.join(examples[:3])}" for text, examples in rules[:3]]
    return (
        "SLANG SERWERA (tak tu przekręcają słowa; użyj czasem, najwyżej raz na odpowiedź, i tylko gdy pasuje):\n"
        + "\n".join(lines)
    )
