"""Fraktal z burzy magnetycznej: odwzorowanie standardowe Chirikova sterowane indeksem Kp.

To prosty model czastki w polu magnetycznym, ktora co chwile dostaje kopniaka o sile K. Przy slabych kopniakach
tory sa gladkie, przy silnych robi sie chaos, w ktorym zostaja tylko wyspy porzadku. Kp ustawia sile kopniakow,
wiec im wieksza burza, tym wiecej chaosu. Kazdy piksel to inny punkt startu, a kolor to srednia z jego toru.
"""

from __future__ import annotations

import io
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import numpy as np
from PIL import Image

# Kp szacowane na biezaco, co minute; oficjalne wychodzi dopiero po trzech godzinach
NOAA_URL = "https://services.swpc.noaa.gov/json/planetary_k_index_1m.json"
KP_MAX = 9.0
SIZE = 1000

# NOAA co 3 godziny zaczyna szacunek od zera, wiec sam ostatni odczyt pokazywalby spokoj w srodku burzy
_WINDOW = timedelta(hours=3)
_TAU = 2 * math.pi
# krotki tor daje smugi, dlugi zamienilby chaos w szum
_STEPS = 18
_CHAOS_SIZE, _CHAOS_STEPS = 200, 300
# sasiednie tory oddalaja sie wykladniczo: powyzej tego tempa to chaos
_CHAOS_RATE = 0.04
# od spokojnej zielonej zorzy do czerwonej; miedzy progami kolory sie mieszaja
_PALETTES = (
    (0.0, ("#03071a", "#07304a", "#0b8f7a", "#5df2a0", "#f2ffe6")),
    (3.5, ("#05061d", "#2a2a80", "#1fa89a", "#a8f57a", "#fffbd8")),
    (5.0, ("#08051f", "#4a1a8a", "#b03ab8", "#ff9ad0", "#fff6e8")),
    (6.5, ("#0d0420", "#5a1480", "#d02a8a", "#ff9a5a", "#fff3cf")),
    (9.0, ("#0a0208", "#6b0a24", "#e0261c", "#ff9f1f", "#fff6d0")),
)
_STORMS = ("", "słaba burza", "umiarkowana burza", "silna burza", "bardzo silna burza", "ekstremalna burza")


@dataclass(slots=True, frozen=True)
class Reading:
    kp: float
    at: int


def parse_kp(text: str) -> Reading:
    """Najwyzszy odczyt z ostatnich 3 godzin i czas najnowszego; ValueError, gdy NOAA nie przyslala zadnego."""
    readings = [
        (datetime.fromisoformat(row["time_tag"]).replace(tzinfo=timezone.utc), float(row["estimated_kp"]))
        for row in json.loads(text) if row.get("estimated_kp") is not None
    ]
    if not readings:
        raise ValueError("brak odczytow Kp")
    newest = max(at for at, _ in readings)
    kp = max(kp for at, kp in readings if newest - at < _WINDOW)
    return Reading(min(KP_MAX, max(0.0, kp)), int(newest.timestamp()))


def describe(kp: float) -> str:
    """Skala burz G1-G5 z NOAA; 9- (8,67) to jeszcze G4."""
    level = 5 if kp >= KP_MAX else min(4, round(kp) - 4)
    if level >= 1:
        return f"{_STORMS[level]} (G{level})"
    return "niespokojnie, ale to jeszcze nie burza" if round(kp) == 4 else "spokój"


def _kick(kp: float) -> float:
    """Sila kopniakow; od okolo 0,97 (Kp 2,7) chaos rozlewa sie na caly obraz."""
    return 0.15 + 0.3 * kp


def _start(size: int) -> tuple[np.ndarray, np.ndarray]:
    """Gorna polowa obrazu: dolna jest taka sama, tylko obrocona."""
    axis = (np.arange(size, dtype=np.float32) + 0.5) / size
    return np.meshgrid(axis * _TAU, (axis[: size // 2] - 0.5) * _TAU)


def chaos(kp: float) -> float:
    """Jaka czesc obrazu zajmuje chaos (wykladnik Lapunowa powyzej progu)."""
    x, p = _start(_CHAOS_SIZE)
    dx, dp, growth = np.ones_like(x), np.zeros_like(x), np.zeros_like(x)
    kick = _kick(kp)
    for _ in range(_CHAOS_STEPS):
        dp += kick * np.cos(x) * dx
        dx += dp
        p += kick * np.sin(x)
        x = (x + p) % _TAU
        length = np.hypot(dx, dp)
        growth += np.log(length)
        dx /= length
        dp /= length
    return float((growth / _CHAOS_STEPS > _CHAOS_RATE).mean())


def _stretch(values: np.ndarray) -> np.ndarray:
    low, high = np.percentile(values[::8, ::8], (1, 99))
    return np.clip((values - low) / (high - low), 0, 1)


def _colors(kp: float) -> np.ndarray:
    """1024 kolory od najciemniejszego do najjasniejszego."""
    stops = [[[int(color[i:i + 2], 16) for i in (1, 3, 5)] for color in colors] for _, colors in _PALETTES]
    levels = [level for level, _ in _PALETTES]
    upper = next(i for i in range(1, len(levels)) if kp <= levels[i])
    share = (kp - levels[upper - 1]) / (levels[upper] - levels[upper - 1])
    mixed = np.array(stops[upper - 1]) * (1 - share) + np.array(stops[upper]) * share
    ramp = np.linspace(0, len(mixed) - 1, 1024)
    return np.stack([np.interp(ramp, range(len(mixed)), mixed[:, i]) for i in range(3)], axis=-1).astype(np.uint8)


def render(kp: float) -> bytes:
    """PNG; ten sam Kp daje zawsze ten sam obraz."""
    x, p = _start(SIZE * 2)
    place, speed = np.zeros_like(x), np.zeros_like(x)
    kick = _kick(kp)
    for _ in range(_STEPS):
        p += kick * np.sin(x)
        x += p
        place += np.cos(x)
        speed += np.cos(p)
    shade = np.abs(_stretch(speed) - _stretch(place))
    half = _colors(kp)[(shade * 1023).astype(np.uint16)]
    image = Image.fromarray(np.concatenate([half, half[::-1, ::-1]]))
    output = io.BytesIO()
    image.resize((SIZE, SIZE), Image.Resampling.LANCZOS).save(output, format="PNG")
    return output.getvalue()
