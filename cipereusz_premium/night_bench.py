"""Test nocnego serwera na prawdziwych zadaniach bota: czy odpowiada, jak szybko i czy z sensem.

docker compose run --rm cipereusz-premium python -m cipereusz_premium.night_bench
docker compose run --rm cipereusz-premium python -m cipereusz_premium.night_bench --url http://192.168.1.50:11434/v1 --model qwen3:8b
--pomysly dorzuca dluga odpowiedz (pomysly na moduly), na procesorze to kilka minut.
Adres i model domyslnie z .env (NIGHT_LLM_URL, NIGHT_LLM_MODEL). Dane w zadaniach sa zmyslone.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import time

import openai
from dotenv import load_dotenv

from .features.slang import _DEFINE_PROMPT, _JUDGE_PROMPT
from .features.status import _NIGHT_TEST
from .night import no_thinking
from .ideas import IDEAS_PROMPT, MAX_TOKENS as IDEAS_MAX_TOKENS, build_request, describe, parse_ideas, pick
from .text import strip_think

DEFINE_REQUEST = """SŁOWO: szmulek
- znowu szmulek na obiad
- szmulek z frytkami to klasyk
- kto idzie na szmulka po meczu

SŁOWO: kranus
- kranus znowu nie wbił na głosowy
- jak to kranus to nie pyta"""

# numer reguly i poprawna odpowiedz
JUDGE_RULES = (
    ("dopisujecie „-ex” na końcu: hrabia → hrabiaex, wiec → wiecex, znienacka → znienackaex, piwo → piwoex", "tak"),
    ("zamieniacie początek „por-” na „kl-”: porucznik → klucznik, porucznika → klucznika", "nie"),
    ("zamieniacie „ie” na „ei”: niebo → neibo, niestety → neistety", "nie"),
    ("zamieniacie „ch” na „ff”: ktorych → ktoryff, wychowanie → wyffowanie, ciche → ciffe", "tak"),
    ("zamieniacie początek „ag-” na „rej-”: agent → rejent, agenta → rejenta", "nie"),
    ("doklejacie „super-” z przodu: fajny → superfajny, szybko → superszybko, dobre → superdobre", "tak"),
)

IDEAS_MEMORY = (
    "Zenobi: gra wieczorami w szachy, ciągle przegrywa z Klaksonem",
    "Klakson: piecze chleb na zakwasie i chwali się zdjęciami",
    "[2026-11-02] (Zenobi, Klakson) kłócili się, czy ananas pasuje do pizzy",
    "[2026-11-10] (Ola) zorganizowała wspólne oglądanie skoków narciarskich",
    "[2026-11-21] co piątek ktoś pyta, kto idzie na kebaba",
    "[2026-12-01] (Klakson) obiecał, że nauczy się grać na ukulele",
)


async def run(client: openai.AsyncOpenAI, model: str, name: str, system: str, user: str, max_tokens: int) -> str:
    """Jedno zadanie strumieniem: czas do pierwszego slowa to wczytanie i czytanie pytania, reszta to pisanie."""
    messages = [{"role": "system", "content": system}] if system else []
    messages.append({"role": "user", "content": user})
    started = time.monotonic()
    first = None
    parts: list[str] = []
    chunks = 0
    usage = None
    stream = await client.chat.completions.create(
        model=model, messages=messages, max_tokens=max_tokens, temperature=0.7, **no_thinking(model),
        stream=True, stream_options={"include_usage": True},
    )
    thought = 0
    async for chunk in stream:
        if chunk.usage is not None:
            usage = chunk.usage
        delta = chunk.choices[0].delta if chunk.choices else None
        extra = (getattr(delta, "model_extra", None) or {}) if delta is not None else {}
        if extra.get("reasoning") or extra.get("reasoning_content"):
            thought += 1
        if chunk.choices and chunk.choices[0].delta.content:
            if first is None:
                first = time.monotonic()
            chunks += 1
            parts.append(chunk.choices[0].delta.content)
    end = time.monotonic()
    first = first or end
    written = int(getattr(usage, "completion_tokens", 0) or chunks)
    read = int(getattr(usage, "prompt_tokens", 0) or 0)
    writing = end - first
    print(f"\n=== {name} ===")
    print(
        f"razem {end - started:.1f} s | do pierwszego słowa {first - started:.1f} s"
        + (f" (pytanie: {read} tokenów, {read / (first - started):.1f}/s)" if read and first > started else "")
        + (f" | pisanie {written} tokenów, {written / writing:.1f}/s" if writing > 0 else "")
    )
    text = strip_think("".join(parts)).strip()
    if thought or "<think>" in "".join(parts):
        print("UWAGA: model myslal przed odpowiedzia, to zjada czas i tokeny")
    print(text)
    return text


async def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=os.getenv("NIGHT_LLM_URL", ""))
    parser.add_argument("--model", default=os.getenv("NIGHT_LLM_MODEL", ""))
    parser.add_argument("--klucz", default=os.getenv("NIGHT_LLM_KEY", ""))
    parser.add_argument("--pomysly", action="store_true", help="dorzuc dlugie zadanie: pomysly na moduly")
    args = parser.parse_args()
    if not args.url:
        parser.error("podaj --url albo ustaw NIGHT_LLM_URL w .env")

    client = openai.AsyncOpenAI(base_url=args.url, api_key=args.klucz or "lokalny", timeout=900.0, max_retries=0)
    try:
        models = [model.id async for model in client.models.list()]
    except Exception as exc:
        print(f"serwer {args.url} nie odpowiada: {exc}")
        print("sprawdz, czy dziala, czy slucha na 0.0.0.0 (OLLAMA_HOST) i czy port nie jest zablokowany")
        return
    print(f"serwer odpowiada, modele: {', '.join(models) or 'brak'}")
    model = args.model or (models[0] if models else "")
    if not model:
        print("brak modelu: w ollamie najpierw `ollama pull qwen3:8b`")
        return

    try:
        # pierwsze zapytanie wczytuje model z dysku, wiec jest wolniejsze
        await run(client, model, "rozgrzewka (z wczytaniem modelu)", "", _NIGHT_TEST, 200)
        await run(client, model, "słownik", _DEFINE_PROMPT, DEFINE_REQUEST, 300)
        request = "\n".join(f"{index}. {rule}" for index, (rule, _) in enumerate(JUDGE_RULES, 1))
        answer = await run(client, model, "sędzia skryby", _JUDGE_PROMPT, request, 120)
        given = dict(re.findall(r"(\d+)\s*[:.)\-–]\s*\**\s*(tak|nie)", answer.lower()))
        good = sum(given.get(str(index)) == right for index, (_, right) in enumerate(JUDGE_RULES, 1))
        print(f"-> sędzia trafił {good} z {len(JUDGE_RULES)}")
        if args.pomysly:
            abilities = "- rozmowa, memy, radio, raporty z czatu"
            request = build_request(IDEAS_MEMORY, abilities, [], describe(pick([])))
            answer = await run(client, model, "pomysły na moduły", IDEAS_PROMPT, request, IDEAS_MAX_TOKENS)
            print(f"-> pełnych pomysłów: {len(parse_ideas(answer))} z 3")
    except Exception as exc:
        print(f"\nmodel {model} nie odpowiedzial: {type(exc).__name__}: {exc}")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
