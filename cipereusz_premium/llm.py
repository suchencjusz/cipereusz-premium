from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import openai
from groq import AsyncGroq, RateLimitError

from .persona import MEMORY_EXTRACTION_PERSONA, REPORT_PERSONA
from .text import clean_reply, strip_think
from .tools import ToolRegistry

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


_TOOLS_HINT = "Masz narzędzia. Użyj ich zamiast zgadywać fakty, a wynik podaj jak własną wiedzę, bez źródeł. Nigdy nie wspominaj, że masz narzędzia."


OPENROUTER_URL = "https://openrouter.ai/api/v1"
# darmowe modele bywaja zapchane, wtedy szybciej odpowie groq
_OPENROUTER_TIMEOUT = 25.0
# raport i nauka pamieci pisza dlugie odpowiedzi, a na rozmowe nikt tu nie czeka
_SLOW_TIMEOUT = 90.0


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
    # zly klucz, brak srodkow, model zniknal albo blokuja go ustawienia prywatnosci
    if status in (400, 401, 402, 403, 404):
        return 600.0
    return 30.0


@dataclass(slots=True)
class ApiStats:
    chat_requests: int = 0
    vision_requests: int = 0
    memory_requests: int = 0
    stt_requests: int = 0
    tts_requests: int = 0
    tool_calls: int = 0
    failures: int = 0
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
    ) -> None:
        self.client = AsyncGroq(api_key=api_key, timeout=None)
        self.chat_model = chat_model
        self.vision_model = vision_model
        self.stt_model = stt_model
        self.fallback_model = fallback_model
        self.memory_model = memory_model or chat_model
        self.openrouter = openrouter_client(openrouter_key) if openrouter_key else None
        self.openrouter_model = openrouter_model
        self.openrouter_vision_model = openrouter_vision_model
        self.openrouter_memory_model = openrouter_memory_model or openrouter_model
        self._paused_until: dict[str, float] = {}
        self.tools = tools
        self.stats = ApiStats()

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
        return time.monotonic() >= self._paused_until.get(model, 0.0)

    def _pause(self, model: str, exc: Exception) -> None:
        seconds = _pause_after(exc)
        self._paused_until[model] = time.monotonic() + seconds
        log.warning("model %s odpada na %.0fs, biore nastepny: %s", model, seconds, str(exc)[:300])

    async def _ask_free(
        self, free_model: str, max_tokens: int, timeout: float | None = None, **kwargs: Any
    ) -> Any | None:
        """Pyta openroutera; przy jakimkolwiek bledzie odpuszcza model na chwile i zwraca None."""
        if self.openrouter is None or not free_model or not self._available(free_model):
            return None
        client = self.openrouter if timeout is None else self.openrouter.with_options(timeout=timeout)
        try:
            return await ask_openrouter(client, free_model, max_tokens, **kwargs)
        except Exception as exc:  # cokolwiek sie stanie, zostaje groq
            self._pause(free_model, exc)
            return None

    async def _create(
        self,
        model: str,
        max_tokens: int,
        *,
        vision: bool = False,
        openrouter_timeout: float | None = None,
        **kwargs: Any,
    ) -> tuple[Any, str]:
        """Kolejno: openrouter, model groqa, zapasowy model groqa. Zwraca odpowiedz i nazwe modelu."""
        free_model = self.openrouter_vision_model if vision else self.openrouter_model
        response = await self._ask_free(free_model, max_tokens, openrouter_timeout, **kwargs)
        if response is not None:
            return response, free_model

        # zapasowy model nie widzi obrazkow; limity sa osobne dla kazdego modelu
        fallback = self.fallback_model if not vision and self.fallback_model != model else ""
        if fallback and self._available(model):
            try:
                client = self.client.with_options(max_retries=0)
                response = await client.chat.completions.create(
                    model=model, **groq_options(model, max_tokens), **kwargs
                )
                return response, model
            except RateLimitError as exc:
                self._pause(model, exc)

        # ostatnia deska ratunku: tu biblioteka groq sama czeka na limit
        model = fallback or model
        response = await self.client.chat.completions.create(
            model=model, **groq_options(model, max_tokens), **kwargs
        )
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
    ) -> str:
        if tools:
            system_prompt = f"{system_prompt}\n\n{_TOOLS_HINT}"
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

        for attempt in range(tool_loop_limit + 1):
            self.stats.chat_requests += 1
            started = time.monotonic()

            try:
                kwargs: dict[str, Any] = {"messages": messages, "temperature": temperature}
                if tools:
                    kwargs["tools"] = tools
                    kwargs["tool_choice"] = "auto"

                response, used_model = await self._create(
                    model, max_tokens, vision=image_data_url is not None, **kwargs
                )
            except Exception as exc:
                self.stats.failures += 1
                log.error(
                    "chat request failed model=%s attempt=%d tools=%s: %s",
                    model, attempt, len(tools or []), exc,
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
                "chat request model=%s attempt=%d czas=%.3fs tool_calls=%d prompt_tokens=%s completion_tokens=%s",
                used_model, attempt, elapsed, len(tool_calls),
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
        )

    @property
    def can_describe(self) -> bool:
        """Czy model od opisow nie odpoczywa akurat po bledzie albo limicie."""
        use_free = self.openrouter is not None and self.openrouter_vision_model
        return self._available(self.openrouter_vision_model if use_free else self.vision_model)

    async def describe_image(self, jpeg: bytes) -> str:
        """Jedno zdanie o obrazku do archiwum; pusty tekst, gdy sie nie udalo.

        Z ustawionym OPENROUTER_VISION_MODEL nie siega po groqa: opis moze poczekac, limit rozmow nie.
        """
        url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        messages = [{"role": "user", "content": [
            {"type": "text", "text": _DESCRIBE_PROMPT}, {"type": "image_url", "image_url": {"url": url}},
        ]}]
        self.stats.vision_requests += 1
        if self.openrouter is not None and self.openrouter_vision_model:
            response = await self._ask_free(
                self.openrouter_vision_model, 150, _SLOW_TIMEOUT, messages=messages, temperature=0.2
            )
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
                        "napisz szczegolowy raport z ponizszego logu czatu\n"
                        "rozpisz sie, podaj konkrety, cytuj wazne wypowiedzi\n\n"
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
                    openrouter_timeout=_SLOW_TIMEOUT,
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
        response = await self._ask_free(
            self.openrouter_memory_model, _MEMORY_MAX_TOKENS, _SLOW_TIMEOUT, messages=messages, temperature=0.2
        )
        if response is not None:
            self._accumulate_usage(getattr(response, "usage", None))
            try:
                payload = self._memory_payload(response, self.openrouter_memory_model, started)
            except ValueError:
                log.warning("openrouter zwrocil zly json z pamieci, pytam groqa")
            else:
                return payload

        response = await self._groq_memory(messages, len(transcript))
        self._accumulate_usage(getattr(response, "usage", None))
        try:
            return self._memory_payload(response, self.memory_model, started)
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
        raw_content = strip_think(response.choices[0].message.content or "{}")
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
            response = await self.client.audio.transcriptions.create(**kwargs)
        except Exception as exc:
            self.stats.failures += 1
            log.error("blad transkrypcji audio (stt) bytes=%d: %s", len(audio_bytes), exc)
            raise

        elapsed = time.monotonic() - started
        text = str(getattr(response, "text", "") or "").strip()
        log.info("groq stt done czas=%.3fs dlugosc_tekstu=%d", elapsed, len(text))
        return text
