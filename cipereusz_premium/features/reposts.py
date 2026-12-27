"""Bylo!: odpowiedz pod linkiem, ktory ktos juz wrzucil, i komenda /bylo."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import reposts
from ..archive import ArchivedMessage
from ..epidemic import duration

log = logging.getLogger(__name__)

# o tym samym linku najwyzej raz na dobe, zeby jedna rozmowa nie skonczyla sie seria odpowiedzi
_QUIET_SECONDS = 86400


def _jump(message: ArchivedMessage) -> str:
    return f"https://discord.com/channels/{message.guild_id}/{message.channel_id}/{message.id}"


class RepostsMixin:
    def _register_reposts_commands(self) -> None:
        @self.bridge_command(name="bylo")
        @commands.cooldown(1, 15, commands.BucketType.guild)
        async def bylo(ctx: bridge.BridgeContext) -> None:
            """najczesciej powtarzane linki i po jakim czasie wracaja"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(embed=await self._reposts_embed(ctx.guild.id, ctx.channel))

    async def _links_seen_from(self, guild_id: int, channel: Any) -> list[ArchivedMessage]:
        """Wiadomosci z linkami, tylko z kanalow, ktore widza wszyscy czytajacy odpowiedz."""
        visible = {
            channel_id for channel_id in await self.archive.channels(guild_id) if self._can_show_from(channel_id, channel)
        }
        return await self.archive.with_links(guild_id, visible)

    async def _check_repost(self, message: discord.Message) -> None:
        """Odpowiada pod linkiem, ktory wczesniej wrzucil ktos inny."""
        if not self.config.reposts_enabled or not self.archive.is_open or self._to_archive(message) is None:
            return
        keys = reposts.links(message.content or "")
        # wolajacy bota dostaje zwykla odpowiedz, druga bylaby za duzo
        if not keys or (self.user is not None and self.user.mentioned_in(message)):
            return
        try:
            first = await self._first_post(message, keys)
            if first is not None:
                name = discord.utils.escape_markdown(first.author)
                await message.reply(
                    f"♻️ Było! Pierwszy raz: **{name}**, <t:{int(first.at)}:D> (<t:{int(first.at)}:R>) "
                    f"na <#{first.channel_id}>, [zobacz]({_jump(first)})",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except Exception:
            log.exception("bylo: nie udalo sie sprawdzic wiadomosci %s", message.id)

    async def _first_post(self, message: discord.Message, keys: list[str]) -> ArchivedMessage | None:
        guild_id, now = message.guild.id, time.time()
        rows = await self._links_seen_from(guild_id, message.channel)
        found = await asyncio.to_thread(reposts.trace, [row for row in rows if row.id < message.id])
        repeated = {
            key: found[key].first for key in keys
            if key in found and found[key].first.author_id != message.author.id
        }
        self._reposts_said = {said: at for said, at in self._reposts_said.items() if now - at < _QUIET_SECONDS}
        fresh = {key: first for key, first in repeated.items() if (guild_id, key) not in self._reposts_said}
        if not fresh:
            return None
        # odpowiedz na wiadomosc z tym linkiem to cytat, a nie powtorka
        quoted = await self._referenced_message(message)
        if quoted is not None:
            for key in reposts.links(quoted.content or ""):
                fresh.pop(key, None)
        if not fresh:
            return None
        self._reposts_said.update({(guild_id, key): now for key in fresh})
        return min(fresh.values(), key=lambda first: first.at)

    async def _reposts_embed(self, guild_id: int, channel: Any) -> discord.Embed:
        with self.jobs.track("liczy powtórki linków"):
            rows = await self._links_seen_from(guild_id, channel)
            found = await asyncio.to_thread(reposts.trace, rows)
            names = await self.archive.author_names(guild_id)
        embed = discord.Embed(title="♻️ było!", color=discord.Color.dark_teal())
        embed.set_footer(text="bez gifów, własnych powtórek i kanałów, których nie widzą wszyscy tutaj")
        top = reposts.ranking(found)
        if not top:
            embed.description = "nikt tu jeszcze nie powtórzył cudzego linku"
            return embed
        lines = []
        for place, link in enumerate(top, 1):
            label = link.key if len(link.key) <= 45 else link.key[:44] + "…"
            # w opisie linku nawiasy kwadratowe i formatowanie psuja markdown
            label = discord.utils.escape_markdown(label.replace("[", "(").replace("]", ")"))
            lines.append(
                f"{place}. [{label}]({_jump(link.first)}) **×{len(link.repeats)}**, "
                f"pierwszy raz: {discord.utils.escape_markdown(names[link.first.author_id])}, <t:{int(link.first.at)}:d>"
            )
        embed.description = "**najczęściej powtarzane** (× to liczba powtórek)\n" + "\n".join(lines)
        embed.add_field(name="☢️ okres rozpadu", value=self._decay_text(reposts.decay(found, time.time())), inline=False)
        return embed

    @staticmethod
    def _decay_text(decay: reposts.Decay) -> str:
        if decay.returned < reposts.MIN_RETURNS:
            return (
                f"za mało danych: {decay.returned} z {reposts.MIN_RETURNS} potrzebnych powrotów "
                f"(liczę linki starsze niż {reposts.WINDOW_DAYS} dni)"
            )
        text = (
            f"**{duration(decay.half_seconds)}**: po takim czasie wraca połowa linków, które w ogóle wracają\n"
            f"w {reposts.WINDOW_DAYS} dni wróciło {decay.returned} z {decay.links}"
        )
        if decay.after_two is not None:
            text += f"\npo dwóch okresach: {decay.after_two:.0%} powrotów, przy prawdziwym rozpadzie byłoby ok. 75%"
        return text
