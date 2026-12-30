"""Zycie w kanalach: organizmy, ktore jedza wiadomosci, mnoza sie, mutuja i zdychaja z glodu.

Jedzenie to pary sasiednich liter ("kurwa" = ku, ur, rw, wa). Kazdy organizm trawi tylko cztery pary
zapisane w swoim kodzie, wiec wygrywaja te, ktorych pary faktycznie padaja na czacie.
Tresci wiadomosci nie sa nigdzie zapisywane, w zupie sa tylko policzone pary.
"""

from __future__ import annotations

import colorsys
import io
import json
import math
import random
from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageDraw, ImageFont

from .words import tokens

# jedna tura zycia
TICK = 600
TICKS_PER_DAY = 86400 // TICK
MAX_POPULATION = 80
_FOUNDERS = 16
# koszt zycia rosnie z tlokiem: przy 28 osobnikach jest zwykly, przy 63 poltora raza wiekszy
_CROWD = 70
_MOUTHS = 4
# tyle energii dziennie daje zwykly dzien czatu, a przecietny organizm zuzywa 1 na ture
_DAILY_FOOD = 12_000
# ponizej tylu par dziennie serwer uznajemy za martwy, zeby jedno "siema" nie bylo uczta
_MIN_NORM = 300
_NORM_DAYS = 14
# srednio tyle par liter ma wiadomosc; tylko do pierwszego oszacowania normy
PAIRS_PER_MESSAGE = 20
# ile zupy zostaje na nastepna ture
_FRESH = 0.985
_BITE = 6.0
_LIFESPAN = 4 * TICKS_PER_DAY
_PREDATOR = 6
# od tylu osobnikow gatunek trafia do wydarzen
_KNOWN = 6
_HISTORY = 2 * TICKS_PER_DAY
_EVENTS = 5

# --- klotnia -------------------------------------------------------------------

_FIGHT_SECONDS = 300
_FIGHT_MESSAGES = 4
_FIGHT_BONUS = 3
_CURSES = ("kurw", "chuj", "huj", "jeb", "pierd", "pizd", "cwel", "debil", "idiot", "spierd", "szmat", "suk", "zamknij", "morde")


def is_angry(text: str) -> bool:
    """Wyzwisko, krzyk wielkimi literami albo kilka wykrzyknikow."""
    letters = [char for char in text if char.isalpha()]
    if text.count("!") >= 2 or (len(letters) >= 6 and sum(char.isupper() for char in letters) > 0.7 * len(letters)):
        return True
    return any(curse in word for word in tokens(text) for curse in _CURSES)


# --- organizmy -----------------------------------------------------------------


@dataclass(slots=True)
class Genome:
    # pary liter, ktore trawi
    mouths: list[str]
    # cechy 0-9: rozmiar, zeby (od 6 zjada innych), ostroznosc (ile zapasu zbiera przed podzialem), zmiennosc
    size: int
    teeth: int
    caution: int
    change: int

    def __str__(self) -> str:
        return f"{'-'.join(self.mouths)}-{self.size}{self.teeth}{self.caution}{self.change}"

    @property
    def predator(self) -> bool:
        return self.teeth >= _PREDATOR

    @property
    def upkeep(self) -> float:
        return 0.5 + self.size / 9 + self.teeth / 20

    @property
    def stomach(self) -> float:
        return 60 + 20 * self.size

    @property
    def digestion(self) -> float:
        return 1 - 0.08 * self.teeth

    @property
    def division(self) -> float:
        """Przy jakiej czesci pelnego zapasu sie dzieli."""
        return 0.55 + 0.04 * self.caution

    def mutated(self, rng: random.Random, found: str) -> Genome:
        """Kod potomka; found to para wylowiona z zupy, bo bakterie tez wlaczaja do siebie znalezione DNA."""
        chance = 0.02 + 0.015 * self.change

        def mouth(pair: str) -> str:
            if rng.random() >= chance:
                return pair
            if rng.random() < 0.5 and found:
                return found
            letter = rng.choice("abcdefghijklmnoprstuwxyz")
            return letter + pair[1] if rng.random() < 0.5 else pair[0] + letter

        def trait(value: int) -> int:
            return min(9, max(0, value + rng.choice((-1, 1)))) if rng.random() < 2 * chance else value

        return Genome(
            [mouth(pair) for pair in self.mouths],
            trait(self.size), trait(self.teeth), trait(self.caution), trait(self.change),
        )


@dataclass(slots=True)
class Organism:
    id: int
    species: str
    genome: Genome
    energy: float
    x: float
    y: float
    age: int = 0

    @property
    def fill(self) -> float:
        return self.energy / self.genome.stomach


@dataclass(slots=True)
class Species:
    # kod zalozyciela: potomek z dwiema innymi parami to juz nowy gatunek
    mouths: list[str]
    hue: float
    parent: str = ""
    known: bool = False


def _species_name(mouths: list[str], taken: Iterable[str], rng: random.Random) -> str:
    """Nazwa z kodu: ku, ni, xd -> Kunixdus."""
    stem = "".join(mouths[:3]).capitalize()
    endings = ["us", "ak", "ozaur", "ella", "oid", "ina", "ix", "on"]
    rng.shuffle(endings)
    taken = set(taken)
    for number in range(1, 1000):
        for ending in endings:
            name = stem + ending + (f" {number}" if number > 1 else "")
            if name not in taken:
                return name
    raise ValueError("brak wolnych nazw")


def _random_genome(rng: random.Random, soup: dict[str, float]) -> Genome:
    def pair() -> str:
        if soup and rng.random() < 0.5:
            return rng.choices(list(soup), list(soup.values()))[0]
        letters = rng.choice("bcdgjklmnprstwz") + rng.choice("aeiouy")
        return letters if rng.random() < 0.6 else letters[::-1]

    return Genome([pair() for _ in range(_MOUTHS)], rng.randint(2, 6), rng.randint(0, 7), rng.randint(2, 7), rng.randint(3, 7))


@dataclass(slots=True)
class World:
    channel_id: int
    message_id: int
    born: float
    # kiedy byla ostatnia tura
    ticked: float
    # ile par liter pada w zwykly dzien, srednia z ok. dwoch tygodni
    norm: float
    ticks: int = 0
    next_id: int = 1
    organisms: list[Organism] = field(default_factory=list)
    species: dict[str, Species] = field(default_factory=dict)
    soup: dict[str, float] = field(default_factory=dict)
    # [populacja, energia z wiadomosci] w kolejnych turach
    history: list[list[float]] = field(default_factory=list)
    # [chwila, opis]
    events: list[list] = field(default_factory=list)
    # czy w ostatniej turze byla klotnia
    fight: bool = False
    # pary liter od ostatniej tury i swieze zlosliwosci: kanal -> [(chwila, autor)]
    _fresh: Counter = field(default_factory=Counter)
    _fresh_pairs: int = 0
    _angry: dict[int, deque] = field(default_factory=lambda: defaultdict(lambda: deque(maxlen=20)))

    # --- zapis -----------------------------------------------------------------

    def dump(self) -> str:
        raw = asdict(self)
        for key in ("_fresh", "_fresh_pairs", "_angry"):
            del raw[key]
        for organism in raw["organisms"]:
            organism.update({key: round(organism[key], 2) for key in ("energy", "x", "y")})
        raw["soup"] = {pair: round(amount, 2) for pair, amount in self.soup.items()}
        return json.dumps(raw)

    @classmethod
    def load(cls, text: str) -> World:
        raw = json.loads(text)
        raw["organisms"] = [Organism(**{**item, "genome": Genome(**item["genome"])}) for item in raw["organisms"]]
        raw["species"] = {name: Species(**item) for name, item in raw["species"].items()}
        return cls(**raw)

    # --- jedzenie --------------------------------------------------------------

    def feed(self, channel_id: int, author_id: int, text: str, now: float) -> None:
        """Wiadomosc wpada do zupy; podczas klotni jest trzy razy bardziej pozywna."""
        angry = self._angry[channel_id]
        if is_angry(text):
            angry.append((now, author_id))
        while angry and now - angry[0][0] > _FIGHT_SECONDS:
            angry.popleft()
        fight = len(angry) >= _FIGHT_MESSAGES and len({author for _, author in angry}) >= 2
        self.fight = self.fight or fight
        # sciana tekstu nie jest warta wiecej niz porzadna wiadomosc
        pairs = [word[i:i + 2] for word in tokens(text[:500]) for i in range(len(word) - 1)][:120]
        self._fresh_pairs += len(pairs)
        for pair in pairs:
            self._fresh[pair] += _FIGHT_BONUS if fight else 1

    # --- tura ------------------------------------------------------------------

    def tick(self, now: float, rng: random.Random) -> bool:
        """Jedna tura; zwraca, czy byla w niej klotnia."""
        worth = _DAILY_FOOD / max(self.norm, _MIN_NORM)
        arrived = sum(self._fresh.values()) * worth
        soup = Counter({pair: amount * _FRESH for pair, amount in self.soup.items() if amount > 0.05})
        for pair, count in self._fresh.items():
            soup[pair] += count * worth
        self.norm += (self._fresh_pairs * TICKS_PER_DAY - self.norm) / (_NORM_DAYS * TICKS_PER_DAY)
        self._fresh.clear()
        self._fresh_pairs = 0
        fight, self.fight = self.fight, False

        if not self.organisms and (not self.ticks or sum(soup.values()) > 20):
            self._begin(now, rng, soup)
        self.soup = self._eat(soup)
        self._live(now, rng)
        self._hunt(now, rng)
        self._breed(rng)
        self._note_species(now)
        self.ticks += 1
        self.ticked = now
        self.history = [*self.history, [len(self.organisms), round(arrived, 1)]][-_HISTORY:]
        return fight

    def _say(self, now: float, text: str) -> None:
        self.events = [*self.events, [now, text]][-_EVENTS:]

    def _begin(self, now: float, rng: random.Random, soup: dict[str, float]) -> None:
        if self.ticks:
            self._say(now, "🌱 z resztek zupy powstało nowe życie")
        for _ in range(_FOUNDERS):
            genome = _random_genome(rng, soup)
            name = self._new_species(genome, "", rng.random(), rng)
            self._add(name, genome, 0.6 * genome.stomach, rng.random(), rng.random())

    def _new_species(self, genome: Genome, parent: str, hue: float, rng: random.Random) -> str:
        name = _species_name(genome.mouths, self.species, rng)
        self.species[name] = Species(list(genome.mouths), round(hue % 1, 3), parent)
        return name

    def _add(self, species: str, genome: Genome, energy: float, x: float, y: float) -> None:
        self.organisms.append(Organism(self.next_id, species, genome, energy, x, y))
        self.next_id += 1

    def _eat(self, soup: Counter) -> dict[str, float]:
        """Kazda pare dziela miedzy siebie ci, ktorzy ja trawia; wiekszy bierze wiecej, ale tylko do syta."""
        eaters: dict[str, list[Organism]] = defaultdict(list)
        for organism in self.organisms:
            for pair in set(organism.genome.mouths):
                eaters[pair].append(organism)
        room = {
            organism.id: min(_BITE + organism.genome.size, organism.genome.stomach - organism.energy)
            for organism in self.organisms
        }
        # od najrzadszych par, zeby specjalisci nie zapychali sie tym, co maja wszyscy
        for pair in sorted(eaters, key=lambda key: soup[key]):
            amount = soup[pair]
            appetite = {o.id: 1 + o.genome.size / 4 for o in eaters[pair]}
            total = sum(appetite.values())
            for organism in eaters[pair]:
                bite = min(amount * appetite[organism.id] / total, room[organism.id])
                room[organism.id] -= bite
                soup[pair] -= bite
                organism.energy += bite * organism.genome.digestion
        return {pair: left for pair, left in soup.items() if left > 0.05}

    def _live(self, now: float, rng: random.Random) -> None:
        alive = []
        # w tloku zyje sie drozej, dzieki temu populacja nie stoi na limicie ani latwo nie wymiera
        crowd = 0.6 + len(self.organisms) / _CROWD
        for organism in self.organisms:
            organism.age += 1
            # glodny rusza sie mniej i zuzywa mniej
            organism.energy -= crowd * organism.genome.upkeep * (0.25 + 0.75 * min(1, 2 * organism.fill))
            organism.x = min(1, max(0, organism.x + rng.gauss(0, 0.04)))
            organism.y = min(1, max(0, organism.y + rng.gauss(0, 0.04)))
            old = organism.age > _LIFESPAN and rng.random() < 0.02
            if organism.energy > 1 and not old:
                alive.append(organism)
        if self.organisms and not alive:
            self._say(now, "💀 wszystko wymarło. nowe życie powstanie, jak ktoś coś napisze")
        self.organisms = alive

    def _hunt(self, now: float, rng: random.Random) -> None:
        eaten: set[int] = set()
        for hunter in list(self.organisms):
            if not hunter.genome.predator or hunter.id in eaten or hunter.fill > 0.7 or rng.random() > 0.08:
                continue
            prey = [
                other for other in self.organisms
                if other.id not in eaten and not other.genome.predator
            ]
            # im mniej ofiar, tym trudniej je znalezc; inaczej drapiezniki wyjadlyby wszystko do zera
            if not prey or rng.random() > (len(prey) / 60) ** 2:
                continue
            victim = min(prey, key=lambda other: math.hypot(other.x - hunter.x, other.y - hunter.y))
            eaten.add(victim.id)
            hunter.energy = min(hunter.genome.stomach, hunter.energy + 15 + 0.7 * victim.energy)
            hunter.x, hunter.y = victim.x, victim.y
        self.organisms = [organism for organism in self.organisms if organism.id not in eaten]

    def _breed(self, rng: random.Random) -> None:
        pairs, amounts = list(self.soup), list(self.soup.values())
        for parent in rng.sample(self.organisms, len(self.organisms)):
            if len(self.organisms) >= MAX_POPULATION:
                return
            if parent.fill < parent.genome.division:
                continue
            genome = parent.genome.mutated(rng, rng.choices(pairs, amounts)[0] if pairs else "")
            origin = self.species[parent.species]
            name = parent.species
            if len(set(genome.mouths) & set(origin.mouths)) <= _MOUTHS - 2 and len(set(genome.mouths)) == _MOUTHS:
                name = self._new_species(genome, parent.species, origin.hue + rng.choice((-1, 1)) * rng.uniform(0.08, 0.2), rng)
            parent.energy /= 2
            self._add(
                name, genome, min(parent.energy, genome.stomach),
                min(1, max(0, parent.x + rng.gauss(0, 0.12))), min(1, max(0, parent.y + rng.gauss(0, 0.12))),
            )

    def _note_species(self, now: float) -> None:
        """Wydarzenia o gatunkach, ktore sie rozmnozyly, i porzadki po wymarlych."""
        counts = self.counts()
        for name, count in counts.items():
            species = self.species[name]
            if count >= _KNOWN and not species.known:
                species.known = True
                if species.parent:
                    self._say(now, f"🧬 nowy gatunek **{name}**, odłam {species.parent}")
        for name in [name for name in self.species if name not in counts]:
            if self.species.pop(name).known and self.organisms:
                self._say(now, f"🦴 wymarł **{name}**")

    # --- do opisu --------------------------------------------------------------

    def counts(self) -> Counter:
        return Counter(organism.species for organism in self.organisms)

    @property
    def fill(self) -> float:
        """Jak bardzo sa najedzone, srednio."""
        return sum(o.fill for o in self.organisms) / len(self.organisms) if self.organisms else 0.0

    def describe(self, fight: bool) -> str:
        """Stan swiata w dwoch zdaniach."""
        if not self.organisms:
            return "💀 pusto, wszystko wymarło. nowe życie powstanie, jak ktoś coś napisze"
        if fight:
            mood = "🔥 **uczta!** ktoś się kłóci, a kłótnia karmi trzy razy lepiej"
        elif self.fill < 0.3:
            mood = "🥀 **głód**, jedzenia nie starcza dla wszystkich"
        elif self.fill > 0.6:
            mood = "😋 **najedzone**, szykują się do podziału"
        else:
            mood = "🌿 **spokój**, jedzenia tyle, co zwykle"
        hunters = sum(organism.genome.predator for organism in self.organisms)
        return (
            f"{mood}\norganizmy: **{len(self.organisms)}**, gatunki: **{len(self.counts())}**, "
            f"drapieżniki: **{hunters}**, żołądki pełne w **{self.fill:.0%}**"
        )

    def describe_species(self, limit: int = 5) -> str:
        """Najliczniejsze gatunki i kod ich najlepiej najedzonego osobnika."""
        lines = []
        for name, count in self.counts().most_common(limit):
            best = max((o for o in self.organisms if o.species == name), key=lambda o: o.energy).genome
            lines.append(f"{'🦷' if best.predator else '🌿'} **{name}** ×{count}, kod `{best}`")
        return "\n".join(lines)


# --- obrazek -------------------------------------------------------------------

_FONT = Path(__file__).with_name("fonts") / "ComicNeue-Bold.ttf"
_WATER, _BACKGROUND, _INK, _MUTED, _GRID = "#10202a", "#191919", "#efefef", "#9c9c9c", "#303030"
_FOOD, _PEOPLE = "#8a4522", "#338ced"
_WIDTH, _HEIGHT, _TANK = 1000, 640, 470
_LEFT, _RIGHT, _TOP, _BOTTOM = 50, 980, 525, 610
_LABELS = 4


def render(world: World) -> bytes:
    """Akwarium z organizmami i zupa z liter, a pod nim dwie ostatnie doby."""
    scale = 2
    image = Image.new("RGB", (_WIDTH * scale, _HEIGHT * scale), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    fonts = {size: ImageFont.truetype(str(_FONT), size * scale) for size in (15, 18, 24, 32)}

    def text(x: float, y: float, value: str, size: int, color: str, anchor: str = "mm", stroke: int = 0) -> None:
        draw.text((x * scale, y * scale), value, font=fonts[size], fill=color, anchor=anchor, stroke_width=stroke * scale, stroke_fill=_WATER)

    def disc(x: float, y: float, radius: float, color: str | tuple[int, int, int]) -> None:
        draw.ellipse([value * scale for value in (x - radius, y - radius, x + radius, y + radius)], fill=color)

    draw.rectangle((0, 0, _WIDTH * scale, _TANK * scale), fill=_WATER)
    # zupa: najczestsze niezjedzone pary, w kazdej turze w innym miejscu
    rng = random.Random(world.ticks)
    soup = Counter(world.soup).most_common(45)
    for pair, amount in soup:
        share = amount / soup[0][1]
        size = 32 if share > 0.6 else 24 if share > 0.3 else 18
        text(rng.uniform(20, _WIDTH - 20), rng.uniform(20, _TANK - 20), pair, size, "#2b4a59")

    labels = {name for name, _ in world.counts().most_common(_LABELS)}
    captions = []
    for organism in sorted(world.organisms, key=lambda o: -o.genome.size):
        radius = 9 + 2.2 * organism.genome.size
        x = 45 + organism.x * (_WIDTH - 90)
        y = 45 + organism.y * (_TANK - 90)
        _draw_organism(draw, disc, organism, world.species[organism.species].hue, x, y, radius, scale)
        if organism.species in labels:
            labels.discard(organism.species)
            captions.append((x, y - radius - 16 if y > 80 else y + radius + 16, organism.species))
    for x, y, name in captions:
        half = fonts[15].getlength(name) / scale / 2
        text(min(max(x, half + 6), _WIDTH - half - 6), y, name, 15, _INK, stroke=2)

    _draw_history(draw, text, world.history, scale)
    output = io.BytesIO()
    image.resize((_WIDTH, _HEIGHT), Image.Resampling.LANCZOS).save(output, format="PNG", optimize=True)
    return output.getvalue()


def _draw_organism(draw, disc, organism: Organism, hue: float, x: float, y: float, radius: float, scale: int) -> None:
    """Glodny jest wyblakly, drapieznik ma kolce i zeby; kolor zalezy od gatunku."""
    genome = organism.genome
    life = min(1, max(0, organism.fill))

    def color(brightness: float) -> tuple[int, int, int]:
        return tuple(round(255 * value) for value in colorsys.hsv_to_rgb(hue, 0.25 + 0.5 * life, brightness * (0.5 + 0.5 * life)))

    rng = random.Random(organism.id)
    turn = rng.uniform(0, math.tau)

    def at(angle: float, distance: float) -> tuple[float, float]:
        return (x + math.cos(angle) * distance) * scale, (y + math.sin(angle) * distance) * scale

    legs = 6 + genome.caution
    for leg in range(legs):
        angle = turn + math.tau * leg / legs
        if genome.predator:
            draw.polygon([at(angle - 0.18, radius * 0.9), at(angle, radius * 1.45), at(angle + 0.18, radius * 0.9)], fill=color(0.75))
        else:
            draw.line([at(angle, radius * 0.9), at(angle + 0.25, radius * 1.35)], fill=color(0.65), width=2 * scale)
    waves, depth = rng.randint(3, 5), 0.04 + 0.01 * genome.change
    outline = [
        at(math.tau * step / 48, radius * (1 + depth * math.sin(waves * math.tau * step / 48 + turn))) for step in range(48)
    ]
    draw.polygon(outline, fill=color(0.9))
    side = radius * 0.36
    for eye in (-side, side):
        disc(x + eye, y - radius * 0.2, radius * 0.27, "#f4f4f4")
        disc(x + eye + radius * 0.06, y - radius * 0.17, radius * 0.13, "#101010")
    if genome.predator:
        mouth = [(x + radius * step / 4 * 0.5, y + radius * (0.3 if step % 2 else 0.6)) for step in range(-4, 5)]
        draw.line([(px * scale, py * scale) for px, py in mouth], fill="#f4f4f4", width=2 * scale)
    else:
        draw.arc(
            [value * scale for value in (x - radius * 0.3, y + radius * 0.05, x + radius * 0.3, y + radius * 0.5)],
            20, 160, fill="#101010", width=2 * scale,
        )


def _draw_history(draw, text, history: list[list[float]], scale: int) -> None:
    """Slupki to jedzenie z czatu, linia to liczba organizmow."""
    text(_LEFT, _TOP - 28, "ostatnie 2 doby:", 15, _MUTED, "lm")
    text(_LEFT + 125, _TOP - 28, "liczba organizmów", 15, _PEOPLE, "lm")
    text(_LEFT + 275, _TOP - 28, "jedzenie z czatu (bez skali)", 15, "#e76624", "lm")
    top = max([20, *(population for population, _ in history)])
    most = max([1, *(food for _, food in history)])

    def place(index: int, share: float) -> tuple[float, float]:
        # najnowsza tura zawsze po prawej
        x = _RIGHT - (len(history) - 1 - index) / (_HISTORY - 1) * (_RIGHT - _LEFT)
        return x * scale, (_BOTTOM - share * (_BOTTOM - _TOP)) * scale

    for value in (0, top):
        y = (_BOTTOM - value / top * (_BOTTOM - _TOP)) * scale
        draw.line((_LEFT * scale, y, _RIGHT * scale, y), fill=_GRID, width=scale)
        text(_LEFT - 10, y / scale, f"{value:.0f}", 15, _MUTED, "rm")
    for index, (_, food) in enumerate(history):
        if food:
            x, y = place(index, food / most)
            draw.line((x, _BOTTOM * scale, x, y), fill=_FOOD, width=2 * scale)
    points = [place(index, population / top) for index, (population, _) in enumerate(history)]
    if len(points) > 1:
        draw.line(points, fill=_PEOPLE, width=2 * scale, joint="curve")
    for ago, label in ((_HISTORY, "2 doby temu"), (_HISTORY / 2, "wczoraj o tej porze"), (0, "teraz")):
        x = _RIGHT - ago / _HISTORY * (_RIGHT - _LEFT)
        text(x, _BOTTOM + 16, label, 15, _MUTED, {_HISTORY: "lm", 0: "rm"}.get(ago, "mm"))
