"""Zycie w kanalach: jedna wiadomosc z akwarium, ktora bot co 10 minut podmienia na nowsza."""

from __future__ import annotations

import asyncio
import io
import logging
import random
import time
from typing import Any

import discord
from discord.ext import bridge, tasks

from .. import life

log = logging.getLogger(__name__)

_NEEDED = {
    "view_channel": "wyświetlanie kanału", "send_messages": "wysyłanie wiadomości",
    "embed_links": "wyświetlanie linków", "attach_files": "załączanie plików",
    "read_message_history": "czytanie historii",
}


class LifeMixin:
    def _register_life_commands(self) -> None:
        @self.bridge_command(name="zycie")
        @bridge.bridge_option("kanal", discord.TextChannel, required=False, default=None, description="osobny kanal na akwarium")
        @bridge.bridge_option("wylacz", bool, required=False, default=False, description="zatrzymaj i skasuj wiadomosc")
        async def zycie(ctx: bridge.BridgeContext, kanal: discord.TextChannel = None, wylacz: bool = False) -> None:
            """(admin) organizmy jedzace wiadomosci: ustawia kanal, na ktorym zyja, albo wylacza"""
            if ctx.author.id != self.config.admin_user_id or ctx.guild is None:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            await ctx.defer(ephemeral=True)
            await ctx.respond(await self._set_life(ctx.guild, kanal, wylacz), ephemeral=True)

    # --- ustawianie ------------------------------------------------------------

    async def _set_life(self, guild: discord.Guild, channel: Any = None, off: bool = False) -> str:
        """Cala komenda bez discordowej otoczki, zeby dalo sie ja podpiac pod inna grupe."""
        async with self._life_lock:
            world = await self._active_world(guild.id)
            if off:
                if world is None:
                    return "życie w kanałach jest już wyłączone"
                await self._remove_life_message(guild, world)
                await self._stop_life(guild.id)
                return "wyłączone, wiadomość skasowana. organizmy są zamrożone i ożyją po ponownym ustawieniu kanału"
            if channel is None:
                if world is None:
                    return "życie w kanałach jest wyłączone. włączysz je, podając kanał: /zycie kanal"
                return f"organizmy żyją na <#{world.channel_id}>. inny kanał: /zycie kanal, koniec: /zycie wylacz"
            mine = channel.permissions_for(guild.me)
            missing = [name for permission, name in _NEEDED.items() if not getattr(mine, permission)]
            if missing:
                return f"nie mam na <#{channel.id}> uprawnień: {', '.join(missing)}"

            saved = world or await self._saved_world(guild.id) or await self._new_world(guild.id)
            old = (saved.channel_id, saved.message_id)
            message = await channel.send(**await self._life_reply(saved, False))
            if world is not None:
                await self._remove_life_message(guild, world)
            log.info("zycie: gildia=%s kanal %s -> %s", guild.id, old[0], channel.id)
            saved.channel_id, saved.message_id = channel.id, message.id
            self._worlds[guild.id] = saved
            await self._save_world(guild.id, saved)
        return f"gotowe, organizmy żyją na <#{channel.id}>. najlepiej, żeby nikt inny tam nie pisał"

    async def _new_world(self, guild_id: int) -> life.World:
        now = time.time()
        norm = 0.0
        if self.archive.is_open:
            days = 14
            windows = await self.archive.windows(guild_id, 86400, now - days * 86400, now)
            norm = sum(sum(channels.values()) for channels in windows.values()) / days * life.PAIRS_PER_MESSAGE
        # bez archiwum przyjmuje 200 wiadomosci dziennie, a potem i tak sie dostroi
        world = life.World(0, 0, now, now, norm or 200 * life.PAIRS_PER_MESSAGE)
        world.tick(now, random.Random())
        return world

    async def _remove_life_message(self, guild: discord.Guild, world: life.World) -> None:
        try:
            channel = await self._life_channel(guild, world)
            await (await channel.fetch_message(world.message_id)).delete()
        except discord.HTTPException:
            log.info("zycie: nie udalo sie skasowac starej wiadomosci (gildia=%s)", guild.id, exc_info=True)

    async def _stop_life(self, guild_id: int) -> None:
        world = self._worlds.pop(guild_id)
        world.channel_id = world.message_id = 0
        await self._save_world(guild_id, world)

    # --- zapis -----------------------------------------------------------------

    async def _saved_world(self, guild_id: int) -> life.World | None:
        saved = await self.memory.get_setting(f"zycie:{guild_id}")
        return life.World.load(saved) if saved else None

    async def _save_world(self, guild_id: int, world: life.World) -> None:
        await self.memory.set_setting(f"zycie:{guild_id}", world.dump())

    async def _active_world(self, guild_id: int) -> life.World | None:
        """Swiat, ktory ma kanal; po starcie bota wczytywany z bazy."""
        if guild_id not in self._worlds:
            world = await self._saved_world(guild_id)
            if world is None or not world.channel_id:
                return None
            self._worlds[guild_id] = world
        return self._worlds[guild_id]

    # --- przebieg --------------------------------------------------------------

    def _feed_life(self, message: discord.Message) -> None:
        world = self._worlds.get(message.guild.id)
        if world is not None and not message.content.startswith(self.command_prefix):
            world.feed(message.channel.id, message.author.id, message.content, time.time())

    async def _life_channel(self, guild: discord.Guild, world: life.World) -> Any:
        return guild.get_channel(world.channel_id) or await self.fetch_channel(world.channel_id)

    @staticmethod
    async def _life_reply(world: life.World, fight: bool) -> dict[str, Any]:
        image = await asyncio.to_thread(life.render, world)
        embed = discord.Embed(
            title=f"🧫 życie w kanałach, dzień {world.ticks // life.TICKS_PER_DAY + 1}",
            description=world.describe(fight),
            color=discord.Color.dark_teal(),
        )
        if world.organisms:
            embed.add_field(name="najliczniejsze gatunki", value=world.describe_species()[:1024], inline=False)
        if world.events:
            embed.add_field(name="co się działo", value="\n".join(
                f"<t:{int(at)}:R> {text}" for at, text in reversed(world.events)
            )[:1024], inline=False)
        embed.set_image(url="attachment://zycie.png")
        embed.set_footer(text=(
            "jedzą pary liter z waszych wiadomości, każdy tylko te cztery ze swojego kodu. najedzony się dzieli, a dziecko czasem mutuje. "
            "cyfry w kodzie to rozmiar, zęby, ostrożność i zmienność. odświeża się co 10 minut"
        ))
        return {"embed": embed, "file": discord.File(io.BytesIO(image), filename="zycie.png")}

    async def _life_step(self, guild: discord.Guild) -> None:
        """Jedna tura i podmiana wiadomosci; skasowana wiadomosc wraca, a skasowany kanal wylacza zycie."""
        async with self._life_lock:
            world = await self._active_world(guild.id)
            # po restarcie petla rusza od razu, a tura ma trwac 10 minut
            if world is None or time.time() - world.ticked < 0.9 * life.TICK:
                return
            fight = world.tick(time.time(), random.Random())
            await self._save_world(guild.id, world)
            try:
                channel = await self._life_channel(guild, world)
            except discord.NotFound:
                log.info("zycie: gildia=%s kanal skasowany, wylaczam", guild.id)
                await self._stop_life(guild.id)
                return
            reply = await self._life_reply(world, fight)
            try:
                message = await channel.fetch_message(world.message_id)
            except discord.NotFound:
                world.message_id = (await channel.send(**reply)).id
                await self._save_world(guild.id, world)
                return
            # bez attachments=[] kazda podmiana dokladalaby kolejny obrazek
            await message.edit(**reply, attachments=[])

    @tasks.loop(seconds=life.TICK)
    async def life_watchdog(self) -> None:
        for guild in self.guilds:
            try:
                await self._life_step(guild)
            except Exception:
                log.exception("zycie: tura nieudana (gildia=%s)", guild.id)

    @life_watchdog.before_loop
    async def _before_life_watchdog(self) -> None:
        await self.wait_until_ready()
