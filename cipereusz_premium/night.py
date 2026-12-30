"""Nocny model: wlasny serwer w sieci domowej (ollama, llama.cpp), ktory w nocy robi robote w tle.

Mowi tym samym api co openai, wiec wystarczy adres. Poza nocnymi godzinami bot go nie rusza,
a gdy nie odpowiada, zadania ida do chmury jak wczesniej. Kolejka po jednym zapytaniu,
bo procesor i tak liczy jedno naraz.
"""

from __future__ import annotations

import asyncio
import logging
import re
import socket
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import openai

log = logging.getLogger(__name__)
# osobny plik mysli.log, zeby rozumowanie nie zasypalo zwyklego loga
thoughts_log = logging.getLogger("mysli")

# model na procesorze pisze kilka slow na sekunde, a samo przeczytanie dlugiego pytania to minuty
TIMEOUT = 1800.0
_CHECK_TIMEOUT = 5.0
# jak dlugo wierzyc ostatniemu sprawdzeniu
_UP_FOR = 120.0
_DOWN_FOR = 60.0
# komputer budzi sie raz na tyle
_WAKE_EVERY = 600.0


def parse_hours(text: str) -> tuple[int, int] | None:
    """'3-9' -> (3, 9); godzina konca juz sie nie liczy. Przez polnoc tez: '23-6'."""
    match = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", text or "")
    if not match:
        return None
    start, end = int(match[1]) % 24, int(match[2]) % 24
    return (start, end) if start != end else None


def parse_until(text: str) -> datetime | None:
    """'2026-12-27 23:59' -> czas lokalny bez strefy; puste albo zle = brak."""
    try:
        return datetime.strptime((text or "").strip(), "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def in_hours(hours: tuple[int, int], hour: int) -> bool:
    start, end = hours
    return start <= hour < end if start < end else hour >= start or hour < end


# modele, ktore domyslnie mysla przed odpowiedzia, co na procesorze zjada minute
_THINKERS = ("qwen3", "deepseek-r1", "gpt-oss", "magistral")


# ile tokenow odpowiedzi dolozyc na myslenie
THINKING = {"low": 500, "medium": 1000, "high": 2000}


@dataclass(slots=True)
class Thought:
    at: datetime
    # pierwsza linijka instrukcji, po niej widac, co to bylo za zadanie
    task: str
    text: str
    answer: str
    seconds: float


def split_thought(message: Any) -> tuple[str, str]:
    """(rozumowanie, odpowiedz). Serwery oddaja je osobnym polem albo w <think>, czasem bez otwarcia."""
    content = message.content or ""
    thought = getattr(message, "reasoning", None) or getattr(message, "reasoning_content", None) or ""
    if "</think>" in content:
        inside, _, content = content.rpartition("</think>")
        thought = thought or inside
    elif content.lstrip().startswith("<think>"):
        # limit tokenow skonczyl sie w polowie myslenia
        thought, content = thought or content, ""
    return thought.replace("<think>", "").strip(), content.strip()


def _why(exc: Exception, model: str) -> str:
    """Powod bledu do /admin noc i /admin status."""
    if getattr(exc, "status_code", None) == 404:
        return f"brak modelu, zrób na serwerze: ollama pull {model}"
    if "context size" in str(exc) or "context length" in str(exc):
        return "pytanie nie mieści się w kontekście, ustaw w ollamie OLLAMA_CONTEXT_LENGTH=8192"
    return f"błąd {getattr(exc, 'status_code', None) or type(exc).__name__}"


def no_thinking(model: str) -> dict[str, Any]:
    """Ollama wylacza myslenie przez reasoning_effort (sam dopisek /no_think ignoruje)."""
    return {"reasoning_effort": "none"} if any(name in model.lower() for name in _THINKERS) else {}


def magic_packet(mac: str) -> bytes:
    digits = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(digits) != 12:
        raise ValueError(f"zly adres mac: {mac!r}")
    return b"\xff" * 6 + bytes.fromhex(digits) * 16


class NightModel:
    def __init__(
        self,
        url: str,
        model: str,
        hours: tuple[int, int],
        clock: Callable[[], datetime],
        *,
        always_until: datetime | None = None,
        api_key: str = "",
        wake_mac: str = "",
        wake_address: str = "255.255.255.255",
        think: str = "",
        vision_model: str = "",
    ) -> None:
        self.url = url
        self.model = model
        # osobny model do opisywania obrazkow na tym samym serwerze; pusty = opisuje chmura
        self.vision_model = vision_model
        self.hours = hours
        self.clock = clock
        # do tej chwili (czas lokalny) serwer pracuje cala dobe, a pomysly powstaja bez przerwy
        self.always_until = always_until
        self.client = openai.AsyncOpenAI(
            base_url=url, api_key=api_key or "lokalny", timeout=TIMEOUT, max_retries=0
        )
        self.wake_mac = wake_mac
        self.wake_address = wake_address
        self._lock = asyncio.Lock()
        self._checked = (float("-inf"), False)
        self._woken = float("-inf")
        # do /api i /admin noc
        self.answered = 0
        self.failures = 0
        self.last_reason = ""
        self.last_speed = 0.0
        # low, medium, high; puste = bez myslenia
        self.think = think if think in THINKING else ""
        self.thoughts: deque[Thought] = deque(maxlen=20)

    def always(self) -> bool:
        return self.always_until is not None and self.clock().replace(tzinfo=None) <= self.always_until

    def is_night(self) -> bool:
        return self.always() or in_hours(self.hours, self.clock().hour)

    def last_hour(self) -> bool:
        """Ostatnia godzina okna: dalej czekac nie ma sensu, zadania ida do chmury."""
        if self.always():
            return False
        return self.is_night() and not in_hours(self.hours, (self.clock().hour + 1) % 24)

    async def ready(self) -> bool:
        """Noc i serwer odpowiada. Spiacy komputer dostaje pakiet wake-on-lan."""
        if not self.is_night():
            return False
        checked_at, up = self._checked
        if time.monotonic() - checked_at < (_UP_FOR if up else _DOWN_FOR):
            return up
        up = await self.ping()
        if not up:
            self.wake()
        return up

    async def ping(self) -> bool:
        try:
            await self.client.with_options(timeout=_CHECK_TIMEOUT).models.list()
            up = True
        except Exception as exc:
            self.last_reason = f"nie odpowiada ({type(exc).__name__})"
            up = False
        self._checked = (time.monotonic(), up)
        return up

    def wake(self) -> None:
        if not self.wake_mac or time.monotonic() - self._woken < _WAKE_EVERY:
            return
        self._woken = time.monotonic()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.sendto(magic_packet(self.wake_mac), (self.wake_address, 9))
            log.info("noc: wyslany wake-on-lan do %s", self.wake_mac)
        except (OSError, ValueError):
            log.warning("noc: wake-on-lan nieudany", exc_info=True)

    async def _create(self, model: str, messages: list[dict[str, Any]], max_tokens: int, temperature: float) -> Any:
        request = {"model": model, "messages": messages, "temperature": temperature}
        if self.think and model == self.model:
            try:
                return await self.client.chat.completions.create(
                    **request, max_tokens=max_tokens + THINKING[self.think], reasoning_effort=self.think
                )
            except openai.BadRequestError as exc:
                if "think" not in str(exc).lower():
                    raise
                log.warning("noc: %s nie umie myslec, pytam bez: %s", self.model, str(exc)[:200])
                self.think = ""
        return await self.client.chat.completions.create(**request, max_tokens=max_tokens, **no_thinking(model))

    def _note(self, messages: list[dict[str, Any]], thought: str, answer: str, seconds: float) -> None:
        task = str(messages[0]["content"]).strip().split("\n")[0][:120]
        self.thoughts.append(Thought(self.clock(), task, thought, answer, seconds))
        thoughts_log.info("ZADANIE: %s (%.0fs)\nMYSLI:\n%s\nODPOWIEDZ:\n%s\n%s", task, seconds, thought, answer, "-" * 60)

    async def ask(self, messages: list[dict[str, Any]], max_tokens: int, temperature: float = 0.8, *, model: str = "") -> str:
        """Jedno zapytanie naraz; brak odpowiedzi oznacza serwer jako niedostepny na chwile."""
        model = model or self.model
        async with self._lock:
            started = time.monotonic()
            try:
                async with asyncio.timeout(TIMEOUT):
                    response = await self._create(model, messages, max_tokens, temperature)
                thought, text = split_thought(response.choices[0].message)
                elapsed = time.monotonic() - started
                if thought:
                    self._note(messages, thought, text, elapsed)
                if not text:
                    raise ValueError("pusta odpowiedz")
            except Exception as exc:
                self.failures += 1
                self.last_reason = _why(exc, model)
                # odrzucone pytanie albo brak modelu nie znaczy, ze serwer lezy
                if getattr(exc, "status_code", None) not in (400, 404):
                    self._checked = (time.monotonic(), False)
                raise
            tokens = int(getattr(getattr(response, "usage", None), "completion_tokens", 0) or 0)
            self.last_speed = tokens / elapsed if tokens and elapsed > 0 else 0.0
            self.answered += 1
            self.last_reason = ""
            log.info("noc: %s odpowiedzial w %.0fs (%d tokenow, %.1f/s)", model, elapsed, tokens, self.last_speed)
            return text

    def status(self) -> str:
        start, end = self.hours
        checked_at, up = self._checked
        if not self.is_night():
            state = "⚪ śpi, poza godzinami"
        elif checked_at == float("-inf"):
            state = "⚪ jeszcze nie sprawdzany"
        else:
            state = "🟢 gotowy" if up else f"🔴 {self.last_reason or 'nie odpowiada'}"
        speed = f", ostatnio {self.last_speed:.1f} tok/s" if self.last_speed else ""
        hours = f"cała doba do {self.always_until:%d.%m %H:%M}, potem {start}:00–{end}:00" if self.always() else (
            f"noc {start}:00–{end}:00"
        )
        return (
            f"{state} 🌙 `{self.model}` ({hours}), "
            f"odpowiedzi od startu: {self.answered}, błędy: {self.failures}{speed}"
            + (f", ostatni problem: {self.last_reason}" if up and self.last_reason else "")
        )
