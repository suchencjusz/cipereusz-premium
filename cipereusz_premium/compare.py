"""Porownuje, jak rozne modele graja cipka na tych samych wiadomosciach.

    python -m cipereusz_premium.compare
    python -m cipereusz_premium.compare --noc openrouter:z-ai/glm-5.3:free groq:openai/gpt-oss-120b
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import time
from datetime import datetime

from dotenv import load_dotenv
from groq import AsyncGroq

from .llm import ask_openrouter, check_response, groq_options, openrouter_client
from .persona import REPLY_REMINDER, build_persona
from .text import clean_reply

DEFAULT_MODELS = (
    "openrouter:z-ai/glm-5.3:free",
    "openrouter:google/gemma-4-31b-it:free",
    "groq:qwen/qwen3.8-27b",
)

# zadna z tych wiadomosci nie jest przykladem w personie, zeby modele nie przepisywaly odpowiedzi
MESSAGES = (
    "co tam kotku",
    "cipku poczęstuj się grzańcem kochajmy się!!!!!",
    "co mogę kupić rodzicom na święta? 🥺",
    "sprzedaliśmy mikrofalę i przepiliśmy kasę",
    "ty w ogóle umiesz myśleć",
    "idziemy dzisiaj na seans czy nie",
    "oddawaj moje 50 zł",
    "nudzi mi się",
    "jutro kolokwium a ja nic nie umiem",
    "daj mi spokój",
)


async def main() -> None:
    parser = argparse.ArgumentParser(description="porownanie modeli na personie cipka")
    parser.add_argument("models", nargs="*", default=DEFAULT_MODELS, help="openrouter:<model> albo groq:<model>")
    parser.add_argument("--noc", action="store_true", help="persona nocna zamiast dziennej")
    args = parser.parse_args()

    load_dotenv()
    clients = {}
    if os.getenv("OPENROUTER_API_KEY"):
        clients["openrouter"] = openrouter_client(os.environ["OPENROUTER_API_KEY"])
    if os.getenv("GROQ_API_KEY"):
        clients["groq"] = AsyncGroq(api_key=os.environ["GROQ_API_KEY"])

    now = datetime(2026, 12, 18, 23 if args.noc else 15)
    for index, text in enumerate(MESSAGES):
        print(f"\n### {text}")
        for spec in args.models:
            provider, _, model = spec.partition(":")
            client = clients.get(provider)
            if client is None:
                print(f"  {model}: pominiety, brak klucza dla {provider}")
                continue

            random.seed(index)  # te same przyklady tonu dla kazdego modelu
            messages = [
                {"role": "system", "content": build_persona(text, now=now)},
                {"role": "user", "content": f"tester: {text}\n{REPLY_REMINDER}"},
            ]
            started = time.monotonic()
            try:
                if provider == "openrouter":
                    response = await ask_openrouter(client, model, 800, messages=messages, temperature=0.85)
                else:
                    response = await client.chat.completions.create(
                        model=model, messages=messages, temperature=0.85, **groq_options(model, 800)
                    )
                    check_response(response)
                reply = clean_reply(response.choices[0].message.content)
            except Exception as exc:
                reply = f"BLAD {type(exc).__name__}: {str(exc)[:200]}"
            print(f"  [{time.monotonic() - started:4.1f}s] {model}\n      {reply}")

    for client in clients.values():
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
