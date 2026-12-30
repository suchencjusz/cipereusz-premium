from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime

from .night import parse_hours, parse_until


def _env_list(name: str, default: str) -> tuple[str, ...]:
    """Lista po przecinku; pusta wartosc w .env wylacza domyslna."""
    return tuple(item.strip() for item in os.getenv(name, default).split(",") if item.strip())


def _optional(name: str, default: str) -> tuple[str, ...]:
    """Jak _env_list, ale puste pole znaczy domyslne, a wylacza slowo none."""
    models = tuple(item.strip() for item in (os.getenv(name) or default).split(",") if item.strip())
    return () if models == ("none",) else models


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


# godziny wszystkich zaczepek, wlacznie z ostatnia: od 12:00 do 23:59
POKE_START_HOUR = 12
POKE_END_HOUR = 23


@dataclass(slots=True)
class BotConfig:
    discord_token: str
    groq_api_key: str
    groq_chat_model: str
    groq_vision_model: str
    groq_fallback_model: str
    groq_memory_model: str
    openrouter_api_key: str
    openrouter_model: str
    openrouter_vision_model: str
    openrouter_memory_model: str
    openrouter_backup_models: tuple[str, ...]
    openrouter_vision_backup_models: tuple[str, ...]
    openrouter_paid_models: tuple[str, ...]
    reply_wait: float
    database_path: str
    random_reply_chance: float
    idle_seconds: int
    memory_batch_size: int
    memory_recent_messages: int
    context_messages: int
    admin_user_id: int
    allowed_bot_id: int
    allowed_bot_ping_chance: float
    random_ping_enabled: bool
    random_ping_min_seconds: int
    random_ping_max_seconds: int
    random_channel_id: int
    image_reply_chance: float
    random_image_chance: float
    max_image_bytes: int
    memes_enabled: bool
    meme_reply_chance: float
    meme_random_chance: float
    image_describe_daily: int
    images_max_bytes: int
    images_dir: str
    voice_enabled: bool
    voice_admin_only: bool
    groq_stt_model: str
    voice_stt_language: str
    voice_listen: bool
    voice_stt: str
    voice_stt_local_model: str
    voice_stt_threads: int
    voice_stt_model_dir: str
    voice_tts_voice: str
    voice_tts_rate: str
    voice_tts: str
    voice_tts_local_voice: str
    voice_tts_model_dir: str
    haunt_enabled: bool
    haunt_min_days: float
    ideas_enabled: bool
    archive_enabled: bool
    archive_path: str
    voice_log_enabled: bool
    voice_log_path: str
    tape_enabled: bool
    detonator_enabled: bool
    science_enabled: bool
    rhythm_enabled: bool
    seismograph_enabled: bool
    reposts_enabled: bool
    gif_duels_enabled: bool
    search_enabled: bool
    search_dir: str
    prophecy_days: float
    scribe_enabled: bool
    night_llm_url: str
    night_llm_model: str
    night_vision_model: str
    night_llm_key: str
    night_hours: tuple[int, int] | None
    night_always_until: datetime | None
    night_think: str
    night_wake_mac: str
    night_wake_address: str
    memory_pending_cap: int
    log_level: str
    log_file: str


def load_config() -> BotConfig:
    bot_ping_chance = float(os.getenv("BOT_PING_CHANCE", "0.05"))
    bot_ping_chance = max(0.0, min(1.0, bot_ping_chance))

    random_ping_enabled = _env_bool("RANDOM_PING_ENABLED", True)
    random_ping_min_seconds = int(os.getenv("RANDOM_PING_MIN_SECONDS", "600"))
    random_ping_max_seconds = int(os.getenv("RANDOM_PING_MAX_SECONDS", "36000"))
    random_ping_min_seconds = max(60, random_ping_min_seconds)
    random_ping_max_seconds = max(random_ping_min_seconds, random_ping_max_seconds)

    random_channel_id = int(os.getenv("RANDOM_CHANNEL_ID", "0"))

    image_reply_chance = float(os.getenv("IMAGE_REPLY_CHANCE", "0.15"))
    image_reply_chance = max(0.0, min(1.0, image_reply_chance))
    random_image_chance = float(os.getenv("RANDOM_IMAGE_CHANCE", "0.2"))
    random_image_chance = max(0.0, min(1.0, random_image_chance))
    max_image_bytes = int(os.getenv("MAX_IMAGE_BYTES", "6291456"))
    max_image_bytes = max(1048576, min(15728640, max_image_bytes))

    voice_enabled = _env_bool("VOICE_ENABLED", True)
    voice_admin_only = _env_bool("VOICE_ADMIN_ONLY", False)
    groq_stt_model = os.getenv("GROQ_STT_MODEL", "whisper-large-v3-turbo")
    voice_stt_language = os.getenv("VOICE_STT_LANGUAGE", "pl")
    voice_tts_voice = os.getenv("VOICE_TTS_VOICE", "pl-PL-MarekNeural")
    voice_tts_rate = os.getenv("VOICE_TTS_RATE", "+0%")

    database_path = os.getenv("DATABASE_PATH", "./data/cipereusz-premium.sqlite3")
    # modele whispera obok bazy, zeby w dockerze przetrwaly przebudowe (wolumen /app/data)
    voice_stt_model_dir = os.getenv("VOICE_STT_MODEL_DIR", "").strip() or os.path.join(
        os.path.dirname(database_path) or ".", "whisper"
    )

    images_dir = os.getenv("IMAGES_DIR", "").strip() or os.path.join(
        os.path.dirname(database_path) or ".", "obrazki"
    )

    archive_path = os.getenv("ARCHIVE_PATH", "").strip() or os.path.join(
        os.path.dirname(database_path) or ".", "archiwum.sqlite3"
    )

    voice_log_path = os.getenv("VOICE_LOG_PATH", "").strip() or os.path.join(
        os.path.dirname(database_path) or ".", "glosowy.sqlite3"
    )

    memory_pending_cap = int(os.getenv("MEMORY_PENDING_CAP", "300"))
    memory_pending_cap = max(40, memory_pending_cap)

    log_level = os.getenv("LOG_LEVEL", "INFO")
    log_file = os.getenv("LOG_FILE", "./logs/cipereusz.log")

    return BotConfig(
        discord_token=os.environ["TOKEN_DISCORD"],
        groq_api_key=os.environ["GROQ_API_KEY"],
        groq_chat_model=os.getenv("GROQ_CHAT_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct"),
        groq_vision_model=os.getenv("GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct"),
        groq_fallback_model="".join(_optional("GROQ_FALLBACK_MODEL", "openai/gpt-oss-120b")[:1]),
        groq_memory_model=os.getenv("GROQ_MEMORY_MODEL", "").strip(),
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
        openrouter_model=os.getenv("OPENROUTER_MODEL", "").strip(),
        openrouter_vision_model=os.getenv("OPENROUTER_VISION_MODEL", "").strip(),
        openrouter_memory_model=os.getenv("OPENROUTER_MEMORY_MODEL", "").strip(),
        openrouter_backup_models=_optional(
            "OPENROUTER_BACKUP_MODELS", "google/gemma-4-31b-it:free,google/gemma-4-26b-a4b-it:free"
        ),
        openrouter_vision_backup_models=_env_list(
            "OPENROUTER_VISION_BACKUP_MODELS", "google/gemma-4-26b-a4b-it:free"
        ),
        openrouter_paid_models=_env_list(
            "OPENROUTER_PAID_MODEL", "qwen/qwen4-35b-a3b:floor,google/gemma-4-26b-a4b-it:floor"
        ),
        reply_wait=max(2.0, float(os.getenv("REPLY_WAIT_SECONDS", "8"))),
        database_path=database_path,
        random_reply_chance=float(os.getenv("RANDOM_REPLY_CHANCE", "0.05")),
        idle_seconds=int(os.getenv("IDLE_SECONDS", "7200")),
        memory_batch_size=int(os.getenv("MEMORY_BATCH_SIZE", "20")),
        memory_recent_messages=int(os.getenv("MEMORY_RECENT_MESSAGES", "24")),
        context_messages=max(2, int(os.getenv("CONTEXT_MESSAGES", "15"))),
        admin_user_id=int(os.getenv("ADMIN_USER_ID", "321309474667233284")),
        allowed_bot_id=int(os.getenv("BOT_PING_ID", "1437781243751301264")),
        allowed_bot_ping_chance=bot_ping_chance,
        random_ping_enabled=random_ping_enabled,
        random_ping_min_seconds=random_ping_min_seconds,
        random_ping_max_seconds=random_ping_max_seconds,
        random_channel_id=random_channel_id,
        image_reply_chance=image_reply_chance,
        random_image_chance=random_image_chance,
        max_image_bytes=max_image_bytes,
        memes_enabled=_env_bool("MEMES_ENABLED", True),
        meme_reply_chance=max(0.0, min(1.0, float(os.getenv("MEME_REPLY_CHANCE", "0.1")))),
        meme_random_chance=max(0.0, min(1.0, float(os.getenv("MEME_RANDOM_CHANCE", "0.3")))),
        image_describe_daily=max(0, int(os.getenv("IMAGE_DESCRIBE_DAILY", "400"))),
        images_max_bytes=max(50, int(os.getenv("IMAGES_MAX_MB", "5000"))) * 1024 * 1024,
        images_dir=images_dir,
        voice_enabled=voice_enabled,
        voice_admin_only=voice_admin_only,
        groq_stt_model=groq_stt_model,
        voice_stt_language=voice_stt_language,
        voice_listen=_env_bool("VOICE_LISTEN", True),
        voice_stt=os.getenv("VOICE_STT", "hybrid").strip().lower(),
        voice_stt_local_model=os.getenv("VOICE_STT_LOCAL_MODEL", "base").strip(),
        voice_stt_threads=max(1, int(os.getenv("VOICE_STT_THREADS", "2"))),
        voice_stt_model_dir=voice_stt_model_dir,
        voice_tts_voice=voice_tts_voice,
        voice_tts_rate=voice_tts_rate,
        voice_tts=os.getenv("VOICE_TTS", "local").strip().lower(),
        voice_tts_local_voice=os.getenv("VOICE_TTS_LOCAL_VOICE", "").strip() or "pl_PL-meski_wg_glos-medium",
        voice_tts_model_dir=os.path.join(os.path.dirname(database_path) or ".", "piper"),
        haunt_enabled=_env_bool("HAUNT_ENABLED", True),
        ideas_enabled=_env_bool("IDEAS_ENABLED", True),
        archive_enabled=_env_bool("ARCHIVE_ENABLED", True),
        archive_path=archive_path,
        voice_log_enabled=_env_bool("VOICE_LOG_ENABLED", True),
        voice_log_path=voice_log_path,
        tape_enabled=_env_bool("TAPE_ENABLED", True),
        detonator_enabled=_env_bool("DETONATOR_ENABLED", True),
        science_enabled=_env_bool("SCIENCE_ENABLED", True),
        rhythm_enabled=_env_bool("RHYTHM_ENABLED", True),
        seismograph_enabled=_env_bool("SEISMOGRAPH_ENABLED", True),
        reposts_enabled=_env_bool("REPOSTS_ENABLED", True),
        gif_duels_enabled=_env_bool("GIF_DUELS_ENABLED", True),
        search_enabled=_env_bool("SEARCH_ENABLED", True),
        # model i indeks; wszystko tam da sie odtworzyc, wiec kopia zapasowa moze ten katalog pominac
        search_dir=os.path.join(os.path.dirname(database_path) or ".", "szukanie"),
        prophecy_days=max(0.0, float(os.getenv("PROPHECY_DAYS", "7"))),
        scribe_enabled=_env_bool("SCRIBE_ENABLED", True),
        night_llm_url=os.getenv("NIGHT_LLM_URL", "").strip(),
        night_llm_model=os.getenv("NIGHT_LLM_MODEL", "").strip(),
        night_vision_model=os.getenv("NIGHT_VISION_MODEL", "").strip(),
        night_llm_key=os.getenv("NIGHT_LLM_KEY", "").strip(),
        night_hours=parse_hours(os.getenv("NIGHT_HOURS", "3-9")),
        night_always_until=parse_until(os.getenv("NIGHT_ALWAYS_UNTIL", "")),
        night_think=os.getenv("NIGHT_THINK", "").strip().lower(),
        night_wake_mac=os.getenv("NIGHT_WAKE_MAC", "").strip(),
        night_wake_address=os.getenv("NIGHT_WAKE_ADDRESS", "").strip() or "255.255.255.255",
        haunt_min_days=max(0.5, float(os.getenv("HAUNT_MIN_DAYS", "3"))),
        memory_pending_cap=memory_pending_cap,
        log_level=log_level,
        log_file=log_file,
    )
