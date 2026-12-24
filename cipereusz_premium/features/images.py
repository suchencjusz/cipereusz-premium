"""Obrazki: linki z czatu, kranus, pobieranie i wysylanie."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import urllib.parse
import urllib.request
from datetime import timedelta

import discord

from .common import _ARCHIVE_MAX_BYTES, _is_image_attachment, _now

log = logging.getLogger(__name__)

_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
_IMAGE_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_KRANUS_IMAGES_URL = "https://kranus.pro/obrazki.html"
# tyle sekund discord dostaje na zrobienie podgladu linku z obrazkiem
_EMBED_WAIT = 2.0


class ImagesMixin:
    @staticmethod
    def _preview_urls(embeds: list[discord.Embed]) -> list[str]:
        """Obrazki z linkow tylko przez podglad discorda: bot na domowym serwerze nie moze pobierac
        dowolnych adresow podanych przez ludzi, bo ktos podalby adres z sieci lokalnej."""
        urls: list[str] = []
        for embed in embeds:
            proxies = (getattr(getattr(embed, kind, None), "proxy_url", None) for kind in ("image", "thumbnail"))
            urls += [url for url in proxies if url][:1]
        return urls

    async def _first_image_bytes(self, message: discord.Message) -> bytes | None:
        for attachment in message.attachments:
            if _is_image_attachment(attachment) and attachment.size <= _ARCHIVE_MAX_BYTES:
                return await attachment.read()

        embeds = message.embeds
        if not embeds and self._extract_image_urls(message.content):
            # discord dokleja podglad linku dopiero chwile po wyslaniu wiadomosci
            await asyncio.sleep(_EMBED_WAIT)
            try:
                embeds = (await message.channel.fetch_message(message.id)).embeds
            except discord.HTTPException:
                log.info("obrazki: nie moge dociagnac podgladu wiadomosci %s", message.id)

        for url in self._preview_urls(embeds):
            image_bytes = await self._download_image(url, self.config.max_image_bytes)
            if image_bytes is not None:
                return image_bytes
        return None

    def _track_images(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        for url in self._collect_message_image_urls(message):
            self._remember_image(message.guild.id, url)

    def _remember_image(self, guild_id: int, url: str) -> None:
        if not url:
            return
        if not self._is_image_url(url):
            return
        cache = self.recent_images[guild_id]
        if url in cache:
            return
        cache.append(url)

    def _collect_message_image_urls(self, message: discord.Message) -> list[str]:
        urls: list[str] = []

        for attachment in message.attachments:
            if _is_image_attachment(attachment):
                urls.append(attachment.url)

        if message.content:
            urls.extend(self._extract_image_urls(message.content))

        for embed in message.embeds:
            image_url = getattr(getattr(embed, "image", None), "url", None)
            if image_url:
                urls.append(image_url)
            thumb_url = getattr(getattr(embed, "thumbnail", None), "url", None)
            if thumb_url:
                urls.append(thumb_url)

        deduped = list(dict.fromkeys(urls))
        return [url for url in deduped if self._is_image_url(url)]

    def _extract_image_urls(self, text: str) -> list[str]:
        if not text:
            return []
        urls: list[str] = []
        for match in _IMAGE_URL_RE.finditer(text):
            url = match.group(0).rstrip(")].,!?\"'")
            if self._is_image_url(url):
                urls.append(url)
        return list(dict.fromkeys(urls))

    def _is_image_url(self, url: str) -> bool:
        if not url:
            return False
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            return False
        path = parsed.path.lower()
        if any(path.endswith(ext) for ext in _IMAGE_EXTENSIONS):
            return True
        if "discordapp" in parsed.netloc:
            qs = urllib.parse.parse_qs(parsed.query)
            fmt = (qs.get("format", [""])[0] or "").lower()
            if fmt in {"png", "jpg", "jpeg", "gif", "webp"}:
                return True
        return False

    async def _fetch_image_bytes(self, url: str) -> bytes | None:
        if not self._is_image_url(url):
            return None
        return await self._download_image(url, self.config.max_image_bytes)

    async def _download_image(self, url: str, max_bytes: int) -> bytes | None:
        def _fetch() -> bytes | None:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Linux; DiscordBot)"},
            )
            with urllib.request.urlopen(req, timeout=10) as response:
                content_type = str(response.headers.get("Content-Type", "")).lower()
                if content_type and not content_type.startswith("image/"):
                    return None
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    return None
                return data

        try:
            return await asyncio.to_thread(_fetch)
        except Exception:
            return None

    async def _get_kranus_images(self) -> list[str]:
        now = _now()
        cache_age = timedelta(minutes=30)

        if self._kranus_cache and self._kranus_cache_time:
            if now - self._kranus_cache_time < cache_age:
                return self._kranus_cache

        def _fetch() -> str:
            req = urllib.request.Request(
                _KRANUS_IMAGES_URL,
                headers={"User-Agent": "Mozilla/5.0 (Linux; DiscordBot)"},
            )
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.read().decode("utf-8", errors="ignore")

        try:
            html_text = await asyncio.to_thread(_fetch)
        except Exception:
            return self._kranus_cache

        urls: list[str] = [
            f"https://kranus.pro/fotki/{index}.gif" for index in range(1, 76)
        ]
        for match in re.findall(r"(?:src|href)=[\"']([^\"']+)[\"']", html_text, flags=re.IGNORECASE):
            candidate = urllib.parse.urljoin(_KRANUS_IMAGES_URL, match)
            if self._is_image_url(candidate):
                urls.append(candidate)

        urls = list(dict.fromkeys(urls))[:150]
        if urls:
            self._kranus_cache = urls
            self._kranus_cache_time = now

        return self._kranus_cache

    async def _pick_image_url(self, guild_id: int, source: str = "auto") -> str:
        source = (source or "auto").lower()

        if source == "recent":
            recent = list(self.recent_images[guild_id])
            return random.choice(recent) if recent else ""

        if source == "kranus":
            kranus = await self._get_kranus_images()
            return random.choice(kranus) if kranus else ""

        if source == "auto":
            recent = list(self.recent_images[guild_id])
            kranus = await self._get_kranus_images()
            if recent and (not kranus or random.random() < 0.6):
                return random.choice(recent)
            if kranus:
                return random.choice(kranus)
            if recent:
                return random.choice(recent)

        return ""

    async def _maybe_send_image_reply(
        self,
        message: discord.Message,
        guild_id: int,
        *,
        chance: float,
    ) -> bool:
        return await self._maybe_send_image_message(
            message.channel,
            guild_id,
            chance=chance,
            reply_to=message,
        )

    async def _maybe_send_image_message(
        self,
        channel: discord.abc.Messageable,
        guild_id: int,
        *,
        chance: float,
        ping_user_id: str | int | None = None,
        reply_to: discord.Message | None = None,
        source: str = "auto",
        caption: str = "",
    ) -> bool:
        if chance <= 0 or random.random() >= chance:
            return False

        url = await self._pick_image_url(guild_id, source=source)
        if not url:
            return False

        content = url
        if caption:
            content = f"{caption} {url}".strip()
        if ping_user_id is not None:
            content = f"<@{ping_user_id}> {content}"

        if reply_to is not None:
            await reply_to.reply(content, mention_author=False)
        else:
            await channel.send(content)

        return True
