"""Sejsmograf: wstrzasy czatu obok prawdziwych trzesien ziemi."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from datetime import datetime, timedelta
from typing import Any

import discord
from discord.ext import bridge, commands, tasks

from .. import seismo
from ..tools import _fetch_url
from .common import _get_local_tz, _now, _now_local

log = logging.getLogger(__name__)

# lista trzesien z roku to ponad megabajt, wiec nie przy kazdym /sejsmograf
_QUAKES_TTL = 1800
_TOO_LITTLE = (
    f"za mało historii: potrzebuję co najmniej {seismo.MIN_DAYS} dni archiwum, w których coś się działo. "
    "starsze wiadomości dociąga admin przez /admin pobierz"
)


class SeismoMixin:
    def _register_seismo_commands(self) -> None:
        @self.bridge_command(name="sejsmograf")
        @commands.cooldown(1, 30, commands.BucketType.guild)
        async def sejsmograf(ctx: bridge.BridgeContext) -> None:
            """wstrzasy czatu i Ziemi z ostatniej doby, i czy maja ze soba cos wspolnego"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._seismo_reply(ctx.guild.id))

    async def _seismo_study(self, guild_id: int) -> seismo.Study | None:
        """Normy i skala z ostatniego roku archiwum, liczone raz dziennie."""
        today = f"{_now_local():%Y-%m-%d}"
        day, result = self._seismo.get(guild_id, ("", None))
        if day == today:
            return result
        _, first, _ = await self.archive.summary(guild_id)
        if first is None:
            return None
        end = int(time.time() // seismo.SLOT)
        # okno z pierwsza wiadomoscia jest niepelne
        start = max(int(first // seismo.SLOT) + 1, end - seismo.HISTORY_DAYS * seismo.SLOTS_PER_DAY)
        windows = await self.archive.windows(guild_id, seismo.SLOT, start * seismo.SLOT, end * seismo.SLOT)
        result = await asyncio.to_thread(seismo.study, windows, start, end, _get_local_tz())
        if result is not None:
            self._seismo[guild_id] = (today, result)
        return result

    async def _seismo_tremors(self, guild_id: int, result: seismo.Study, slots: int) -> list[seismo.Tremor]:
        """Wstrzasy z tylu ostatnich pelnych okien."""
        end = int(time.time() // seismo.SLOT)
        return result.tremors(await self.archive.windows(
            guild_id, seismo.SLOT, (end - slots) * seismo.SLOT, end * seismo.SLOT
        ))

    async def _earthquakes(self) -> list[seismo.Quake] | None:
        """Trzesienia od 4,5 z ostatniego roku; None, gdy USGS nie odpowiada."""
        fetched, quakes = self._quakes
        if time.monotonic() - fetched < _QUAKES_TTL:
            return quakes
        url = seismo.USGS_URL.format(start=_now() - timedelta(days=seismo.HISTORY_DAYS + 1))
        try:
            quakes = seismo.parse_quakes(await asyncio.to_thread(_fetch_url, url, 30))
        except Exception:
            log.warning("sejsmograf: usgs nie odpowiada", exc_info=True)
            return None
        self._quakes = (time.monotonic(), quakes)
        return quakes

    async def _seismo_reply(self, guild_id: int) -> dict[str, Any]:
        result = await self._seismo_study(guild_id)
        if result is None:
            return {"content": _TOO_LITTLE}
        end = int(time.time() // seismo.SLOT)
        tremors = await self._seismo_tremors(guild_id, result, seismo.SLOTS_PER_DAY)
        quakes = await self._earthquakes()
        recent = self._recent_quakes(quakes, end)
        if quakes is None:
            earth = link = "USGS nie odpowiada, spróbuj później"
        else:
            link = seismo.describe_coupling(await asyncio.to_thread(seismo.coupling, result, quakes))
            earth = "spokój"
            if recent:
                top = max(recent, key=lambda quake: quake.magnitude)
                earth = f"trzęsień od 4,5: {len(recent)}, najsilniejsze **{seismo.number(top.magnitude)}** <t:{int(top.at)}:t>, {top.place}"
        chat = "spokój, ani jednego wstrząsu"
        if tremors:
            strongest = max(tremors, key=lambda tremor: tremor.magnitude)
            chat = f"wstrząsów: {len(tremors)}, najsilniejszy {self._tremor_text(strongest)}"
        image = await asyncio.to_thread(seismo.render, tremors, recent, end, _get_local_tz())
        embed = discord.Embed(title="🌋 sejsmograf serwera", description=seismo.EXPLANATION, color=discord.Color.dark_teal())
        for name, value in (
            ("czat, ostatnia doba", chat),
            ("Ziemia, ostatnia doba", earth),
            ("małe i duże wstrząsy", seismo.describe_b(result.b)),
            ("po wybuchu", seismo.describe_decay(result.decay)),
            ("czy to przez Ziemię?", link),
        ):
            embed.add_field(name=name, value=value[:1024], inline=False)
        embed.set_image(url="attachment://sejsmograf.png")
        embed.set_footer(text=f"skala z {result.days} dni archiwum: 5 zdarza się średnio raz na miesiąc")
        return {"embed": embed, "file": discord.File(io.BytesIO(image), filename="sejsmograf.png")}

    @staticmethod
    def _recent_quakes(quakes: list[seismo.Quake] | None, end: int) -> list[seismo.Quake] | None:
        """Trzesienia z doby przed oknem end."""
        return None if quakes is None else [
            quake for quake in quakes if (end - seismo.SLOTS_PER_DAY) * seismo.SLOT <= quake.at < end * seismo.SLOT
        ]

    async def _seismo_facts(self, guild_id: int, channel: Any) -> str:
        """To samo co /sejsmograf, ale zwyklym tekstem dla modelu."""
        result = await self._seismo_study(guild_id)
        if result is None:
            return _TOO_LITTLE
        end = int(time.time() // seismo.SLOT)

        def clock(at: float) -> str:
            return f"{datetime.fromtimestamp(at, _get_local_tz()):%H:%M}"

        def describe(tremor: seismo.Tremor) -> str:
            source = channel.guild.get_channel_or_thread(tremor.channel_id) or channel
            visible = self._can_show_from(tremor.channel_id, channel)
            return (
                f"magnituda {seismo.number(tremor.magnitude)} o {clock(tremor.at)}, "
                f"epicentrum {f'#{source.name}' if visible else 'kanał prywatny'}, "
                f"wiadomości w 10 minut: {tremor.messages}, norma o tej porze: {seismo.number(tremor.norm)}"
            )

        tremors = await self._seismo_tremors(guild_id, result, seismo.SLOTS_PER_DAY)
        strongest = sorted(tremors, key=lambda tremor: tremor.magnitude, reverse=True)[:3]
        lines = [
            "wstrząs = nagle dużo więcej wiadomości niż zwykle o tej godzinie, magnituda 5 zdarza się raz na miesiąc",
            f"wstrząsy czatu z ostatniej doby: {len(tremors)}",
            *(f"- {describe(tremor)}" for tremor in strongest),
        ]
        recent = self._recent_quakes(await self._earthquakes(), end)
        if recent is None:
            lines.append("Ziemia: USGS nie odpowiada")
        else:
            lines.append(f"Ziemia z ostatniej doby, trzęsień od 4,5: {len(recent)}")
            if recent:
                top = max(recent, key=lambda quake: quake.magnitude)
                lines.append(f"- najsilniejsze {seismo.number(top.magnitude)} o {clock(top.at)}, {top.place}")
        lines.append("wykres jest pod komendą /sejsmograf")
        return "\n".join(lines)

    @staticmethod
    def _tremor_text(tremor: seismo.Tremor) -> str:
        # wzmianka zamiast nazwy: kto nie widzi kanalu, nie zobaczy tez, jak sie nazywa
        return (
            f"**{seismo.number(tremor.magnitude)}** <t:{tremor.at}:t>, epicentrum <#{tremor.channel_id}>, "
            f"wiadomości w 10 minut: {tremor.messages}, norma o tej porze: {seismo.number(tremor.norm)}"
        )

    async def _seismo_alarm(self, guild: discord.Guild) -> bool:
        """Wyjatkowy wstrzas oglasza na czacie, kilka razy w roku."""
        key = f"sejsmograf:{guild.id}"
        if time.time() - float(await self.memory.get_setting(key) or 0) < seismo.ALARM_GAP_DAYS * 86400:
            return False
        result = await self._seismo_study(guild.id)
        if result is None:
            return False
        # dwa okna, bo petla moze sie spoznic i jedno przeskoczyc
        tremors = await self._seismo_tremors(guild.id, result, 2)
        big = max(tremors, key=lambda tremor: tremor.magnitude, default=None)
        if big is None or big.magnitude < result.alarm:
            return False
        channel = self.get_channel(self.config.random_channel_id) if self.config.random_channel_id else None
        channel = channel or self.get_channel(self._last_channel.get(guild.id, 0)) or self._pick_text_channel(guild)
        if channel is None:
            return False
        await self.memory.set_setting(key, str(time.time()))
        await channel.send(
            "🌋 **trzęsienie czatu!** nagle piszecie dużo więcej niż zwykle o tej porze.\n"
            f"magnituda {self._tremor_text(big)}\n"
            "magnituda to siła wstrząsu (5 zdarza się tu średnio raz na miesiąc, taki jak ten kilka razy w roku), epicentrum to kanał, "
            "na którym pisano najwięcej. wykres i reszta: /sejsmograf"
        )
        log.info("sejsmograf: gildia=%s alarm %.1f", guild.id, big.magnitude)
        return True

    @tasks.loop(minutes=10)
    async def seismo_watchdog(self) -> None:
        for guild in self.guilds:
            try:
                await self._seismo_alarm(guild)
            except Exception:
                log.exception("sejsmograf: pomiar nieudany (gildia=%s)", guild.id)

    @seismo_watchdog.before_loop
    async def _before_seismo_watchdog(self) -> None:
        await self.wait_until_ready()
