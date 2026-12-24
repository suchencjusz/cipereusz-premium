"""Kod serwera: slowa ukryte co k-ta litere i nocna przepowiednia."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import random
import time
from datetime import datetime, timedelta
from typing import Any

import discord
from discord.ext import bridge

from .. import prophecy, rhythm
from ..archive import ArchivedMessage
from ..jobs import tracked
from .common import _get_local_tz, _now

log = logging.getLogger(__name__)


class ProphecyMixin:
    def _register_prophecy_commands(self) -> None:
        @self.bridge_command(name="kod")
        @bridge.bridge_option("slowo1", str, description="slowo, ktore szukam co k-ta litere")
        @bridge.bridge_option("slowo2", str, description="slowo, ktore ma sie z nim skrzyzowac")
        async def kod(ctx: bridge.BridgeContext, slowo1: str, slowo2: str) -> None:
            """szuka twoich dwoch slow ukrytych co k-ta litere w czacie (zabawa, czysty przypadek)"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._prophecy_reply(ctx.guild.id, slowo1, slowo2))

    async def _chat_letters(self, guild_id: int) -> prophecy.Text:
        """Najnowsze litery czatu, az do limitu, z data kazdej wiadomosci."""
        parts: list[ArchivedMessage] = []
        size = 0
        for message in reversed(await self.archive.messages(guild_id, limit=60_000)):
            parts.append(message)
            size += len(prophecy.letters_of(message.content))
            if size >= prophecy.MAX_LETTERS:
                break
        parts.reverse()
        return prophecy.Text([m.content for m in parts], [m.at for m in parts])

    async def _prophecy_reply(self, guild_id: int, first: str, second: str, intro: str = "") -> dict[str, Any]:
        """Argumenty dla send(): opis i obrazek kratki."""
        a, b = prophecy.clean_word(first), prophecy.clean_word(second)
        if not all(prophecy.MIN_WORD <= len(word) <= prophecy.MAX_WORD for word in (a, b)):
            return {"content": f"słowa muszą mieć od {prophecy.MIN_WORD} do {prophecy.MAX_WORD} liter"}
        if prophecy.is_banned(a) or prophecy.is_banned(b):
            return {"content": "tego wyrocznia nie czyta"}
        text = await self._chat_letters(guild_id)
        found = await asyncio.to_thread(prophecy.search, text.letters, a, b)
        poem = await asyncio.to_thread(prophecy.search, prophecy.pan_tadeusz(), a, b)
        shown = found or poem
        if shown is None:
            return {"content": f"wyrocznia milczy: ani u was, ani w „Panu Tadeuszu” nie ma {a.upper()} obok {b.upper()}. krótsze słowa mają większe szanse"}

        def skip_text(hit: prophecy.Hit) -> str:
            return f"co {abs(hit.skip)}. literę" + (" wspak" if hit.skip < 0 else "")

        if found is not None:
            moment = datetime.fromtimestamp(float(text.label_at(found.first.cells[0])), _get_local_tz())
            weekday = rhythm.WEEKDAYS[moment.weekday()]
            content = (
                f"🔮 **{a.upper()}** czytane {skip_text(found.first)}, a tuż obok **{b.upper()}**. "
                f"zapisaliście to sami, {weekday} {moment:%d.%m.%Y}. nie wierzysz, to policz"
            )
            content += (
                f"\n-# w „Panu Tadeuszu” też to jest ({skip_text(poem.first)}). przypadek? tak, czysty przypadek"
                if poem is not None else "\n-# w „Panu Tadeuszu” tego nie ma. Mickiewicz nie przewidział"
            )
        else:
            content = (
                f"🔮 u was {a.upper()} i {b.upper()} się nie spotkały, ale Mickiewicz to przewidział: "
                f"w „Panu Tadeuszu” {skip_text(poem.first)}"
            )
        image = await asyncio.to_thread(prophecy.render, shown)
        return {
            "content": f"{intro}{content}",
            "file": discord.File(io.BytesIO(image), filename="przepowiednia.png"),
        }

    @tracked("szuka przepowiedni")
    async def _night_prophecy(self, guild: discord.Guild) -> None:
        """Raz na PROPHECY_DAYS dni szuka w nocy imienia obok jakiejs przepowiedni."""
        if self.config.prophecy_days <= 0:
            return
        last = await self.memory.get_setting(f"kod_ostatni:{guild.id}")
        if last and time.time() - float(last) < self.config.prophecy_days * 86400:
            return
        names = sorted({
            word for word in (prophecy.clean_word(name) for name in await self._names(guild.id))
            if prophecy.MIN_WORD <= len(word) <= 10 and not prophecy.is_banned(word)
        })
        if not names:
            return
        text = await self._chat_letters(guild.id)

        def hunt() -> tuple[str, str] | None:
            best: prophecy.Prophecy | None = None
            deadline = time.monotonic() + 30
            for name in random.sample(names, min(6, len(names))):
                hits = prophecy.find_words(text.letters, name)
                for other in random.sample(prophecy.PROPHECY_WORDS, 10):
                    found = prophecy.search(text.letters, name, other, hits)
                    if found is not None and (best is None or found.area < best.area):
                        best = found
                if time.monotonic() > deadline:
                    break
            return (best.first.word, best.second.word) if best is not None else None

        pair = await asyncio.to_thread(hunt)
        log.info("kod: gildia=%s nocne szukanie: %s", guild.id, pair)
        if pair is not None:
            await self.memory.set_setting(f"kod_czeka:{guild.id}", json.dumps(pair))
            await self.memory.set_setting(f"kod_ostatni:{guild.id}", str(time.time()))

    async def _post_prophecy(self, guild: discord.Guild) -> None:
        """Nocna przepowiednia idzie na czat, gdy ktos akurat pisze."""
        saved = await self.memory.get_setting(f"kod_czeka:{guild.id}")
        last = self.last_activity.get(guild.id)
        if not saved or last is None or _now() - last > timedelta(minutes=20):
            return
        channel = self.get_channel(self.config.random_channel_id) if self.config.random_channel_id else None
        channel = channel or self.get_channel(self._last_channel.get(guild.id, 0)) or self._pick_text_channel(guild)
        if channel is None:
            return
        await self.memory.set_setting(f"kod_czeka:{guild.id}", "")
        first, second = json.loads(saved)
        reply = await self._prophecy_reply(guild.id, first, second, "w nocy przeczytałem wasze wiadomości co do litery. ")
        if "file" in reply:
            await channel.send(**reply)
