"""Dziennik glosowego: zapis obecnosci, komenda /glosowy i to samo dla modelu w rozmowie."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import discord
from discord.ext import bridge, commands, tasks

from .. import voicelog, voicelog_html
from ..voicelog import Presence, Stats, Visit, duration
from .common import ToolContext, _get_local_tz, _now_local

log = logging.getLogger(__name__)

_OFF = "dziennik głosowego jest wyłączony (VOICE_LOG_ENABLED=0)"
_EMPTY = "nic nie mam z głosowego za ten czas, zapisuję dopiero od włączenia dziennika"
_TOP_PEOPLE, _TOP_PAIRS = 10, 5
FILES = ("html", "csv")


@dataclass(slots=True)
class _Report:
    visits: list[Visit]
    stats: Stats
    since: float
    # kanal -> nicki siedzacych teraz
    now: dict[str, list[str]]


class VoiceLogMixin:
    def _register_voicelog_commands(self) -> None:
        @self.bridge_command(name="glosowy")
        @bridge.bridge_option("dni", int, required=False, default=30, description="ile ostatnich dni, 0 = wszystko")
        @bridge.bridge_option("osoba", discord.User, required=False, default=None, description="statystyki jednej osoby")
        @bridge.bridge_option("plik", str, required=False, default="", choices=list(FILES), description="html = wykresy, csv = surowe dane")
        @commands.cooldown(3, 15, commands.BucketType.user)
        async def glosowy(ctx: bridge.BridgeContext, dni: int = 30, osoba: discord.User = None, plik: str = "") -> None:
            """kto ile siedzi na glosowym, kto z kim i rekordy; takze plik html albo csv"""
            if ctx.guild is None or not self.voicelog.is_open:
                await ctx.respond("to dziala tylko na serwerze" if ctx.guild is None else _OFF, ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._voicelog_reply(ctx.guild, ctx.channel, dni, osoba, plik))

    # --- zapis ---------------------------------------------------------------------

    async def on_disconnect(self) -> None:
        # bez polaczenia lista obecnych stoi w miejscu i dopisywalaby czas tym, ktorzy wyszli
        self._voicelog_online = False

    async def on_resumed(self) -> None:
        self._voicelog_online = True

    async def _voice_presence(self, guild: discord.Guild) -> list[Presence]:
        found = []
        for channel in [*guild.voice_channels, *guild.stage_channels]:
            public = channel.permissions_for(guild.default_role).view_channel
            for user_id in list(channel.voice_states):
                member = guild.get_member(user_id)
                if member is None:
                    try:
                        member = await guild.fetch_member(user_id)
                    except discord.HTTPException:
                        log.warning("dziennik glosowego: nie znam osoby %s, sprobuje za minute", user_id)
                        continue
                    # zapamietany do wyjscia z kanalu, inaczej pytalibysmy o niego discorda co minute
                    guild._add_member(member)
                if not member.bot:
                    found.append(Presence(
                        user_id, member.display_name, channel.id, channel.name, channel == guild.afk_channel, public
                    ))
        return found

    async def _log_voice(self, guild: discord.Guild) -> None:
        """Zapisuje, kto teraz siedzi. Blad nie moze zatrzymac reszty bota."""
        if not self.voicelog.is_open or not self._voicelog_online or guild.unavailable:
            return
        try:
            # po kolei, zeby starszy odczyt obecnych nie nadpisal nowszego
            async with self._voicelog_lock:
                await self.voicelog.sync(guild.id, await self._voice_presence(guild), time.time())
        except Exception:
            log.exception("dziennik glosowego: zapis nieudany (gildia=%s)", guild.id)

    @tasks.loop(seconds=60)
    async def voicelog_watchdog(self) -> None:
        for guild in self.guilds:
            await self._log_voice(guild)

    @voicelog_watchdog.before_loop
    async def _before_voicelog_watchdog(self) -> None:
        await self.wait_until_ready()

    # --- odczyt --------------------------------------------------------------------

    async def _voicelog_report(self, guild: discord.Guild, channel: Any, days: int) -> _Report | None:
        """Tylko kanaly, ktore widza wszyscy czytajacy odpowiedz; None, gdy nic nie ma."""
        await self._log_voice(guild)
        since = 0.0
        if days > 0:
            midnight = _now_local().replace(hour=0, minute=0, second=0, microsecond=0)
            since = (midnight - timedelta(days=min(days, 36500) - 1)).timestamp()
        visits = voicelog.clip(await self.voicelog.visits(guild.id, since), since)
        # skasowanego kanalu nie da sie sprawdzic, wiec liczy sie, czy za zycia byl dla wszystkich
        visible = {
            visit.channel_id: self._can_show_from(visit.channel_id, channel)
            if guild.get_channel(visit.channel_id) is not None else visit.public
            for visit in visits
        }
        visits = [visit for visit in visits if visible[visit.channel_id]]
        stats = await asyncio.to_thread(voicelog.measure, visits, _get_local_tz())
        if not stats.people:
            return None
        now: dict[str, list[str]] = {}
        for visit in visits:
            if visit.active and time.time() - visit.end < voicelog.RESTART_GAP:
                now.setdefault(visit.channel, []).append(visit.name)
        return _Report(visits, stats, visits[0].start, now)

    @staticmethod
    async def _voicelog_file(guild: discord.Guild, report: _Report, kind: str) -> tuple[bytes, str] | str:
        """Plik z nazwa albo powod, dla ktorego go nie ma."""
        tz = _get_local_tz()
        if kind == "csv":
            data = await asyncio.to_thread(voicelog.to_csv, report.visits, tz, report.stats.names)
        else:
            data = await asyncio.to_thread(
                voicelog_html.render, guild.name, report.stats, report.since, time.time(), tz
            )
        if len(data) > guild.filesize_limit:
            return f"plik ma {len(data) / 1024 / 1024:.0f} MB i discord go nie przyjmie, podaj mniej dni"
        return data, f"glosowy-{_now_local():%Y-%m-%d}.{kind}"

    async def _voicelog_reply(
        self, guild: discord.Guild, channel: Any, days: int, person: Any = None, kind: str = ""
    ) -> dict[str, Any]:
        report = await self._voicelog_report(guild, channel, days)
        if report is None:
            return {"content": _EMPTY}
        if person is not None and person.id not in report.stats.people:
            return {"content": f"{discord.utils.escape_markdown(person.display_name)} nie siedzi na głosowym, przynajmniej w tym czasie"}
        reply: dict[str, Any] = {}
        if kind:
            made = await self._voicelog_file(guild, report, kind)
            if isinstance(made, str):
                return {"content": made}
            reply["file"] = discord.File(io.BytesIO(made[0]), filename=made[1])
        embed = discord.Embed(title="🎙️ głosowy", color=discord.Color.dark_teal())
        for name, lines in self._voicelog_facts(report, person.id if person is not None else None):
            embed.add_field(name=name, value=discord.utils.escape_markdown("\n".join(lines))[:1024], inline=False)
        since = datetime.fromtimestamp(report.since, _get_local_tz())
        note = ". w pliku są wszyscy" if kind and person is not None else ""
        embed.set_footer(text=f"od {since:%d.%m.%Y}, bez kanału afk, tylko kanały widoczne dla wszystkich tutaj{note}")
        return {**reply, "embed": embed}

    @staticmethod
    def _voicelog_facts(report: _Report, person: int | None) -> list[tuple[str, list[str]]]:
        """Naglowek i linie pod nim, te same dla komendy i dla modelu."""
        stats, names = report.stats, report.stats.names

        def when(at: float) -> str:
            return f"{datetime.fromtimestamp(at, _get_local_tz()):%d.%m.%Y %H:%M}"

        if person is not None:
            total = stats.people[person]
            place = 1 + sum(seconds > total for seconds in stats.people.values())
            own = [sitting for sitting in stats.sittings if sitting.user_id == person]
            longest = max(own, key=lambda sitting: sitting.seconds)
            company = stats.company(person).most_common(_TOP_PAIRS)
            return [
                (names[person], [
                    f"razem: {duration(total)}, miejsce {place} z {len(stats.people)}",
                    f"posiedzenia: {len(own)}, najdłuższe {duration(longest.seconds)} ({when(longest.start)})",
                    f"samotnie: {stats.alone[person] / total:.0%} czasu",
                ]),
                ("najwięcej z", [f"{names[other]}: {duration(seconds)}" for other, seconds in company] or ["z nikim"]),
            ]

        facts = [("kto ile siedzi", [
            f"{place}. {names[user_id]}: {duration(seconds)}"
            for place, (user_id, seconds) in enumerate(stats.people.most_common(_TOP_PEOPLE), 1)
        ])]
        if stats.pairs:
            facts.append(("kto z kim", [
                f"{names[a]} + {names[b]}: {duration(seconds)}" for (a, b), seconds in stats.pairs.most_common(_TOP_PAIRS)
            ]))
        records = []
        if (sitting := stats.longest_sitting) is not None:
            records.append(f"najdłużej bez przerwy: {names[sitting.user_id]}, {duration(sitting.seconds)} ({when(sitting.start)})")
        if (gathering := stats.longest_gathering) is not None:
            records.append(f"najdłuższa posiadówka 3+ osób: {duration(gathering.seconds)} ({when(gathering.start)})")
        if (gathering := stats.biggest_gathering) is not None:
            records.append(f"najwięcej osób naraz: {gathering.peak} ({when(gathering.start)})")
        facts.append(("rekordy", records))
        if report.now:
            facts.append(("teraz siedzą", [f"{place}: {', '.join(people)}" for place, people in report.now.items()]))
        return facts

    async def _voicelog_answer(self, context: ToolContext, person: str, days: int, kind: str) -> str:
        """To samo co /glosowy, ale zwyklym tekstem dla modelu; plik dokleja sie do odpowiedzi."""
        guild = context.channel.guild
        report = await self._voicelog_report(guild, context.channel, days)
        if report is None:
            return _EMPTY
        chosen = None
        if person.strip():
            found = await self._find_authors(report.stats.names, person)
            if len(found) != 1:
                names = ", ".join(report.stats.names[user_id] for user_id in found)
                return f"która osoba: {names}" if found else f"{person} nie siedzi na głosowym, przynajmniej w tym czasie"
            chosen = next(iter(found))
        lines = [f"od {datetime.fromtimestamp(report.since, _get_local_tz()):%d.%m.%Y}, tylko kanały widoczne dla wszystkich tutaj"]
        lines += [f"{name}: {'; '.join(facts)}" for name, facts in self._voicelog_facts(report, chosen)]
        if kind in FILES:
            made = await self._voicelog_file(guild, report, kind)
            if isinstance(made, str):
                lines.append(made)
            else:
                context.meme, context.meme_picture_id = made, 0
                lines.append(f"ok, plik {kind} doklei się sam")
        return "\n".join(lines)
