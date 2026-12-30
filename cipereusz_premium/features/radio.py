"""Serwis radiowy i jego sponsor."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from datetime import timedelta
from typing import Any

import discord
from discord.ext import bridge

from ..radio import (
    EXTRA_VOICES,
    RADIO_PERSONA,
    WEATHER_URL,
    asks_sponsor,
    clean_sponsor,
    describe_weather,
    new_sponsor,
    parse_script,
    radio_embed,
    stops_radio,
    wants_radio,
    write_jingle,
)
from ..text import split_message
from ..tools import _fetch_url
from .common import _BUSY_REPLY, _NO_MODEL, Say, _now, _now_local

log = logging.getLogger(__name__)

# tyle odpoczywa radio miedzy audycjami
_RADIO_COOLDOWN = 120
_RADIO_LOG_CHARS = 7000
_RADIO_MAX_TOKENS = 1100


class RadioMixin:
    def _register_radio_commands(self) -> None:
        @self.bridge_command(name="radio")
        async def radio(ctx: bridge.BridgeContext) -> None:
            """serwis radiowy z ostatniej doby na tym kanale, dziala tez po napisaniu: pusc radio"""
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze")
                return
            await ctx.defer()
            await self.run_radio(ctx.guild, ctx.channel, ctx.author, ctx.respond)

        @self.bridge_command(name="sponsor")
        @bridge.bridge_option("nazwa", str, required=False, default="", description="kto ma byc sponsorem; puste = pokaz obecnego")
        async def sponsor(ctx: bridge.BridgeContext, *, nazwa: str = "") -> None:
            """ustawia sponsora radia, nowy nadpisuje poprzedniego"""
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze")
                return
            name = clean_sponsor(nazwa)
            await ctx.respond(
                await self._set_sponsor(ctx.guild.id, name) if name else await self._sponsor_info(ctx.guild.id)
            )

    async def _sponsor_info(self, guild_id: int) -> str:
        name = await self.memory.get_setting(f"sponsor:{guild_id}")
        return f"sponsorem radia jest {name}" if name else "radio nie ma sponsora, ustaw go przez /sponsor"

    async def _set_sponsor(self, guild_id: int, name: str) -> str:
        name = discord.utils.escape_mentions(name)
        await self.memory.set_setting(f"sponsor:{guild_id}", name)
        return f"zaksięgowane, sponsorem radia cipereusz jest teraz {name}"

    async def _radio_request(self, guild: discord.Guild, channel: Any, author: Any, text: str, say: Say) -> bool:
        """Radio zamowione zwyklym zdaniem, na czacie albo na glos. False, gdy to nie o radiu."""
        session = self.voice_sessions.get(guild.id)
        name = new_sponsor(text)
        if name or asks_sponsor(text):
            answer = await self._set_sponsor(guild.id, name) if name else await self._sponsor_info(guild.id)
            await say(answer)
            if session is not None:
                await session.speak(answer)
        elif stops_radio(text):
            stopped = session is not None and session.stop_broadcast()
            await say("dobra, schodzę z anteny" if stopped else "przecież nic nie nadaję")
        elif wants_radio(text):
            await self.run_radio(guild, channel, author, say)
        else:
            return False
        return True

    async def _radio_prompt(self, guild_id: int, channel: Any) -> str:
        lines: list[str] = []
        try:
            async for message in channel.history(limit=300, after=_now() - timedelta(days=1), oldest_first=False):
                content = self._turn_text(message)
                if content and not message.author.bot and not content.startswith(("!", "/")):
                    lines.append(f"{message.author.display_name}: {content}")
        except discord.HTTPException as exc:
            log.warning("radio: nie moge przeczytac kanalu: %s", exc)
        try:
            weather = describe_weather(await asyncio.to_thread(_fetch_url, WEATHER_URL, 8))
        except Exception as exc:
            log.warning("radio: brak pogody: %s", exc)
            weather = "brak, meteorolog zaginął; powiedz to słuchaczom i nie podawaj żadnych liczb"
        sponsor = await self.memory.get_setting(f"sponsor:{guild_id}")
        lines.reverse()
        return (
            f"TERAZ: {_now_local():%Y-%m-%d %H:%M}\nDANE POGODOWE: {weather}\n"
            f"SPONSOR: {sponsor or 'brak, wymyśl nieistniejącą, absurdalną firmę'}\n\n"
            "LOG CZATU Z OSTATNIEJ DOBY:\n" + ("\n".join(lines)[-_RADIO_LOG_CHARS:] or "(cisza, nikt nic nie napisał)")
        )

    async def run_radio(self, guild: discord.Guild, channel: Any, author: Any, say: Say) -> None:
        """Audycja: tekst na czat, a na kanale glosowym takze na glos."""
        cooldown = int(self._radio_next.get(guild.id, 0.0) - time.monotonic())
        if guild.id in self._radio_on or cooldown > 0:
            await say("już jestem na antenie albo na sali sądowej" if guild.id in self._radio_on else f"antena stygnie, za {cooldown}s")
            return

        self._radio_on.add(guild.id)
        voices: asyncio.Task | None = None
        try:
            session = self.voice_sessions.get(guild.id)
            place = getattr(getattr(author, "voice", None), "channel", None)
            allowed = self.config.voice_enabled and (
                not self.config.voice_admin_only or author.id == self.config.admin_user_id
            )
            if session is None and place is not None and allowed:
                session = await self._join_voice(guild, place, channel.id)
            await say("📻 za chwilę wchodzimy na antenę" + ("" if session else ", ale tylko na piśmie, bo nikt nie siedzi ze mną na głosowym"))

            if session is not None:
                voices = asyncio.create_task(self.tts.load_extra(EXTRA_VOICES))
            prompt = await self._radio_prompt(guild.id, channel)
            segments = parse_script(await self.llm.write_script(RADIO_PERSONA, prompt, _RADIO_MAX_TOKENS))
            if not segments:
                await say("redaktor zapił i nie oddał tekstu, spróbuj jeszcze raz")
                return
            if channel.permissions_for(guild.me).embed_links:
                await channel.send(embeds=[radio_embed(segments)])
            else:
                text = "\n\n".join(f"**{segment.title}**\n{segment.text}" for segment in segments)
                for chunk in split_message(discord.utils.escape_mentions(text)):
                    await channel.send(chunk)
            self._radio_next[guild.id] = time.monotonic() + _RADIO_COOLDOWN

            if session is not None and voices is not None:
                await voices
                fd, jingle = tempfile.mkstemp(suffix=".wav")
                os.close(fd)
                await asyncio.to_thread(write_jingle, jingle)
                await session.broadcast(segments, jingle)
                self._radio_next[guild.id] = time.monotonic() + _RADIO_COOLDOWN
        except _NO_MODEL:
            log.warning("radio: zaden model nie odpowiedzial", exc_info=True)
            await say(_BUSY_REPLY)
        except Exception as exc:
            log.exception("radio: audycja nieudana")
            await say(f"awaria nadajnika ({type(exc).__name__})")
        finally:
            if voices is not None:
                await voices
            self._radio_on.discard(guild.id)
            if not self._radio_on:
                self.tts.drop_extra()
