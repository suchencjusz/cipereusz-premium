"""Memy: archiwum obrazkow, ich opisy i przerabianie na memy."""

from __future__ import annotations

import asyncio
import logging
import random
import sys
import time
from typing import Any

import discord
from discord.ext import bridge, tasks

from ..gallery import Picture
from ..jobs import tracked
from ..memes import ANIMATIONS, EFFECTS, MEME_MAX_BYTES, parse_meme_line, render_meme, thumbnail
from ..text import drop_urls, truncate_words
from .common import (
    _ARCHIVE_MAX_BYTES,
    _EFFECT_LIST,
    _FONT_LIST,
    _PROACTIVE_MAX_TOKENS,
    Draft,
    ToolContext,
    _is_image_attachment,
)

log = logging.getLogger(__name__)

# po nieudanym opisie obrazka tyle sekund przerwy, zeby nie palic limitu na zapchany model
_DESCRIBE_BREAK = 600
# jaka czesc wrzucanych obrazkow jest z archiwum serwera, reszta to gify z kranusa
_ARCHIVE_SHARE = 0.8


class MemesMixin:
    def _register_memes_commands(self) -> None:
        @self.bridge_command(name="zbierzobrazki")
        @bridge.bridge_option(
            "ilosc", int, required=False, default=2000, min_value=10, max_value=20000,
            description="ile ostatnich wiadomosci przejrzec",
        )
        async def zbierzobrazki(ctx: bridge.BridgeContext, ilosc: int = 2000) -> None:
            """(admin) dodaje do archiwum stare obrazki z tego kanalu"""
            if ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            if ctx.guild is None or not self.gallery.is_open:
                await ctx.respond("archiwum obrazkow jest wylaczone", ephemeral=True)
                return
            await ctx.respond(f"przegladam {ilosc} wiadomosci, dam znac jak skoncze", ephemeral=True)
            saved = 0
            try:
                async for message in ctx.channel.history(limit=max(10, min(20000, int(ilosc)))):
                    saved += await self._archive_images(message)
            except Exception:
                log.exception("zbierzobrazki: przerwane")
            # zwykla wiadomosc, bo odpowiedz na komende slash wygasa po 15 minutach
            await ctx.channel.send(f"nowe obrazki w archiwum: {saved}")

    def _schedule_archive(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot or not self.gallery.is_open:
            return
        if not message.attachments and not message.embeds:
            return
        task = asyncio.create_task(self._archive_images(message))
        self._archive_tasks.add(task)
        task.add_done_callback(self._archive_tasks.discard)

    async def _archive_images(self, message: discord.Message) -> int:
        """Zapisuje obrazki z wiadomosci razem z autorem i podpisem. Zwraca, ile bylo nowych."""
        if message.guild is None or message.author.bot:
            return 0

        sources: list[Any] = [
            attachment
            for attachment in message.attachments
            if _is_image_attachment(attachment) and attachment.size <= _ARCHIVE_MAX_BYTES
        ]
        sources += self._preview_urls([embed for embed in message.embeds if embed.type in {"image", "gifv"}])
        if not sources:
            return 0

        channel = message.channel
        caption = truncate_words(drop_urls(self._normalize_message_content(message)), 300)
        people = {str(user.id) for user in message.mentions if not user.bot}
        saved = 0
        async with self._archive_slots:
            people.update(await self.memory.find_people(caption))
            for source in sources:
                try:
                    data = (
                        await self._download_image(source, _ARCHIVE_MAX_BYTES)
                        if isinstance(source, str)
                        else await source.read()
                    )
                    saved += data is not None and await self.gallery.add(
                        data,
                        guild_id=message.guild.id,
                        channel_id=channel.id,
                        user_id=message.author.id,
                        username=message.author.display_name,
                        caption=caption,
                        people=people,
                        nsfw=channel.is_nsfw() if hasattr(channel, "is_nsfw") else False,
                        created_at=message.created_at.isoformat(),
                    )
                except Exception:
                    log.warning("obrazki: nie udalo sie zapisac obrazka z wiadomosci %s", message.id, exc_info=True)
        return saved

    @tasks.loop(seconds=60)
    @tracked("opisuje obrazki")
    async def describe_images(self) -> None:
        """Po kilka na minute, zeby nie zapchac darmowego modelu."""
        if time.monotonic() < self._describe_after:
            return
        try:
            at_home = self.llm.describes_at_home
            # dzienny limit chroni chmure, wlasnego serwera nie dotyczy
            per_day = sys.maxsize if at_home else self.config.image_describe_daily
            for picture in await self.gallery.undescribed(per_day, limit=6):
                if not (await self.llm.night.ready() if at_home else self.llm.can_describe):
                    return
                try:
                    jpeg = await asyncio.to_thread(lambda path=picture.path: thumbnail(path.read_bytes()))
                except Exception:
                    log.warning("obrazki: nie da sie odczytac %s", picture.path, exc_info=True)
                    description = ""
                else:
                    description = await self.llm.describe_image(jpeg)
                    if not description:
                        self._describe_after = time.monotonic() + _DESCRIBE_BREAK
                await self.gallery.save_description(picture.id, description)
                if time.monotonic() < self._describe_after:
                    return
        except Exception:
            log.exception("obrazki: opisywanie nieudane")

    @classmethod
    def _can_show(cls, picture: Picture, channel: Any) -> bool:
        return cls._can_show_from(picture.channel_id, channel, picture.nsfw)

    @staticmethod
    def _can_show_from(channel_id: int, channel: Any, nsfw: bool = False) -> bool:
        """Rzecz z kanalu nsfw idzie tylko na nsfw, a z prywatnego tylko tam, gdzie wszyscy go widza."""
        def is_nsfw(place: Any) -> bool:
            return bool(place.is_nsfw()) if hasattr(place, "is_nsfw") else False

        if channel_id == channel.id:
            return True
        source = channel.guild.get_channel_or_thread(channel_id)
        if source is None:
            return False
        if (nsfw or is_nsfw(source)) and not is_nsfw(channel):
            return False
        return MemesMixin._visible_from(source, channel)

    @staticmethod
    def _visible_from(source: Any, channel: Any) -> bool:
        """Czy kazdy, kto widzi channel, widzi tez source."""
        if source.id == channel.id:
            return True
        if source.type == discord.ChannelType.private_thread:
            return False
        # role i osoby z wlasnymi uprawnieniami na ktoryms z tych kanalow (watek ma je po rodzicu)
        viewers = list(channel.guild.roles)
        for place in (source, channel):
            viewers += getattr(getattr(place, "parent", None) or place, "overwrites", {})
        return all(
            source.permissions_for(viewer).view_channel
            for viewer in viewers
            if channel.permissions_for(viewer).view_channel
        )

    def _meme_blocked(self, channel: Any) -> str:
        """Dlaczego na tym kanale nie da sie wyslac mema; pusty tekst, gdy sie da."""
        guild = getattr(channel, "guild", None)
        if guild is None:
            return "memy robię tylko na serwerze, nie na privie"
        if not self.gallery.is_open:
            return "memy są wyłączone w ustawieniach (MEMES_ENABLED)"
        if guild.me is not None and not channel.permissions_for(guild.me).attach_files:
            return "mema bym zrobił, ale nie mam na tym kanale uprawnienia \"załączanie plików\", niech admin mi je włączy"
        return ""

    async def _meme_pictures(
        self, channel: Any, people: list[str], topic: str, *, limit: int, rested: bool = False
    ) -> list[Picture]:
        if self._meme_blocked(channel):
            return []
        guild = channel.guild
        found: list[Picture] = []
        for picture in await self.gallery.find(guild.id, people, topic, rested=rested):
            if self._can_show(picture, channel):
                found.append(picture)
                if len(found) == limit:
                    break
        return found

    async def _archive_file(
        self, channel: Any, topic: str = "", *, rested: bool = False
    ) -> tuple[Picture, tuple[bytes, str]] | None:
        """Obrazek z archiwum bez przerobek, gotowy do wyslania; None, gdy zaden sie nie nadaje."""
        people = await self.memory.find_people(topic) if topic else []
        for picture in await self._meme_pictures(channel, people, topic, limit=5, rested=rested):
            try:
                data = await asyncio.to_thread(picture.path.read_bytes)
            except OSError:
                log.warning("obrazki: brak pliku %s", picture.path)
                continue
            if len(data) <= MEME_MAX_BYTES:
                return picture, (data, f"obrazek{picture.path.suffix}")
        return None

    async def _pick_picture(self, channel: Any, topic: str = "") -> tuple[Picture, tuple[bytes, str]] | str:
        """Obrazek sam z siebie: zwykle z archiwum, czasem adres gifa z kranusa; pusty tekst, gdy nie ma nic."""
        if random.random() < _ARCHIVE_SHARE:
            return await self._archive_file(channel, topic, rested=True) or await self._pick_image_url()
        return await self._pick_image_url() or await self._archive_file(channel, topic, rested=True) or ""

    async def _kranus_picture(self, channel: Any) -> tuple[bytes | None, bytes | None]:
        """Losowy gif z kranusa i jego pierwsza klatka dla modelu; (None, None), gdy sie nie da."""
        for _ in range(3):
            data = await self._fetch_image_bytes(await self._pick_image_url())
            if data is None:
                continue
            try:
                return data, await asyncio.to_thread(thumbnail, data)
            except Exception:
                log.info("memy: nie da sie odczytac gifa z kranusa", exc_info=True)
        return None, None

    @staticmethod
    def _meme_section(context: ToolContext, asked: bool) -> str:
        lines = [
            "OBRAZKI DO MEMA (narzędzie make_meme, "
            + ("rozmówca chce mema, więc go użyj):" if asked else "użyj tylko, gdy masz naprawdę dobry pomysł):")
        ]
        if context.chat_image is not None:
            lines.append(f"- 0: {context.chat_image_note}")
        lines += [f"- {picture.id}: {truncate_words(picture.about, 220)}" for picture in context.pictures.values()]
        return "\n".join(lines)

    async def _render_into(
        self, context: ToolContext, image_id: int, text: str, font: str, animation: str, effect: str = "brak"
    ) -> bool:
        """Sklada mema i odklada go w kontekscie odpowiedzi."""
        effect = effect if effect in EFFECTS and effect != "brak" else context.effect
        picture = context.pictures.get(image_id)
        if picture is None and (image_id != 0 or context.chat_image is None):
            return False
        try:
            data = context.chat_image if picture is None else await asyncio.to_thread(picture.path.read_bytes)
            context.meme = await asyncio.to_thread(render_meme, data, text, font, animation, effect)
        except Exception:
            log.warning("memy: nie udalo sie zlozyc mema", exc_info=True)
            return False
        context.meme_picture_id = picture.id if picture is not None else 0
        log.info(
            "memy: zlozony %s, %d KB, obrazek=%d efekt=%s", context.meme[1], len(context.meme[0]) // 1024, image_id, effect
        )
        return True

    async def _send_random_meme(self, channel: Any, guild_id: int, user_id: int, name: str) -> bool:
        """Mem z archiwum z oznaczeniem osoby. False, gdy nie ma z czego albo nie wyszlo."""
        pictures = await self._meme_pictures(channel, [str(user_id)], "", limit=1, rested=True)
        if not pictures:
            return False
        picture = pictures[0]
        try:
            # bez opisu model musi obrazek zobaczyc sam
            seen = None if picture.description else await asyncio.to_thread(
                lambda: thumbnail(picture.path.read_bytes())
            )
        except Exception:
            log.warning("memy: nie da sie odczytac %s", picture.path, exc_info=True)
            return False

        draft = await self._compose(
            channel,
            guild_id,
            target_id=user_id,
            target_name=name,
            prompt=(
                f"[robisz mema i zaczepiasz nim {name}. obrazek: {picture.about}. "
                "wymyśl śmieszny tekst nad obrazek, najwyżej 12 słów, pasujący do tego, co na nim widać. "
                "odpowiedz jedną linią w postaci: font | animacja | efekt | tekst. "
                f"fonty: {_FONT_LIST}. animacje: {', '.join(ANIMATIONS)}. "
                f"efekty: {_EFFECT_LIST}; zwykle brak, mocniejszy tylko do absurdalnego żartu]"
            ),
            image_bytes=seen,
            temperature=0.95,
            max_tokens=_PROACTIVE_MAX_TOKENS,
        )
        font, animation, effect, text = parse_meme_line(draft.text)
        context = ToolContext(guild_id, channel.id, user_id, pictures={picture.id: picture})
        if not await self._render_into(context, picture.id, text, font, animation, effect):
            return False
        meme = Draft(text="", ping_user_id=user_id, meme=context.meme)
        await channel.send(meme.content, **meme.files)
        await self.gallery.mark_used(picture.id)
        return True
