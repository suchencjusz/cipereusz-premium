"""Sprawdza na prawdziwym modelu, czy z potocznych zdan wybiera wlasciwe narzedzie. Zadnego nie uruchamia.

    python -m cipereusz_premium.tools_bench
    python -m cipereusz_premium.tools_bench openrouter:google/gemma-4-31b-it:free groq:openai/gpt-oss-120b

Model dostaje to samo co na czacie: pelne opisy tooli pasujacych do zdania i krotka liste reszty.
Jeden model to ok. 30 zapytan z jego dziennego limitu.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import datetime
from typing import Any

from dotenv import load_dotenv
from groq import AsyncGroq

from .features.tools import ToolsMixin
from .llm import TOOLS_HINT, ask_openrouter, groq_options, openrouter_client
from .persona import REPLY_REMINDER, build_persona
from .tools import MORE_TOOLS, ToolRegistry, create_default_tools, picked_tool

# zdanie -> narzedzia, z ktorych kazde jest dobre; pusty zbior = ma odpowiedziec bez narzedzia.
# wiekszosci zdan nie ma w opisach, zeby sprawdzac kojarzenie, a nie przepisywanie przykladow
CASES: dict[str, set[str]] = {
    "opowiedz o Tusku": {"search_web", "wikipedia_lookup"},
    "ogarnij mi info o nowym iphonie": {"search_web"},
    "co się odwaliło dzisiaj na świecie": {"search_web"},
    "za ile chodzi teraz ps5": {"search_web"},
    "wyjaśnij mi co to entropia": {"wikipedia_lookup", "search_web"},
    "kim był Kościuszko": {"wikipedia_lookup", "search_web"},
    "będzie lało w Krakowie?": {"get_weather"},
    "jutro zmarznę bez czapki?": {"get_weather"},
    "a pojutrze da się iść na rower?": {"get_weather"},
    "ile stoi bitek": {"sprawdz_krypto"},
    "eth dalej leci na ryj?": {"sprawdz_krypto"},
    "kto rządzi przy stole bilardowym": {"bilard_stats"},
    "grali dzisiaj w bile?": {"bilard_stats"},
    "kto wygrywa pojedynki suchix kontra michal": {"bilard_stats"},
    "obczaj filmweba typa o nicku jan123": {"filmweb_ostatnie_filmy"},
    "kto tu najbardziej nawija": {"statystyki_czatu"},
    "ile razy padło tu słowo piwo": {"statystyki_czatu"},
    "o której godzinie ten czat żyje": {"statystyki_czatu"},
    "kto pierwszy zaczął tu gadać sztos": {"epidemia"},
    "skąd się u nas wzięło słowo bambik": {"epidemia"},
    "z jakimi słowami trzyma się u nas szlifierka": {"symbioza"},
    "kto z kim tu zawsze pisze, a kto się mija": {"symbioza"},
    "co u nas zwykle pada zaraz po słowie kebab": {"wzor"},
    "dokąd ludzie uciekają z ogólnego": {"wedrowki"},
    "między którymi kanałami najwięcej się skacze": {"wedrowki"},
    "kto najdłużej kiśnie na głosowym": {"glosowy"},
    "kto teraz siedzi na kanale głosowym": {"glosowy"},
    "trzęsło dzisiaj?": {"sejsmograf"},
    "kiedy był dziś największy dym na czacie": {"sejsmograf", "statystyki_czatu"},
    "wywołaj ducha": {"duch"},
    "kiedy się żarliśmy o to, gdzie jechać na wakacje": {"szukaj_rozmowy"},
    "kto tu ostatnio żalił się na szefa": {"szukaj_rozmowy"},
    "jak raz posiedzimy na głosowym to potem siedzimy częściej?": {"echo_glosowego"},
    "kto prowadzi w tych skrzyżowanych obrazkach": {"ewolucja"},
    "pokaż jakiegoś kota": {"send_image"},
    "zapodaj coś śmiesznego do obejrzenia": {"send_image"},
    "pingnij mnie": {"ping_target"},
    "za godzinę napisz mi że obiad": {"przypomnij"},
    "jutro o 18 szturchnij mnie że trening": {"przypomnij"},
    "krzyknij jak będą 4 osoby na głosowym": {"przypomnij"},
    "co ja tam mam u ciebie ustawione na później": {"lista_przypomnien"},
    "jaki jesteś głupi": set(),
    "co tam mordo": set(),
    "nudzi mi się": set(),
    "ile masz lat": set(),
    "dzięki, idę spać": set(),
}
# darmowe modele openroutera przyjmuja 20 zapytan na minute, a groq liczy tokeny na minute
_PAUSE = {"openrouter": 3.5, "groq": 30.0}


class _Tools(ToolsMixin):
    """Same opisy narzedzi, bez bota."""

    def __init__(self) -> None:
        self.tools = create_default_tools()
        self._register_tools()


def offered_tools(text: str, registry: ToolRegistry | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pasujace do zdania i reszta, jak na czacie po oznaczeniu bota."""
    # mem zalezy od obrazkow w archiwum, wiec tu go nie ma
    return (registry or _Tools().tools).select(text, without={"make_meme"})


def used_tools(calls: list[Any], spare: list[dict[str, Any]]) -> set[str]:
    """Wybrane narzedzia; siegniecie po cos z krotkiej listy liczy sie jak wybor tego narzedzia."""
    used = set()
    for call in calls:
        name = call.function.name
        if name == MORE_TOOLS:
            picked = picked_tool(spare, json.loads(call.function.arguments or "{}"))
            name = picked["function"]["name"] if picked is not None else "zly numer z listy"
        used.add(name)
    return used


async def main() -> None:
    parser = argparse.ArgumentParser(description="czy model wybiera wlasciwe narzedzia")
    parser.add_argument("models", nargs="*", help="openrouter:<model> albo groq:<model>, domyslnie OPENROUTER_MODEL")
    args = parser.parse_args()

    load_dotenv()
    models = args.models or [f"openrouter:{os.getenv('OPENROUTER_MODEL') or 'z-ai/glm-5.3:free'}"]
    keys = {"openrouter": os.getenv("OPENROUTER_API_KEY"), "groq": os.getenv("GROQ_API_KEY")}

    registry = _Tools().tools
    for spec in models:
        provider, _, model = spec.partition(":")
        print(f"\n### {model}")
        if not keys.get(provider):
            print(f"  pominiety, brak klucza dla {provider}")
            continue
        client = openrouter_client(keys[provider]) if provider == "openrouter" else AsyncGroq(api_key=keys[provider])
        good = failed = tokens = 0
        for text, expected in CASES.items():
            tools, spare = offered_tools(text, registry)
            kwargs: dict[str, Any] = {
                "messages": [
                    {"role": "system", "content": f"{build_persona(text, now=datetime(2026, 12, 18, 15))}\n\n{TOOLS_HINT}"},
                    {"role": "user", "content": f"tester: {text}\n{REPLY_REMINDER}"},
                ],
                "temperature": 0.85, "tools": [*tools, registry.more_tools(spare)], "tool_choice": "auto",
            }
            try:
                if provider == "openrouter":
                    response = await ask_openrouter(client, model, 800, **kwargs)
                else:
                    response = await client.chat.completions.create(model=model, **groq_options(model, 800), **kwargs)
                used = used_tools(response.choices[0].message.tool_calls or [], spare)
            except Exception as exc:
                failed += 1
                print(f"  BLAD {text}: {type(exc).__name__}: {str(exc)[:150]}")
            else:
                ok = bool(used) and used <= expected if expected else not used
                good += ok
                tokens += getattr(response.usage, "prompt_tokens", 0) or 0
                wanted = "" if ok else f" (mialo byc: {' albo '.join(sorted(expected)) or 'nic'})"
                print(f"  {'ok ' if ok else 'ZLE'} {text} -> {', '.join(sorted(used)) or 'nic'}{wanted}")
            await asyncio.sleep(_PAUSE[provider])
        print(f"  trafione: {good}/{len(CASES) - failed}, bledy polaczenia: {failed}, "
              f"srednio {tokens // max(1, len(CASES) - failed)} tokenow wejscia")
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
