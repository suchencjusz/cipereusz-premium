"""Anomalia pikselowa: ktory obrazek tygodnia najbardziej odstaje wygladem od reszty."""

from __future__ import annotations

from dataclasses import dataclass
from statistics import fmean, pstdev
from typing import NamedTuple

from PIL import ImageChops, ImageStat

from .memes import _flat, _open
from .seismo import number

DAYS = 7
# przy mniejszej liczbie obrazkow zaden nie moze odstawac o 3 sigmy, chocby byl nie wiem jaki
MIN_IMAGES = 12
EVIDENCE = 3.0
DISCOVERY = 5.0
# mniejszy rozrzut (w skali 0-255) to szum kompresji, a nie roznica w wygladzie
_MIN_SPREAD = 1.0


class Look(NamedTuple):
    """Sredni kolor obrazka i kolorowosc: srednia roznica miedzy najmocniejszym i najslabszym kanalem."""

    red: float
    green: float
    blue: float
    colorfulness: float

    @property
    def brightness(self) -> float:
        return (self.red + self.green + self.blue) / 3


# cecha: nazwa, jak ja policzyc, slowo na wiecej, slowo na mniej
_FEATURES = (
    ("jasność", lambda look: look.brightness, "jaśniejszy", "ciemniejszy"),
    ("kolorowość", lambda look: look.colorfulness, "bardziej kolorowy", "bardziej szary"),
    ("czerwony minus niebieski", lambda look: look.red - look.blue, "cieplejszy", "zimniejszy"),
    ("zielony minus reszta", lambda look: look.green - (look.red + look.blue) / 2, "bardziej zielony", "bardziej różowy"),
)


@dataclass(slots=True)
class Anomaly:
    id: int
    feature: str
    word: str
    value: float
    mean: float
    spread: float

    @property
    def sigma(self) -> float:
        return abs(self.value - self.mean) / self.spread


def measure(data: bytes) -> Look:
    """Liczone na miniaturze pierwszej klatki, wiec szybko takze dla duzych plikow."""
    image = _open(data)
    image.thumbnail((64, 64))
    bands = red, green, blue = _flat(image).split()
    strongest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    weakest = ImageChops.darker(ImageChops.darker(red, green), blue)
    return Look(*(ImageStat.Stat(band).mean[0] for band in (*bands, ImageChops.difference(strongest, weakest))))


def find(looks: dict[int, Look]) -> Anomaly | None:
    """Obrazek z najwiekszym odchyleniem w ktorejkolwiek z cech; None, gdy nie ma z czego wybrac."""
    if len(looks) < MIN_IMAGES:
        return None
    found: list[Anomaly] = []
    for name, value_of, more, less in _FEATURES:
        values = {key: value_of(look) for key, look in looks.items()}
        mean, spread = fmean(values.values()), pstdev(values.values())
        if spread < _MIN_SPREAD:
            continue
        key, value = max(values.items(), key=lambda item: abs(item[1] - mean))
        found.append(Anomaly(key, name, more if value > mean else less, value, mean, spread))
    return max(found, key=lambda anomaly: anomaly.sigma, default=None)


def verdict(sigma: float) -> str:
    if sigma >= DISCOVERY:
        return "**ODKRYCIE.** Próg 5σ przekroczony. Istnienie pierwiastka chaotycznego uznaje się za potwierdzone."
    if sigma >= EVIDENCE:
        return f"**POSZLAKA.** Do ogłoszenia pierwiastka chaotycznego brakuje {number(DISCOVERY - sigma)}σ."
    return "**BRAK ODKRYCIA.** Najdziwniejszy obrazek tygodnia mieści się w granicach przypadku."
