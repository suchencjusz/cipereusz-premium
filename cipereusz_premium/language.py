"""Wlasny jezyk: dwie kopie bota graja w opisywanie obrazkow i same ustalaja, co znacza ich slowa.

Mowiacy widzi, o ktory z czterech obrazkow chodzi, i opisuje go slowami z wymyslonych sylab. Sluchajacy wybiera obrazek,
a potem dowiaduje sie tylko, ktory byl dobry; nikt mu nie mowi, co znaczylo slowo. Kazda kopia ma swoj slownik i widzi
jedynie slowa drugiej. Od nas maja sylaby i cechy obrazkow (kolor, ksztalt, tresc), slowa i szyk ustalaja same.
"""

from __future__ import annotations

import json
import random
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from PIL import Image, ImageOps, ImageStat

from .evolution import _label
from .memes import _flat, _open
from .text import fold

CHOICES = 4
CHANCE = 1 / CHOICES
# przy mniejszej liczbie obrazkow nie ma czego rozrozniac
MIN_PICTURES = 20
# rozmowy jednej nocy; tak malo, zeby postep bylo widac z dnia na dzien
ROUNDS = 20
EXAM_ROUNDS = 400
HISTORY = 60
# przy 22 znaczeniach bez limitu ktos by po prostu przeklikal wszystkie
GUESSES_PER_DAY = 3
_CELL = 400
_GAP = 10

SYLLABLES = ("ba", "du", "fo", "gi", "ka", "lu", "me", "ni", "po", "ra", "su", "to", "wi", "zu")
_LEARN = 0.25
_FORGET = 0.25
# slabsze skojarzenie znika ze slownika
_WEAK = 0.03

_COLORS = ("czerwony", "żółty", "zielony", "niebieski", "różowy")
_SHAPES = ("szeroki", "wysoki", "kwadratowy")
# tresc obrazka po poczatkach slow z jego opisu, bez polskich znakow
_CONTENT = {
    "kot": r"kot(?!l|w|ar)|koci",
    "pies": r"pies|psa\b|psem|psy\b|psow|szczeni",
    "inne zwierzę": r"zwierz|ptak|kon\b|konia|malp|ryb[ay]|swini|krow|zab[aey]\b|mysz|szczur|niedzwied|golab|golebi|ges\b|kaczk",
    "człowiek": r"mezczyzn|kobiet|osob(?:[aye]|om|ach|ami|\b)|czlowiek|ludzi|chlop|dziewczyn|dzieck|dzieci|facet|postac",
    "jedzenie": r"jedzeni|kebab|pizz|burger|talerz|zup[aeyi]\b|mies(?:o|a\b|em\b|n)|chleb|kanapk|ciast|obiad|frytk",
    "picie": r"piw[oa]\b|piwem|piwk|butelk|puszk|kaw[aey]\b|napoj|wodk|kubek|kubk|szklank",
    "pojazd": r"samochod|auto\b|auta\b|pojazd|pociag|autobus|tramwaj|rower|motocykl|ciezarow|samolot",
    "ekran": r"ekran|zrzut|komputer|monitor|telefon|laptop|interfejs|okno program",
    "rysunek": r"rysun|komiks|animowan|kreskowk|anime|grafik|ilustracj|mem\b",
    "budynek": r"budyn|dom\b|domu\b|blok[iu]?\b|ulic|kosciol|sklep|miast",
}
_CONTENT_RES = {name: re.compile(rf"\b(?:{pattern})") for name, pattern in _CONTENT.items()}
_QUOTED_RE = re.compile(r"[„\"“”«][^„\"“”«»]*[\"“”»]")
_TEXT_RE = re.compile(r"\b(?:napis|tekst|podpis)")

# cecha -> jej rodzaj; rodzaje maja w zdaniu stala kolejnosc, jesli kopie sie na nia zgodza
KINDS = {
    **dict.fromkeys(("ciemny", "jasny", "szary", *_COLORS), "kolor"),
    **dict.fromkeys(_SHAPES, "kształt"),
    **dict.fromkeys((*_CONTENT, "napis"), "treść"),
}
MEANINGS = tuple(KINDS)
_ORDER = ("kolor", "kształt", "treść")
Features = frozenset[str]


# --- co widac na obrazku --------------------------------------------------------


def look(data: bytes) -> list[str]:
    """Kolor i ksztalt obrazka, z miniatury pierwszej klatki."""
    image = _open(data)
    ratio = image.width / image.height
    image.thumbnail((48, 48))
    hue, saturation, value = _flat(image).convert("HSV").split()
    brightness, colorfulness = ImageStat.Stat(value).mean[0], ImageStat.Stat(saturation).mean[0]
    if brightness < 60:
        color = "ciemny"
    elif colorfulness < 45:
        color = "jasny" if brightness > 185 else "szary"
    else:
        votes = [0] * len(_COLORS)
        for h, s, v in zip(hue.tobytes(), saturation.tobytes(), value.tobytes()):
            # granice barw w skali 0-255
            votes[0 if h < 18 or h >= 240 else 1 if h < 46 else 2 if h < 120 else 3 if h < 185 else 4] += s * v
        color = _COLORS[votes.index(max(votes))]
    return [color, "szeroki" if ratio > 1.2 else "wysoki" if ratio < 0.83 else "kwadratowy"]


def content(description: str) -> list[str]:
    """Co jest na obrazku wedlug opisu; przepisany napis liczy sie tylko jako napis."""
    text = fold(_QUOTED_RE.sub(" napis ", description))
    found = [name for name, pattern in _CONTENT_RES.items() if pattern.search(text)]
    return found + ["napis"] * bool(_TEXT_RE.search(text))


# --- jedna kopia bota -----------------------------------------------------------


@dataclass(slots=True)
class Speaker:
    # slowo -> cecha -> jak mocno sie z nia kojarzy, 0-1
    words: dict[str, dict[str, float]] = field(default_factory=dict)
    # rodzaj cechy -> miejsce w zdaniu, mniejsze jest wczesniej
    place: dict[str, float] = field(default_factory=dict)

    def meaning(self, word: str) -> str:
        known = self.words.get(word)
        return max(known, key=known.get) if known else ""

    def word_for(self, feature: str) -> str:
        """Najpewniejsze slowo, ktore znaczy wlasnie to; pusty tekst, gdy takiego nie ma."""
        found = [word for word in self.words if self.meaning(word) == feature]
        return max(found, key=lambda word: self.words[word][feature], default="")

    def say(self, target: Features, others: list[Features], rng: random.Random) -> list[tuple[str, str]]:
        """Najkrotszy opis, ktory pasuje tylko do target: (slowo, cecha) w swoim szyku. Brakujace slowa wymysla."""
        chosen: list[str] = []
        left = [other for other in others if not target <= other]
        while left:
            # sorted, bo kolejnosc w zbiorze zmienia sie po kazdym uruchomieniu
            best = max(sorted(target - set(chosen)), key=lambda f: (sum(f not in other for other in left), rng.random()))
            chosen.append(best)
            left = [other for other in left if best in other]
        chosen.sort(key=lambda feature: self.place[KINDS[feature]])
        said = []
        for feature in chosen:
            word = self.word_for(feature)
            if not word:
                word = invent(self.words, rng)
                self.words[word] = {feature: _LEARN}
            said.append((word, feature))
        return said

    def pick(self, words: list[str], pictures: list[Features], rng: random.Random) -> int:
        """Numer obrazka, do ktorego slowa najlepiej pasuja; bez zrozumialych slow los."""
        def fit(picture: Features) -> float:
            return sum(max((self.words.get(word, {}).get(f, 0) for f in picture), default=0) for word in words)

        return max(range(len(pictures)), key=lambda index: (round(fit(pictures[index]), 6), rng.random()))

    def _strengthen(self, word: str, feature: str) -> None:
        known = self.words.setdefault(word, {})
        known[feature] = known.get(feature, 0) + _LEARN * (1 - known.get(feature, 0))

    def _weaken(self, word: str, features: list[str]) -> None:
        known = self.words.get(word, {})
        for feature in features:
            known[feature] *= 1 - _FORGET
            if known[feature] < _WEAK:
                del known[feature]
        if not known:
            self.words.pop(word, None)

    def _prefer(self, word: str, feature: str) -> None:
        """Slowo sie sprawdzilo, wiec jego synonimy slabna."""
        for other in [other for other in self.words if other != word and feature in self.words[other]]:
            self._weaken(other, [feature])

    def heard(self, words: list[str], target: Features, others: list[Features], hit: bool) -> None:
        """Sluchajacy wie tylko, ktory obrazek byl dobry: slowo moze znaczyc kazda z jego cech."""
        for word in words:
            telling = [feature for feature in sorted(target) if any(feature not in other for other in others)]
            for feature in telling:
                self._strengthen(word, feature)
            self._weaken(word, [feature for feature in self.words[word] if feature not in target])
            if hit:
                self._prefer(word, self.meaning(word))
        # przejmuje szyk rozmowcy: pierwsze slowo troche wczesniej, ostatnie troche pozniej
        kinds = [KINDS[self.meaning(word)] for word in words if word in self.words]
        if hit and kinds and kinds[0] != kinds[-1]:
            self.place[kinds[0]] -= 0.1
            self.place[kinds[-1]] += 0.1

    def spoke(self, said: list[tuple[str, str]], hit: bool) -> None:
        for word, feature in said:
            if hit:
                self._strengthen(word, feature)
                self._prefer(word, feature)
            else:
                self._weaken(word, [feature])


def invent(taken: dict[str, dict[str, float]], rng: random.Random) -> str:
    """Nowe slowo z dwoch sylab, a gdy takie sie skoncza, z trzech."""
    for length in (2, 2, 2, 2, 3, 4):
        word = "".join(rng.sample(SYLLABLES, length))
        if word not in taken:
            return word
    return "".join(rng.choices(SYLLABLES, k=6))


# --- jezyk serwera --------------------------------------------------------------


@dataclass(slots=True)
class Night:
    day: str
    # jaka czesc egzaminu zdana: na obrazkach, ktorych nie bylo na lekcjach
    score: float
    words: int


@dataclass(slots=True)
class Puzzle:
    words: list[str]
    pictures: list[int]
    # numer dobrego obrazka na liscie
    answer: int


@dataclass(slots=True)
class Language:
    speakers: list[Speaker]
    nights: list[Night] = field(default_factory=list)
    # znaczenia odgadniete przez ludzi: cecha -> id osoby
    solved: dict[str, int] = field(default_factory=dict)
    # zagadki obrazkowe ludzi: trafione i wszystkie
    human_hits: int = 0
    human_tries: int = 0
    # proby odgadniecia slow z jednego dnia: id osoby -> ile
    guess_day: str = ""
    guesses: dict[str, int] = field(default_factory=dict)

    @classmethod
    def new(cls, rng: random.Random) -> Language:
        return cls([Speaker(place={kind: rng.random() for kind in _ORDER}) for _ in range(2)])

    @classmethod
    def load(cls, text: str) -> Language:
        raw = json.loads(text)
        raw["speakers"] = [Speaker(**item) for item in raw["speakers"]]
        raw["nights"] = [Night(**item) for item in raw["nights"]]
        return cls(**raw)

    def dump(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    def dictionary(self) -> dict[str, str]:
        """Slowo -> znaczenie, tylko te, co do ktorych obie kopie sie zgadzaja."""
        first, second = self.speakers
        found = {}
        for feature in MEANINGS:
            word = first.word_for(feature)
            if word and word == second.word_for(feature):
                found[word] = feature
        return found

    def guess(self, word: str, feature: str, user_id: int, day: str) -> bool | None:
        """Czy slowo znaczy wlasnie to; None, gdy ta osoba wykorzystala juz proby na dzis."""
        if self.guess_day != day:
            self.guess_day, self.guesses = day, {}
        used = self.guesses.get(str(user_id), 0)
        if used >= GUESSES_PER_DAY:
            return None
        self.guesses[str(user_id)] = used + 1
        if self.dictionary().get(word) != feature:
            return False
        self.solved.setdefault(feature, user_id)
        return True

    def order(self) -> tuple[str, ...]:
        """Szyk zdania, gdy obie kopie maja ten sam, inaczej pusty."""
        first, second = (tuple(sorted(_ORDER, key=speaker.place.get)) for speaker in self.speakers)
        return first if first == second else ()

    def _talk(self, scene: list[Features], speaker: Speaker, listener: Speaker, rng: random.Random, learn: bool) -> bool:
        """Jedna rozmowa o pierwszym obrazku; sluchajacy widzi obrazki potasowane."""
        target, others = scene[0], scene[1:]
        said = speaker.say(target, others, rng)
        words = [word for word, _ in said]
        order = rng.sample(range(len(scene)), len(scene))
        hit = order[listener.pick(words, [scene[index] for index in order], rng)] == 0
        if learn:
            speaker.spoke(said, hit)
            listener.heard(words, target, others, hit)
        return hit

    def night(self, pictures: dict[int, Features], day: str, rng: random.Random, rounds: int = ROUNDS) -> Night:
        """Lekcja i egzamin. Co piaty obrazek jest tylko na egzaminie."""
        lesson = [features for key, features in sorted(pictures.items()) if key % 5]
        exam = [features for key, features in sorted(pictures.items()) if not key % 5]
        for number in range(rounds):
            scene = draw(lesson, rng)
            if scene is not None:
                self._talk(scene, *self.speakers[::1 if number % 2 else -1], rng, True)
        # egzamin na kopii, zeby niczego nie uczyl ani nie dopisywal slow
        copy, hits, asked = Language.load(self.dump()), 0, 0
        for number in range(EXAM_ROUNDS):
            scene = draw(exam, rng) or draw(lesson, rng)
            if scene is not None:
                asked += 1
                hits += copy._talk(scene, *copy.speakers[::1 if number % 2 else -1], rng, False)
        result = Night(day, hits / asked if asked else 0.0, len(self.dictionary()))
        self.nights = [*self.nights, result][-HISTORY:]
        return result

    def puzzle(self, pictures: dict[int, Features], rng: random.Random) -> Puzzle | None:
        """Zagadka dla ludzi, tylko ze slow, ktore obie kopie rozumieja tak samo."""
        agreed = self.dictionary()
        keys = list(pictures)
        for _ in range(200):
            target = rng.choice(keys) if keys else None
            others = [key for key in keys if key != target and not pictures[target] <= pictures[key]]
            if len(others) < CHOICES - 1:
                continue
            others = rng.sample(others, CHOICES - 1)
            speaker = Speaker(**json.loads(json.dumps(asdict(self.speakers[0]))))
            words = [word for word, _ in speaker.say(pictures[target], [pictures[key] for key in others], rng)]
            if all(word in agreed for word in words):
                shown = rng.sample([target, *others], CHOICES)
                return Puzzle(words, shown, shown.index(target))
        return None


def draw(pictures: list[Features], rng: random.Random) -> list[Features] | None:
    """Cztery obrazki, a pierwszego da sie opisac tak, zeby nie pasowal do zadnego innego."""
    for _ in range(50):
        if len(pictures) < CHOICES:
            return None
        target, *others = rng.sample(pictures, CHOICES)
        if not any(target <= other for other in others):
            return [target, *others]
    return None


def sheet(files: list[Path]) -> Image.Image:
    """Obrazki zagadki z numerami, w calosci, bo ksztalt tez moze byc podpowiedzia."""
    step = _CELL + _GAP
    result = Image.new("RGB", (2 * step + _GAP, 2 * step + _GAP), (20, 20, 24))
    for index, file in enumerate(files):
        image = _open(file.read_bytes())
        image.thumbnail((2 * _CELL, 2 * _CELL))
        corner = _GAP + index % 2 * step, _GAP + index // 2 * step
        result.paste(ImageOps.pad(_flat(image), (_CELL, _CELL), color=(54, 54, 62)), corner)
        _label(result, corner, str(index + 1), 48)
    return result
