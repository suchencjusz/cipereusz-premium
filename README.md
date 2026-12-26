# cipereusz premium

Next gen of [cipereusz](https://github.com/suchencjusz/cipereusz) (now with real AI!!1!)

Unlike github.com/suchencjusz/cipereusz, this project is my experiment with the phenomenon known as “vibecoding”

![cipereusz-premium](readme_image.png)

<img width="495" height="66" alt="obraz" src="https://github.com/user-attachments/assets/c4e5f108-99b4-43e1-9c47-4afb1810183a" />


## Setup

Create a `.env` file from `.env.example` and fill in:

- `TOKEN_DISCORD`
- `GROQ_API_KEY`
- `GROQ_CHAT_MODEL`
- `GROQ_VISION_MODEL`
- `GROQ_FALLBACK_MODEL`, `GROQ_MEMORY_MODEL`
- `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`, `OPENROUTER_VISION_MODEL`
- `DATABASE_PATH`
- `RANDOM_REPLY_CHANCE`
- `IDLE_SECONDS`
- `MEMORY_BATCH_SIZE`
- `MEMORY_RECENT_MESSAGES`
- `CONTEXT_MESSAGES`
- `ADMIN_USER_ID`
- `BOT_PING_ID`
- `BOT_PING_CHANCE`
- `RANDOM_PING_ENABLED`
- `RANDOM_PING_MIN_SECONDS`
- `RANDOM_PING_MAX_SECONDS`
- `TZ`
- `VOICE_ENABLED`, `VOICE_ADMIN_ONLY`, `GROQ_STT_MODEL`, `VOICE_STT_LANGUAGE`
- `VOICE_LOG_ENABLED`, `VOICE_LOG_PATH`
- `VOICE_LISTEN`, `VOICE_TTS_VOICE`, `VOICE_TTS_RATE`
- `LOG_LEVEL`, `LOG_FILE`, `MEMORY_PENDING_CAP`

Pelny opis kazdej zmiennej jest w `.env.example`.

## Docker

```bash
docker compose up --build
```

## Testy

Python 3.12, z katalogu repozytorium:

```bash
pip install -r requirements.txt
python -m unittest discover tests
```

## Zaleznosci

Lista jest w `pyproject.toml`, a dokladne wersje w `requirements.txt`. Po zmianie listy albo zeby podbic wersje (Python 3.12, Linux):

```bash
pip install pip-tools
pip-compile --strip-extras --upgrade --output-file=requirements.txt pyproject.toml
```

## Porownanie modeli

```bash
docker compose run --rm cipereusz-premium python -m cipereusz_premium.compare
```

## Test wyboru narzedzi

Ok. 30 potocznych zdan na prawdziwym modelu, domyslnie `OPENROUTER_MODEL`. Narzedzi nie uruchamia, tylko sprawdza, ktore model wybral, i podaje srednia liczbe tokenow wejscia:

```bash
docker compose run --rm cipereusz-premium python -m cipereusz_premium.tools_bench
```

Nowe narzedzie w `register(...)`: `trigger` to slowa, przy ktorych model od razu dostaje pelny opis, a `short` to 2-5 slow na krotka liste, z ktorej model moze je sam dobrac. Do `CASES` w `tools_bench.py` trzeba dopisac przykladowe zdanie.
