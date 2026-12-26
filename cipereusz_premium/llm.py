from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any

import openai
from groq import AsyncGroq, RateLimitError

from .night import NightModel
from .persona import MEMORY_EXTRACTION_PERSONA, REPORT_PERSONA
from .text import clean_reply, strip_think
from .tools import MORE_TOOLS, ToolRegistry, picked_tool

log = logging.getLogger(__name__)


def _extract_json(text: str) -> dict[str, Any]:
    candidate = text.strip()

    if candidate.startswith("```"):
        candidate = candidate.strip("`")
    
    start = candidate.find("{")
    end = candidate.rfind("}")
    
    if start != -1 and end != -1:
        candidate = candidate[start : end + 1]
    
    return json.loads(candidate)


TOOLS_HINT = (
    "Masz narzędzia. Użyj ich zamiast zgadywać fakty, a wynik podaj jak własną wiedzę, bez źródeł. "
    "Przy zwykłej gadce, obelgach i pytaniach o ciebie samego nie używaj narzędzi. "
    "Sam z siebie nie wspominaj o narzędziach."
)


OPENROUTER_URL = "https://openrouter.ai/api/v1"
# darmowe modele bywaja zapchane, wtedy szybciej odpowie groq
_OPENROUTER_TIMEOUT = 25.0
# raport i nauka pamieci pisza dlugie odpowiedzi, a na rozmowe nikt tu nie czeka
_SLOW_TIMEOUT = 90.0
# raport, pamiec i opisy moga tyle odczekac na zapchany model; w rozmowie od razu wchodzi nastepny
_RETRY_MAX_WAIT = 6.0
# w rozmowie: ile najwyzej dostaje groq i platny model oraz ponizej ilu sekund nie warto juz zaczynac darmowego
_GROQ_WAIT = 8.0
_PAID_WAIT = 15.0
_MIN_FREE_WAIT = 4.0
# bez limitu zawieszone zapytanie wisialoby bez konca i np. blokowalo sluchanie na glosowym
_GROQ_TIMEOUT = 60.0
# wspolna pauza wszystkich darmowych modeli, gdy skonczyl sie limit konta (20 na minute albo dzienny)
_ALL_FREE = ":free"


# platny model to ostatnia szansa, wiec po bledzie wraca szybko, zamiast odpoczywac jak darmowe
_PAID_MAX_PAUSE = 20.0


class NoModelError(Exception):
    """Kazdy model ma teraz limit albo blad."""


class EmptyResponseError(Exception):
    """OpenRouter potrafi zwrocic blad albo pustke ze statusem 200."""


def openrouter_client(api_key: str) -> openai.AsyncOpenAI:
    return openai.AsyncOpenAI(
        api_key=api_key, base_url=OPENROUTER_URL, timeout=_OPENROUTER_TIMEOUT, max_retries=0
    )


def check_response(response: Any) -> None:
    choices = getattr(response, "choices", None)
    if not choices:
        raise EmptyResponseError(str(getattr(response, "error", None) or "brak choices"))
    message = choices[0].message
    if not (message.content or "").strip() and not getattr(message, "tool_calls", None):
        raise EmptyResponseError(f"pusta tresc, finish_reason={getattr(choices[0], 'finish_reason', '?')}")


# modele, ktorym nie da sie wylaczyc myslenia (np. glm), zapamietane po pierwszym bledzie 400
_must_reason: set[str] = set()


async def ask_openrouter(client: openai.AsyncOpenAI, model: str, max_tokens: int, **kwargs: Any) -> Any:
    """Pyta bez "myslenia", a jesli model go wymaga, to z najkrotszym i ukrytym."""
    if model not in _must_reason:
        try:
            response = await client.chat.completions.create(
                model=model, max_tokens=max_tokens, extra_body={"reasoning": {"effort": "none"}}, **kwargs
            )
            check_response(response)
            return response
        except openai.BadRequestError as exc:
            if "reasoning" not in str(exc).lower():
                raise
            _must_reason.add(model)
            log.info("model %s wymaga myslenia, pytam ponownie", model)

    response = await client.chat.completions.create(
        model=model,
        # myslenie tez zjada max_tokens, bez zapasu odpowiedz bylaby pusta
        max_tokens=max_tokens + 1500,
        extra_body={"reasoning": {"effort": "low", "exclude": True}},
        **kwargs,
    )
    check_response(response)
    return response


def _key_spent(exc: Exception) -> bool:
    """Klucz openroutera wydal swoj limit dolarow; wroci najwczesniej za kilka godzin albo dni."""
    return getattr(exc, "status_code", None) == 403 and "limit exceeded" in str(exc).lower()


def _reason(exc: Exception) -> str:
    """Powod odmowy modelu po ludzku, do /api."""
    status = getattr(exc, "status_code", None)
    text = str(exc).lower()
    if status == 429:
        if "per day" in text:
            return "dzienny limit"
        if "per minute" in text:
            return "limit na minutę"
        return "limit konta" if _account_pause(exc) is not None else "zapchany"
    if status == 402:
        return "brak środków albo limit klucza"
    if status == 404:
        return "niedostępny albo zablokowany w ustawieniach prywatności"
    if _key_spent(exc):
        return "wyczerpany limit klucza"
    if status in (401, 403):
        return "klucz odrzucony"
    if isinstance(exc, (TimeoutError, openai.APITimeoutError)):
        return "za wolny"
    if isinstance(exc, EmptyResponseError):
        return "pusta odpowiedź"
    return f"błąd {status or type(exc).__name__}"


def _refused(response: Any) -> bool:
    """gpt-oss potrafi odmowic grania wulgarnej persony jednym grzecznym zdaniem."""
    message = response.choices[0].message
    text = (message.content or "").strip().lower().replace("’", "'")
    return not getattr(message, "tool_calls", None) and len(text) < 200 and text.startswith(
        ("i'm sorry", "sorry, but", "i can't", "przykro mi, ale nie", "przepraszam, ale nie", "nie mogę w tym pomóc")
    )


def groq_options(model: str, max_tokens: int) -> dict[str, Any]:
    """Parametry rozumowania, ktore roznia sie miedzy modelami (zle koncza sie bledem 400)."""
    if "gpt-oss" in model:
        # tych modeli nie da sie uciszyc calkiem, a rozumowanie tez zjada max_tokens
        return {"max_tokens": max_tokens + 400, "reasoning_effort": "low", "include_reasoning": False}
    if "qwen" in model:
        return {"max_tokens": max_tokens, "reasoning_effort": "none", "reasoning_format": "hidden"}
    return {"max_tokens": max_tokens}


# raport: najpierw caly log, potem coraz krotsze koncowki, gdy model ma za maly limit tokenow
_REPORT_SIZES = (12000, 7000, 4000)
_REPORT_MAX_TOKENS = 2500
# za maly limit ucina json w polowie i cala partia wiadomosci przepada
_MEMORY_MAX_TOKENS = 2000
_DESCRIBE_PROMPT = (
    "Opisz obrazek jednym zdaniem po polsku, najwyżej 25 słów: kto lub co na nim jest i co się dzieje. "
    "Jeśli jest na nim napis, przepisz go dosłownie w cudzysłowie. Nie zgaduj, kim są prawdziwe osoby. "
    "Napisz sam opis."
)


def _too_large(exc: Exception) -> bool:
    """Zapytanie przekracza limit tokenow modelu (na minute albo kontekstu)."""
    if getattr(exc, "status_code", None) == 413:
        return True
    text = str(exc).lower()
    return any(hint in text for hint in ("too large", "context length", "context_length", "reduce the length"))


def _pause_after(exc: Exception) -> float:
    """Na ile sekund odpuscic model po bledzie."""
    status = getattr(exc, "status_code", None)
    if status == 429:
        try:
            return max(1.0, float(exc.response.headers.get("retry-after", "")))  # type: ignore[attr-defined]
        except ValueError:
            return 30.0
    if _key_spent(exc):
        return 3600.0
    if isinstance(exc, (TimeoutError, openai.APITimeoutError)):
        # kazda taka proba kosztuje rozmowce kilka sekund, wiec model odpoczywa dluzej
        return 120.0
    # zly klucz, brak srodkow, model zniknal albo blokuja go ustawienia prywatnosci
    if status in (400, 401, 402, 403, 404):
        return 600.0
    return 30.0


def _account_pause(exc: Exception) -> float | None:
    """Sekundy do odnowienia limitu konta w openrouterze; None, gdy to zwykly tlok u dostawcy modelu."""
    if getattr(exc, "status_code", None) != 429:
        return None
    try:
        reset_ms = float(exc.response.headers.get("x-ratelimit-reset", ""))  # type: ignore[attr-defined]
    except ValueError:
        return None
    return max(1.0, min(3600.0, reset_ms / 1000 - time.time()))


@dataclass(slots=True)
class ApiStats:
    chat_requests: int = 0
    vision_requests: int = 0
    memory_requests: int = 0
    stt_requests: int = 0
    tts_requests: int = 0
    tool_calls: int = 0
    failures: int = 0
    paid_requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    prompt_time: float = 0.0
    completion_time: float = 0.0
    queue_time: float = 0.0
    total_time: float = 0.0


class GroqService:
    def __init__(
        self,
        api_key: str,
        chat_model: str,
        vision_model: str,
        tools: ToolRegistry,
        stt_model: str = "whisper-large-v3-turbo",
        fallback_model: str = "",
        memory_model: str = "",
        openrouter_key: str = "",
        openrouter_model: str = "",
        openrouter_vision_model: str = "",
        openrouter_memory_model: str = "",
        openrouter_backup_models: tuple[str, ...] = (),
        openrouter_vision_backup_models: tuple[str, ...] = (),
        openrouter_paid_models: tuple[str, ...] = (),
        reply_wait: float = 8.0,
    ) -> None:
        self.client = AsyncGroq(api_key=api_key, timeout=_GROQ_TIMEOUT)
        self.chat_model = chat_model
        self.vision_model = vision_model
        self.stt_model = stt_model
        self.fallback_model = fallback_model
        self.memory_model = memory_model or chat_model
        self.openrouter = openrouter_client(openrouter_key) if openrouter_key else None
        self.openrouter_model = openrouter_model
        self.openrouter_vision_model = openrouter_vision_model
        self.openrouter_memory_model = openrouter_memory_model or openrouter_model
        self.openrouter_backup_models = openrouter_backup_models
        self.openrouter_vision_backup_models = openrouter_vision_backup_models
        self.openrouter_paid_models = openrouter_paid_models
        # do /api: ile razy ktory model odpowiedzial i czemu ostatnio odmowil
        self.answered: Counter[str] = Counter()
        self._last_reason: dict[str, str] = {}
        self.reply_wait = reply_wait
        self._paused_until: dict[str, float] = {}
        self.tools = tools
        self.stats = ApiStats()
        # wlasny serwer w sieci domowej do roboty w tle, tylko w nocy
        self.night: NightModel | None = None

    def _accumulate_usage(self, usage: Any | None) -> None:
        if not usage:
            return

        self.stats.prompt_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
        self.stats.completion_tokens += int(getattr(usage, "completion_tokens", 0) or 0)
        self.stats.total_tokens += int(getattr(usage, "total_tokens", 0) or 0)
        self.stats.prompt_time += float(getattr(usage, "prompt_time", 0.0) or 0.0)
        self.stats.completion_time += float(getattr(usage, "completion_time", 0.0) or 0.0)
        self.stats.queue_time += float(getattr(usage, "queue_time", 0.0) or 0.0)
        self.stats.total_time += float(getattr(usage, "total_time", 0.0) or 0.0)

    def _available(self, model: str) -> bool:
        keys = (model, _ALL_FREE) if model.endswith(_ALL_FREE) else (model,)
        return all(time.monotonic() >= self._paused_until.get(key, 0.0) for key in keys)

    def _pause(self, model: str, exc: Exception) -> float:
        seconds = _pause_after(exc)
        if model in self.openrouter_paid_models and not _key_spent(exc):
            seconds = min(seconds, _PAID_MAX_PAUSE)
        self._paused_until[model] = time.monotonic() + seconds
        self._last_reason[model] = _reason(exc)
        log.warning("model %s odpada na %.0fs, biore nastepny: %s", model, seconds, str(exc)[:300] or type(exc).__name__)
        return seconds

    def _free_models(self, model: str, *, vision: bool = False) -> list[str]:
        """Darmowy model openroutera i jego zapasowe, bez powtorek; pusta lista, gdy openrouter jest wylaczony."""
        if self.openrouter is None or not model:
            return []
        backups = self.openrouter_vision_backup_models if vision else self.openrouter_backup_models
        return list(dict.fromkeys((model, *backups)))

    def _paid_models(self) -> list[str]:
        return list(self.openrouter_paid_models) if self.openrouter is not None else []

    def model_status(self) -> list[str]:
        """Modele w kolejnosci pytania, ze stanem kazdego."""
        chat = self._free_models(self.openrouter_model)
        images = self._free_models(self.openrouter_vision_model, vision=True)
        chain = dict.fromkeys(filter(None, (*chat, *images, self.chat_model, self.fallback_model, *self._paid_models())))
        lines = [self.night.status()] if self.night is not None else []
        for model in chain:
            keys = (model, _ALL_FREE) if model.endswith(_ALL_FREE) else (model,)
            left = max(self._paused_until.get(key, 0.0) for key in keys) - time.monotonic()
            tags = [
                "płatny" if model in self.openrouter_paid_models else "",
                "tylko obrazki" if model in images and model not in chat else "",
            ]
            wait = f"{left / 60:.0f} min" if left >= 90 else f"{max(1, left):.0f} s"
            state = "gotowy" if left <= 0 else f"wraca za {wait}, {self._last_reason.get(model, 'limit konta')}"
            label = ", ".join(filter(None, (*tags, state)))
            lines.append(f"{'🟢' if left <= 0 else '🔴'} `{model}` {label}, odpowiedzi od startu: {self.answered[model]}")
        return lines

    async def openrouter_spending(self) -> str:
        """Ile klucz juz wydal i ile mu zostalo; pusty tekst, gdy nie da sie sprawdzic."""
        if self.openrouter is None:
            return ""
        try:
            data = (await self.openrouter.with_options(timeout=5.0).get("/key", cast_to=object))["data"]  # type: ignore[index]
            left = data.get("limit_remaining")
            text = f"wydane {float(data['usage']):.3f} $, " + (
                "klucz bez limitu" if left is None else f"do limitu klucza zostało {float(left):.2f} $"
            )
            return text + (", konto nigdy nie doładowane, płatne modele nie ruszą" if data.get("is_free_tier") else "")
        except Exception as exc:
            log.warning("openrouter: nie moge sprawdzic wydatkow: %s", exc)
            return ""

    async def _ask_free(
        self, free_model: str, max_tokens: int, seconds: float, *, vision: bool = False, **kwargs: Any
    ) -> tuple[Any, str] | None:
        """Glowny model openroutera, potem jego zapasowe."""
        return await self._ask_models(self._free_models(free_model, vision=vision), max_tokens, seconds, **kwargs)

    async def _ask_paid(self, max_tokens: int, seconds: float, **kwargs: Any) -> tuple[Any, str] | None:
        """Platny model na sam koniec, gdy darmowe i groq odmowily."""
        answer = await self._ask_models(self._paid_models(), max_tokens, seconds, **kwargs)
        if answer is not None:
            self.stats.paid_requests += 1
            log.info("odpowiedzial platny model %s (razem od startu: %d)", answer[1], self.stats.paid_requests)
        return answer

    async def _ask_models(
        self, models: list[str], max_tokens: int, seconds: float, *, patient: bool = False, **kwargs: Any
    ) -> tuple[Any, str] | None:
        """Pyta modele openroutera po kolei, razem najwyzej tyle sekund. None, gdy zaden nie odpowiedzial.

        patient: nikt nie czeka na odpowiedz, wiec zapchany pierwszy model dostaje druga szanse.
        """
        if not models:
            return None
        client = self.openrouter.with_options(timeout=seconds) if patient else self.openrouter
        deadline = time.monotonic() + seconds

        for model in models:
            retry = patient and model == models[0]
            while self._available(model) and time.monotonic() < deadline:
                try:
                    # timeout klienta liczy tylko cisze na laczu, a zapchany model potrafi saczyc odpowiedz minutami
                    async with asyncio.timeout(deadline - time.monotonic()):
                        response = await ask_openrouter(client, model, max_tokens, **kwargs)
                    self.answered[model] += 1
                    return response, model
                except Exception as exc:  # cokolwiek sie stanie, kolej na nastepny
                    seconds = self._pause(model, exc)
                    account_seconds = _account_pause(exc)
                    if account_seconds is not None:
                        self._paused_until[_ALL_FREE] = time.monotonic() + account_seconds
                        log.warning("limit konta w openrouterze, darmowe modele wracaja za %.0fs", account_seconds)
                    crowded = getattr(exc, "status_code", None) == 429 and account_seconds is None
                    if not retry or not crowded or seconds > _RETRY_MAX_WAIT:
                        break
                    retry = False
                    await asyncio.sleep(seconds)
        return None

    async def _create(
        self,
        model: str,
        max_tokens: int,
        *,
        vision: bool = False,
        patient: bool = False,
        waited: float = 0.0,
        **kwargs: Any,
    ) -> tuple[Any, str]:
        """Kolejno: darmowe z openroutera, groq, zapasowy groqa, platny. Zwraca odpowiedz i nazwe modelu.

        waited: ile sekund rozmowca juz czeka (poprzednie rundy z narzedziami).
        """
        free_model = self.openrouter_vision_model if vision else self.openrouter_model
        free_wait = _SLOW_TIMEOUT if patient else self.reply_wait - waited
        # po dlugiej pierwszej rundzie darmowy model i tak by nie zdazyl
        if patient or not waited or free_wait >= _MIN_FREE_WAIT:
            answer = await self._ask_free(free_model, max_tokens, free_wait, vision=vision, patient=patient, **kwargs)
            if answer is not None:
                return answer

        # zapasowy model nie widzi obrazkow; limity sa osobne dla kazdego modelu
        fallback = self.fallback_model if not vision and self.fallback_model != model else ""
        has_paid = bool(self._paid_models())
        # z platnym modelem w odwodzie nie ma po co czekac na limit zadnego modelu groqa
        for impatient in filter(None, (model, fallback) if has_paid else (model,) if fallback else ()):
            if not self._available(impatient):
                continue
            try:
                client = self.client.with_options(max_retries=0)
                async with asyncio.timeout(_SLOW_TIMEOUT if patient or not has_paid else _GROQ_WAIT):
                    response = await client.chat.completions.create(
                        model=impatient, **groq_options(impatient, max_tokens), **kwargs
                    )
                if has_paid and "gpt-oss" in impatient and _refused(response):
                    log.warning("groq %s odmowil grania persony, biore nastepny", impatient)
                    continue
                self.answered[impatient] += 1
                return response, impatient
            except RateLimitError as exc:
                self._pause(impatient, exc)
            except Exception as exc:
                if not has_paid:
                    raise
                log.warning("groq %s nie odpowiedzial: %s", impatient, str(exc)[:300] or type(exc).__name__)

        if has_paid:
            answer = await self._ask_paid(
                max_tokens, _SLOW_TIMEOUT if patient else _PAID_WAIT, patient=patient, **kwargs
            )
            if answer is not None:
                return answer

        # ostatnia deska ratunku: biblioteka groq sama czeka na limit, chyba ze rozmowca juz sie naczekal
        model = fallback or model
        if has_paid and not patient and not self._available(model):
            raise NoModelError("wszystkie modele maja limit albo blad, stan pokazuje /api")
        client = self.client.with_options(max_retries=0) if has_paid and not patient else self.client
        async with asyncio.timeout(_SLOW_TIMEOUT):
            response = await client.chat.completions.create(model=model, **groq_options(model, max_tokens), **kwargs)
        self.answered[model] += 1
        return response, model

    async def generate_reply(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        history: list[dict[str, Any]] | None = None,
        image_data_url: str | None = None,
        temperature: float = 0.8,
        max_tokens: int = 160,
        tool_loop_limit: int = 4,
        tools: list[dict[str, Any]] | None = None,
        spare_tools: list[dict[str, Any]] | None = None,
    ) -> str:
        """spare_tools: model widzi je jako krotka liste i dopiero gdy ktoregos chce, dostaje jego pelny opis."""
        spare = spare_tools or []
        tools = [*(tools or []), *([self.tools.more_tools(spare)] if spare else [])]
        if tools:
            system_prompt = f"{system_prompt}\n\n{TOOLS_HINT}"
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}, *(history or [])]
        
        if image_data_url is None:
            messages.append({"role": "user", "content": user_prompt})
        else:
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {"type": "image_url", "image_url": {"url": image_data_url}},
                    ],
                }
            )

        begun = time.monotonic()
        for attempt in range(tool_loop_limit + 1):
            self.stats.chat_requests += 1
            started = time.monotonic()

            try:
                kwargs: dict[str, Any] = {"messages": messages, "temperature": temperature}
                if tools:
                    kwargs["tools"] = tools
                    kwargs["tool_choice"] = "auto"

                response, used_model = await self._create(
                    model, max_tokens, vision=image_data_url is not None,
                    waited=time.monotonic() - begun if attempt else 0.0, **kwargs
                )
            except Exception as exc:
                self.stats.failures += 1
                log.error(
                    "chat request failed model=%s attempt=%d tools=%s: %s",
                    model, attempt, len(tools), exc,
                )

                if tools and "tool_use_failed" in str(exc).lower():
                    log.warning("ponawiam zapytanie bez narzedzi (tool_use_failed)")
                    return await self.generate_reply(
                        model=model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        history=history,
                        image_data_url=image_data_url,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        tool_loop_limit=0,
                    )
                raise

            elapsed = time.monotonic() - started
            self._accumulate_usage(getattr(response, "usage", None))
            choice = response.choices[0].message
            tool_calls = getattr(choice, "tool_calls", None) or []
            usage = getattr(response, "usage", None)
            log.info(
                "chat request model=%s attempt=%d czas=%.3fs tools=%d tool_calls=%d prompt_tokens=%s completion_tokens=%s",
                used_model, attempt, elapsed, len(tools), len(tool_calls),
                getattr(usage, "prompt_tokens", "?"), getattr(usage, "completion_tokens", "?"),
            )
            
            if tool_calls:
                self.stats.tool_calls += len(tool_calls)
                
                messages.append(
                    {
                        "role": "assistant",
                        "content": choice.content or "",
                        # zwykly slownik, bo kolejna runda moze isc juz do innego dostawcy
                        "tool_calls": [
                            {
                                "id": call.id,
                                "type": "function",
                                "function": {
                                    "name": call.function.name,
                                    "arguments": call.function.arguments or "{}",
                                },
                            }
                            for call in tool_calls
                        ],
                    }
                )

                for tool_call in tool_calls:
                    raw_args = tool_call.function.arguments or "{}"
                    
                    try:
                        arguments = json.loads(raw_args)
                        if not isinstance(arguments, dict):
                            arguments = {}
                    except Exception:
                        log.warning("nieprawidlowe argumenty narzedzia %s: %r", tool_call.function.name, raw_args)
                        arguments = {}
                    
                    if tool_call.function.name == MORE_TOOLS:
                        picked = picked_tool(spare, arguments)
                        if picked is not None and picked not in tools:
                            tools = [*tools, picked]
                        name = picked["function"]["name"] if picked is not None else ""
                        log.info("model dobral narzedzie z listy: %s", name or raw_args)
                        result = f"masz teraz narzedzie {name}, uzyj go" if name else "nie ma takiego numeru na liscie"
                    else:
                        result = await self.tools.call(tool_call.function.name, arguments)

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "content": result,
                        }
                    )
                continue

            content = choice.content or ""
            if getattr(response.choices[0], "finish_reason", None) == "length":
                log.warning("model %s urwal odpowiedz na limicie %d tokenow", used_model, max_tokens)

            return clean_reply(content)

        log.warning("osiagnieto limit petli narzedzi (tool_loop_limit=%d) dla modelu %s", tool_loop_limit, model)
        return clean_reply("no i sie zesralo")

    async def analyze_image(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        image_bytes: bytes,
        history: list[dict[str, Any]] | None = None,
        max_tokens: int = 220,
        tools: list[dict[str, Any]] | None = None,
        spare_tools: list[dict[str, Any]] | None = None,
    ) -> str:
        image_data_url = "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode("ascii")
        
        self.stats.vision_requests += 1
        log.info("vision request image_bytes=%d", len(image_bytes))

        return await self.generate_reply(
            model=self.vision_model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            history=history,
            image_data_url=image_data_url,
            temperature=0.7,
            max_tokens=max_tokens,
            tools=tools,
            spare_tools=spare_tools,
        )

    @property
    def describes_at_home(self) -> bool:
        """Obrazki opisuje wlasny serwer; wtedy nigdy nie ida do chmury, najwyzej czekaja."""
        return self.night is not None and bool(self.night.vision_model)

    @property
    def can_describe(self) -> bool:
        """Czy ktorys model od opisow nie odpoczywa akurat po bledzie albo limicie."""
        models = self._free_models(self.openrouter_vision_model, vision=True)
        models = [*models, *self._paid_models()] if models else [self.vision_model]
        return any(map(self._available, models))

    async def describe_image(self, jpeg: bytes) -> str:
        """Jedno zdanie o obrazku do archiwum; pusty tekst, gdy sie nie udalo.

        Z ustawionym OPENROUTER_VISION_MODEL nie siega po groqa: opis moze poczekac, limit rozmow nie.
        """
        url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        messages = [{"role": "user", "content": [
            {"type": "text", "text": _DESCRIBE_PROMPT}, {"type": "image_url", "image_url": {"url": url}},
        ]}]
        self.stats.vision_requests += 1
        if self.describes_at_home:
            try:
                text = await self.night.ask(messages, 150, temperature=0.2, model=self.night.vision_model)
            except Exception as exc:
                log.warning("noc: %s nie opisal obrazka: %s", self.night.vision_model, str(exc)[:300] or type(exc).__name__)
                self.stats.failures += 1
                return ""
            return " ".join(text.split())[:400]
        if self.openrouter is not None and self.openrouter_vision_model:
            answer = await self._ask_free(
                self.openrouter_vision_model, 150, _SLOW_TIMEOUT, vision=True, patient=True, messages=messages, temperature=0.2
            ) or await self._ask_paid(150, _SLOW_TIMEOUT, patient=True, messages=messages, temperature=0.2)
            response = answer[0] if answer is not None else None
        else:
            try:
                response = await self.client.with_options(max_retries=0).chat.completions.create(
                    model=self.vision_model, messages=messages, temperature=0.2, **groq_options(self.vision_model, 150)
                )
            except Exception as exc:
                self._pause(self.vision_model, exc)
                response = None
        if response is None:
            self.stats.failures += 1
            return ""
        self._accumulate_usage(getattr(response, "usage", None))
        return " ".join(strip_think(response.choices[0].message.content or "").split())[:400]

    async def write_script(
        self, system_prompt: str, user_prompt: str, max_tokens: int, *, patient: bool = False, background: bool = False,
        cloud: bool = True,
    ) -> str:
        """Dluzszy tekst z podzialem na linie (generate_reply skleja wszystko w jedna).

        background: nikt nie czeka, wiec w nocy pisze wlasny serwer, a gdy nie odpowiada, chmura.
        cloud=False: tylko wlasny serwer, bez zuzywania limitow chmury.
        """
        self.stats.chat_requests += 1
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]
        if background and self.night is not None and await self.night.ready():
            try:
                return await self.night.ask(messages, max_tokens, temperature=0.9)
            except Exception as exc:
                log.warning("noc: %s nie odpowiedzial: %s", self.night.model, str(exc)[:300] or type(exc).__name__)
        if not cloud:
            raise NoModelError("nocny serwer nie odpowiedzial, a to zadanie nie idzie do chmury")
        try:
            response, used_model = await self._create(
                self.chat_model, max_tokens, patient=patient, messages=messages, temperature=0.9
            )
        except Exception:
            self.stats.failures += 1
            raise
        self._accumulate_usage(getattr(response, "usage", None))
        content = strip_think(response.choices[0].message.content or "")
        log.info("skrypt gotowy model=%s dlugosc=%d", used_model, len(content))
        return content

    async def generate_report(self, transcript: str) -> str:
        """Raport z logu czatu: ta sama kolejnosc modeli co rozmowa (openrouter, groq, zapasowy).

        Gdy log nie miesci sie w limicie tokenow modelu (groq odpowiada 413),
        probuje dalej z coraz krotszym fragmentem - najnowsze wiadomosci zostaja.
        """
        sizes = sorted({min(len(transcript), size) for size in _REPORT_SIZES}, reverse=True)

        for attempt, size in enumerate(sizes):
            part = transcript[-size:]
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": REPORT_PERSONA},
                {
                    "role": "user",
                    "content": (
                        "napisz raport z ponizszego logu czatu w ustalonym ukladzie sekcji\n"
                        "podaj konkrety, a przy osobach i klimacie sie rozpisz\n\n"
                        f"{part}"
                    ),
                },
            ]
            self.stats.chat_requests += 1
            started = time.monotonic()
            log.info("report request chars=%d", len(part))
            try:
                response, used_model = await self._create(
                    self.chat_model,
                    _REPORT_MAX_TOKENS,
                    patient=True,
                    messages=messages,
                    temperature=0.3,
                )
            except Exception as exc:
                self.stats.failures += 1
                if _too_large(exc) and attempt + 1 < len(sizes):
                    log.warning("raport: log za dlugi (%d znakow), skracam: %s", len(part), str(exc)[:200])
                    continue
                log.error("blad generowania raportu: %s", exc)
                raise

            self._accumulate_usage(getattr(response, "usage", None))
            content = strip_think(response.choices[0].message.content or "")
            log.info(
                "report done model=%s czas=%.3fs dlugosc=%d",
                used_model, time.monotonic() - started, len(content),
            )
            return content
        return ""

    async def extract_memory(self, transcript: str, known_profiles: str = "") -> dict[str, Any]:
        """Zwraca {"people": [...], "lore": [...]} wyciagniete z logu czatu.

        Najpierw openrouter, a gdy nie odpowie albo zwroci zly json, model pamieci z groqa.
        """
        messages = [
            {"role": "system", "content": MEMORY_EXTRACTION_PERSONA},
            {"role": "user", "content": f"OBECNE PROFILE:\n{known_profiles or 'brak'}\n\nLOG CZATU:\n{transcript}"},
        ]
        self.stats.memory_requests += 1
        started = time.monotonic()
        log.info("memory extraction start chars=%d", len(transcript))

        # bez response_format: nie kazdy darmowy model go zna, a blad 400 odstawilby model na 10 minut
        answer = await self._ask_free(
            self.openrouter_memory_model, _MEMORY_MAX_TOKENS, _SLOW_TIMEOUT, patient=True, messages=messages,
            temperature=0.2,
        )
        if answer is not None:
            response, free_model = answer
            self._accumulate_usage(getattr(response, "usage", None))
            try:
                payload = self._memory_payload(response, free_model, started)
            except ValueError:
                log.warning("openrouter zwrocil zly json z pamieci, pytam groqa")
            else:
                return payload

        used_model = self.memory_model
        try:
            response = await self._groq_memory(messages, len(transcript))
        except Exception:
            answer = await self._ask_paid(
                _MEMORY_MAX_TOKENS, _SLOW_TIMEOUT, patient=True, messages=messages, temperature=0.2
            )
            if answer is None:
                raise
            response, used_model = answer
        self._accumulate_usage(getattr(response, "usage", None))
        try:
            return self._memory_payload(response, used_model, started)
        except ValueError:
            self.stats.failures += 1
            raise

    async def _groq_memory(self, messages: list[dict[str, Any]], chars: int) -> Any:
        kwargs: dict[str, Any] = {
            "model": self.memory_model,
            "messages": messages,
            "temperature": 0.2,
            **groq_options(self.memory_model, _MEMORY_MAX_TOKENS),
        }
        try:
            try:
                return await self.client.chat.completions.create(**kwargs, response_format={"type": "json_object"})
            except Exception as exc:
                log.warning(
                    "model %s nie wspiera response_format=json_object (%s), ponawiam bez tego",
                    self.memory_model, exc,
                )
                return await self.client.chat.completions.create(**kwargs)
        except Exception as exc:
            self.stats.failures += 1
            log.error("blad ekstrakcji pamieci (chars=%d): %s", chars, exc)
            raise

    @staticmethod
    def _memory_payload(response: Any, model: str, started: float) -> dict[str, Any]:
        elapsed = time.monotonic() - started
        # pusta odpowiedz to blad jak zly json, inaczej kolejka nauki znika bez zapisania czegokolwiek
        raw_content = strip_think(response.choices[0].message.content or "")
        try:
            payload = _extract_json(raw_content)
            if not isinstance(payload, dict):
                raise ValueError("json nie jest obiektem")
        except ValueError as exc:  # json.JSONDecodeError tez jest ValueError
            log.error(
                "nie udalo sie sparsowac jsona z ekstrakcji pamieci model=%s czas=%.3fs blad=%s tresc=%r",
                model, elapsed, exc, raw_content[:500],
            )
            raise ValueError(str(exc)) from exc

        log.info(
            "memory extraction done model=%s czas=%.3fs profile=%d lore=%d",
            model, elapsed, len(payload.get("people") or []), len(payload.get("lore") or []),
        )
        return payload

    async def transcribe_audio(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "utterance.wav",
        language: str | None = "pl",
        prompt: str = "",
    ) -> str:
        self.stats.stt_requests += 1
        started = time.monotonic()
        log.info("groq stt request model=%s bytes=%d language=%s", self.stt_model, len(audio_bytes), language)

        kwargs: dict[str, Any] = {
            "file": (filename, audio_bytes),
            "model": self.stt_model,
            "response_format": "json",
        }
        if language:
            kwargs["language"] = language
        if prompt:
            kwargs["prompt"] = prompt

        try:
            # limit na calosc, bo klient po timeoucie sam ponawia zapytanie
            async with asyncio.timeout(_GROQ_TIMEOUT):
                response = await self.client.audio.transcriptions.create(**kwargs)
        except Exception as exc:
            self.stats.failures += 1
            log.error("blad transkrypcji audio (stt) bytes=%d: %s", len(audio_bytes), exc)
            raise

        elapsed = time.monotonic() - started
        text = str(getattr(response, "text", "") or "").strip()
        log.info("groq stt done czas=%.3fs dlugosc_tekstu=%d", elapsed, len(text))
        return text
