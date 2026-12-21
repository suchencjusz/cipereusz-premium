"""Czyszczenie tekstu i skladanie historii rozmowy (bez zaleznosci od discorda)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_CUSTOM_EMOJI_RE = re.compile(r"<a?:\w+:\d+>")
_MENTION_RE = re.compile(r"<(?:@[!&]?|#)\d+>")
# tego nie wolno zmieniac na male litery: linki i emotki serwerowe by sie popsuly
_PROTECTED_RE = re.compile(
    f"{_URL_RE.pattern}|{_CUSTOM_EMOJI_RE.pattern}|{_MENTION_RE.pattern}", re.IGNORECASE
)
_SELF_PREFIX_RE = re.compile(
    r"^\s*(?:szary cipereuszek|cipereusz premium|cipereuszek|cipereusz|cipek|odpowiedź|odpowiedz)\s*:\s*",
    re.IGNORECASE,
)


@dataclass(slots=True)
class ChatTurn:
    message_id: int
    username: str
    content: str
    is_self: bool = False


def strip_think(text: str) -> str:
    """Usuwa bloki <think>...</think>, ktore czesc modeli wrzuca do odpowiedzi."""
    return _THINK_RE.sub("", text).strip()


def clean_reply(text: str) -> str:
    """Male litery i brak kropki na koncu, reszta (emoji, przecinki, gwiazdki) zostaje."""
    text = _SELF_PREFIX_RE.sub("", strip_think(text))

    parts: list[str] = []
    position = 0
    for match in _PROTECTED_RE.finditer(text):
        parts.append(text[position : match.start()].lower())
        parts.append(match.group(0))
        position = match.end()
    parts.append(text[position:].lower())

    text = re.sub(r"\s+", " ", "".join(parts)).strip()

    if len(text) > 1 and text[0] in "\"„”" and text[-1] in "\"”":
        text = text[1:-1].strip()

    last_word = text.rsplit(" ", 1)[-1]
    if not _PROTECTED_RE.fullmatch(last_word):
        text = text.rstrip(".!?…").rstrip()

    return text


def truncate_words(text: str, limit: int) -> str:
    """Ucina tekst do limitu na granicy slowa."""
    text = text.strip()
    if len(text) <= limit:
        return text

    truncated = text[:limit]
    last_space = truncated.rfind(" ")
    # jedno bardzo dlugie slowo: lepiej twarde ciecie niz utrata 40% tekstu
    if last_space > limit * 0.6:
        truncated = truncated[:last_space]

    return truncated.strip()


def drop_name_pings(text: str, names: Iterable[str]) -> str:
    """Usuwa "@nick" z poczatku tekstu, a w srodku zostawia sam nick.

    Prawdziwe oznaczenie dokleja kod, wiec "@nick" od modelu dawal podwojny ping.
    """
    for name in sorted({n.strip() for n in names if n.strip()}, key=len, reverse=True):
        # "@ala" nie moze zjesc poczatku "@alamakota"
        tail = r"(?!\w)" if name[-1].isalnum() or name[-1] == "_" else ""
        pattern = re.escape(name) + tail
        text = re.sub(rf"^(?:\s*@{pattern}[\s,:]*)+", "", text, flags=re.IGNORECASE)
        text = re.sub(rf"@({pattern})", r"\1", text, flags=re.IGNORECASE)
    return text.strip()


def drop_raw_mentions(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<@[!&]?\d+>", "", text)).strip()


def drop_urls(text: str) -> str:
    return re.sub(r"\s+", " ", _URL_RE.sub("", text)).strip()


def speech_text(text: str) -> str:
    """Wersja do czytania na glos: bez linkow, emotek, emoji i gwiazdek."""
    text = _PROTECTED_RE.sub(" ", text)
    kept = [
        char
        for char in text
        if char not in "*_~`\u200b\u200d\ufe0f"
        and unicodedata.category(char) not in {"So", "Cs"}
        and not 0x1F3FB <= ord(char) <= 0x1F3FF
    ]
    return re.sub(r"\s+", " ", "".join(kept)).strip()


def split_message(text: str, limit: int = 1900) -> list[str]:
    """Dzieli dlugi tekst na kawalki dla discorda (limit 2000 znakow), najchetniej na liniach."""
    chunks: list[str] = []
    current = ""
    for line in text.strip().split("\n"):
        # pojedyncza linia dluzsza niz limit tez musi sie zmiescic
        while len(line) > limit:
            cut = line.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:cut])
            line = line[cut:].lstrip()
        if current and len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current.strip():
        chunks.append(current)
    return [chunk for chunk in chunks if chunk.strip()]


def build_history(turns: Iterable[ChatTurn], max_chars: int = 1800) -> list[dict[str, Any]]:
    """Zamienia wiadomosci z kanalu na role user/assistant, sklejajac sasiednie.

    Gdy rozmowa nie miesci sie w max_chars, wypadaja najstarsze wiadomosci.
    """
    kept: list[ChatTurn] = []
    size = 0
    for turn in reversed([turn for turn in turns if turn.content]):
        size += len(turn.content) + len(turn.username)
        if kept and size > max_chars:
            break
        kept.append(turn)

    history: list[dict[str, Any]] = []
    for turn in reversed(kept):
        role = "assistant" if turn.is_self else "user"
        line = turn.content if turn.is_self else f"{turn.username}: {turn.content}"
        if history and history[-1]["role"] == role:
            history[-1]["content"] += f"\n{line}"
        else:
            history.append({"role": role, "content": line})

    return history


# --- dopasowywanie slow (pamiec) ---------------------------------------------

_STOPWORDS = frozenset(
    """
    ale albo bardzo bede bedzie bylo byla byly cala cale chce chyba ciebie cipek cipereusz
    cipereuszek cipku cos czego czemu czyli dalej dlaczego dobra dobrze dzis dzisiaj gdzie
    jaka jaki jakby jakie jakiego jakiej jakis jakos jego jestem jestes jeszcze jutro kiedy kogo ktora ktore ktory
    ktos kurwa kurwo masz mnie moge moja moze mozna mozesz niech nich niego nigdy oraz
    potem przez raczej robi robisz sobie szary taka takie teraz tego tobie troche tutaj
    twoj twoja tylko wiem wiesz wszystko wtedy zawsze zeby znowu
    """.split()
)


def fold(text: str) -> str:
    """Male litery bez polskich znakow, zeby "grzańca" i "grzanca" sie zgadzaly."""
    text = text.lower().replace("ł", "l")
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def content_words(text: str) -> set[str]:
    """Znaczace slowa tekstu, bez polskich znakow i bez wypelniaczy."""
    words = re.findall(r"[a-z0-9]{4,}", fold(_PROTECTED_RE.sub(" ", text)))
    return {word for word in words if word not in _STOPWORDS}


def same_word(first: str, second: str) -> bool:
    """Zgrubne porownanie z odmiana: grzaniec/grzanca, drutek/drutkowi."""
    needed = max(4, min(len(first), len(second)) - 2)
    return first[:needed] == second[:needed]


def count_shared(first: set[str], second: set[str]) -> int:
    return sum(any(same_word(word, other) for other in second) for word in first)


def worth_learning(text: str) -> bool:
    """Odsiewa "xd", "ok", same linki i emotki, zeby nie placic za nie tokenami."""
    words = re.findall(r"[^\W\d_]{2,}", _PROTECTED_RE.sub(" ", text.lower()))
    words = [word for word in words if not re.fullmatch(r"x+d+|(?:ha|he|hi)+h?|lo+l|ok|no|elo", word)]
    return len(words) >= 2 and sum(map(len, words)) >= 9


def search_prefix(word: str) -> str:
    """Szeroki przedrostek do wyszukiwarki, dokladniej sprawdza potem same_word()."""
    return word[: max(4, len(word) - 4)]


def mentions_name(folded_text: str, name: str) -> bool:
    """Czy w tekscie (po fold()) pada nick, takze odmieniony."""
    words = re.findall(r"[a-z0-9]+", fold(name))
    if not words:
        return False

    phrase = r"\W+".join(re.escape(word) for word in words)
    if len(fold(name).strip()) >= 3 and re.search(rf"\b{phrase}\b", folded_text):
        return True

    first = words[0]
    if len(first) < 5 or first in _STOPWORDS:
        return False
    return re.search(rf"\b{re.escape(first[: max(4, len(first) - 2)])}\w{{0,5}}\b", folded_text) is not None
