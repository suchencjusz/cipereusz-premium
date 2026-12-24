"""Raport z ostatnich wiadomosci kanalu."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import datetime
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import words
from ..jobs import tracked
from ..report import build_embeds, pack_embeds, parse_report
from ..text import split_message

log = logging.getLogger(__name__)


class ReportError(Exception):
    """Raport nie wyszedl z powodu, ktory warto pokazac uzytkownikowi."""


class ReportMixin:
    def _register_report_commands(self) -> None:
        @self.bridge_command(name="raport", aliases=["report", "summary"])
        @commands.cooldown(1, 180, commands.BucketType.user)
        @bridge.bridge_option(
            "ilosc", int, required=False, default=200, min_value=10, max_value=500,
            description="ile ostatnich wiadomosci (10-500)",
        )
        async def raport(ctx: bridge.BridgeContext, ilosc: int = 200) -> None:
            """raport z kanalu (ilosc = ile wiadomosci, domyslnie 200)"""
            try:
                if ctx.guild is None:
                    raise ReportError("to dziala tylko na serwerze")
                await ctx.defer()
                messages = await self._make_report(ctx.channel, ilosc)
            except Exception as exc:
                # limit ma chronic tokeny, wiec nieudany raport go nie zuzywa
                ctx.command.reset_cooldown(ctx)
                if isinstance(exc, ReportError):
                    message = str(exc)
                else:
                    log.exception("raport nieudany")
                    message = f"raport sie nie udal ({type(exc).__name__}), mozesz sprobowac od razu"
                await ctx.respond(message)
                return

            await ctx.respond(**messages[0])
            for message in messages[1:]:
                await ctx.channel.send(**message)

    @tracked("pisze raport")
    async def _make_report(self, channel: Any, limit: int) -> list[dict[str, Any]]:
        """Pobiera historie kanalu i zwraca raport jako argumenty dla kolejnych send()."""
        limit = max(10, min(500, int(limit)))
        records: list[str] = []
        counts: Counter[str] = Counter()
        authors: dict[str, Any] = {}
        times: list[datetime] = []
        texts: list[str] = []
        try:
            async for msg in channel.history(limit=limit, oldest_first=False):
                if msg.author.bot:
                    continue
                content = self._normalize_message_content(msg)
                if not content:
                    continue
                ts = msg.created_at.strftime("%Y-%m-%d %H:%M")
                records.append(f"[{ts}] {msg.author.display_name}: {content}")
                texts.append(content)
                counts[msg.author.display_name] += 1
                authors[msg.author.display_name] = msg.author
                times.append(msg.created_at)
        except discord.Forbidden as exc:
            raise ReportError("nie mam uprawnien do czytania historii tego kanalu") from exc

        if not records:
            raise ReportError("brak wiadomosci do raportu")

        # history(oldest_first=False) daje od najnowszych
        records.reverse()
        report_text = await self.llm.generate_report("\n".join(records))
        report = parse_report(report_text)
        glued, parts = await asyncio.to_thread(words.superword, texts)
        if report is not None and channel.permissions_for(channel.guild.me).embed_links:
            embeds = build_embeds(
                report, channel_name=channel.name, counts=counts, authors=authors, first=min(times), last=max(times)
            )
            if glued:
                embeds.append(discord.Embed(
                    title="🔤 superwyraz", description=f"**{glued}**\n-# {' + '.join(parts)}", color=discord.Color.purple()
                ))
            return [{"embeds": group} for group in pack_embeds(embeds)]
        if glued:
            report_text += f"\n\nsuperwyraz: {glued} ({' + '.join(parts)})"

        # bez prawa do kart albo gdy model pomylil uklad: ten sam raport zwyklym tekstem
        log.warning("raport: ide zwyklym tekstem (uklad rozpoznany: %s)", report is not None)
        chunks = split_message(discord.utils.escape_mentions(report_text))
        if not chunks:
            raise ReportError("raport wyszedl pusty, pewnie za malo materialu")
        return [{"content": chunk} for chunk in chunks]
