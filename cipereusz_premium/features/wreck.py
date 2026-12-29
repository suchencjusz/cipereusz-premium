"""/masakra przerabia obrazki od reki, a /dziwadlo rysuje cos z niczego."""

from __future__ import annotations

import asyncio
import io
import logging
import random
import time
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import wreck
from ..jobs import tracked
from .common import _ARCHIVE_MAX_BYTES, _is_image_attachment

log = logging.getLogger(__name__)

# tyle ostatnich wiadomosci przeglada, gdy nikt nie wskazal obrazka
_LOOK_BACK = 50
# przycisk nie ma limitu komendy, wiec pilnuje sie sam: tyle sekund na kanal
_BUTTON_BREAK = 2
_WORD_MAX = 60
_NO_IMAGE = "nie widzę tu żadnego obrazka: dodaj załącznik, wskaż osobę albo odpowiedz na wiadomość z obrazkiem"
_UNREADABLE = "nie umiem otworzyć tego obrazka"


class WreckView(discord.ui.View):
    """Przycisk pod wynikiem. Obrazek bierze z wiadomosci, pod ktora jest, wiec dziala tez po restarcie bota."""

    def __init__(self, bot: Any, *, store: bool = False) -> None:
        # klikniecia odbiera jeden widok zarejestrowany przy starcie, wyslanych kopii nie trzeba pamietac
        super().__init__(timeout=None, store=store)
        self.bot = bot

    @discord.ui.button(label="dobij", emoji="🔨", style=discord.ButtonStyle.secondary, custom_id="masakra:dobij")
    async def again(self, _button: discord.ui.Button, interaction: discord.Interaction) -> None:
        await self.bot._wreck_again(interaction)


class WreckMixin:
    def _register_wreck_commands(self) -> None:
        @self.bridge_command(name="masakra")
        @bridge.bridge_option("efekt", str, required=False, default="", choices=list(wreck.EFFECTS), description="puste = losowy")
        @bridge.bridge_option("osoba", discord.User, required=False, default=None, description="masakruje awatar tej osoby")
        @bridge.bridge_option("obrazek", discord.Attachment, required=False, default=None, description="puste = ostatni obrazek z kanalu")
        @commands.cooldown(3, 15, commands.BucketType.user)
        async def masakra(
            ctx: bridge.BridgeContext, efekt: str = "", osoba: discord.User = None, obrazek: discord.Attachment = None
        ) -> None:
            """masakruje obrazek od reki: zalacznik, czyjs awatar albo ostatni z kanalu"""
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze", ephemeral=True)
                return
            await ctx.defer()
            data = await self._wreck_source(ctx, osoba, obrazek)
            await ctx.respond(**await self._wreck_reply(data, efekt))

        @self.message_command(name="Zmasakruj")
        @commands.cooldown(3, 15, commands.BucketType.user)
        async def zmasakruj(ctx: discord.ApplicationContext, message: discord.Message) -> None:
            await ctx.defer()
            await ctx.respond(**await self._wreck_reply(await self._first_image_bytes(message)))

        @self.bridge_command(name="dziwadlo")
        @bridge.bridge_option("slowo", str, required=False, default="", description="stwor z tego slowa, zawsze ten sam; puste = losowe dziwadlo")
        @commands.cooldown(3, 15, commands.BucketType.user)
        async def dziwadlo(ctx: bridge.BridgeContext, *, slowo: str = "") -> None:
            """rysuje stwora ze slowa albo losowe dziwadlo z niczego"""
            await ctx.defer()
            await ctx.respond(**await self._oddity_reply(slowo))

    async def _wreck_source(self, ctx: Any, person: Any, attachment: Any) -> bytes | None:
        """Wskazany obrazek, a gdy nikt nic nie wskazal, ostatni z kanalu."""
        if attachment is not None:
            usable = _is_image_attachment(attachment) and attachment.size <= _ARCHIVE_MAX_BYTES
            return await attachment.read() if usable else None
        if person is not None:
            return await person.display_avatar.with_size(1024).read()
        # tylko komenda z prefiksem ma wiadomosc, a w niej zalacznik albo odpowiedz na czyjs obrazek
        message = ctx.message
        if message is not None:
            replied = message.reference.resolved if message.reference is not None else None
            for source in (message, replied):
                if getattr(source, "attachments", None) or getattr(source, "embeds", None):
                    data = await self._first_image_bytes(source)
                    if data is not None:
                        return data
        try:
            async for past in ctx.channel.history(limit=_LOOK_BACK):
                # bez podgladu nie ma na co czekac, to stara wiadomosc
                if past.attachments or past.embeds:
                    data = await self._first_image_bytes(past)
                    if data is not None:
                        return data
        except discord.Forbidden:
            log.info("masakra: brak dostepu do historii kanalu %s", ctx.channel.id)
        return None

    @tracked("masakruje obrazek")
    async def _wreck_reply(self, data: bytes | None, effect: str = "", before: str = "") -> dict[str, Any]:
        """Wynik do wyslania; before to podpis obrazka, ktory jest dobijany."""
        if data is None:
            return {"content": _NO_IMAGE}
        # ten sam efekt dwa razy z rzedu malo zmienia
        names = [name for name in wreck.EFFECTS if not before.endswith(name)]
        effect = effect or random.choice(names)
        try:
            async with self._wreck_lock:
                picture = await asyncio.to_thread(wreck.wreck, data, effect, random.Random())
        except Exception:
            log.warning("masakra: nieudany efekt %s", effect, exc_info=True)
            return {"content": _UNREADABLE}
        text = f"{before} + {effect}" if before else effect
        return self._wreck_message(text if len(text) <= 300 else f"… + {effect}", picture)

    async def _oddity_reply(self, word: str) -> dict[str, Any]:
        word = " ".join(word.split())[:_WORD_MAX]
        async with self._wreck_lock:
            if not word and random.random() < 0.5:
                return self._wreck_message("sen", await asyncio.to_thread(wreck.dream, random.Random()))
            picture = await asyncio.to_thread(wreck.creature, word or str(random.random()))
        return self._wreck_message(f"stwór: {discord.utils.escape_markdown(word)}" if word else "stwór", picture)

    def _wreck_message(self, text: str, picture: bytes) -> dict[str, Any]:
        return {
            "content": text, "file": discord.File(io.BytesIO(picture), filename="masakra.jpg"),
            "view": WreckView(self), "allowed_mentions": discord.AllowedMentions.none(),
        }

    async def _wreck_again(self, interaction: discord.Interaction) -> None:
        now = time.monotonic()
        if now < self._wreck_next.get(interaction.channel_id, 0):
            await interaction.response.send_message("spokojnie, za chwilę", ephemeral=True)
            return
        self._wreck_next[interaction.channel_id] = now + _BUTTON_BREAK
        # z thinking odpowiedz jest nowa wiadomoscia, a poprzedni obrazek zostaje
        await interaction.response.defer(invisible=False)
        message = interaction.message
        await interaction.followup.send(
            **await self._wreck_reply(await self._first_image_bytes(message), before=message.content)
        )
