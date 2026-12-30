"""Stan bota: lista komend, zadania w tle, modele, tryb i kopia zapasowa."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import shutil
import tempfile
import time
import zipfile
from pathlib import Path

import discord
from discord.ext import bridge, tasks

from ..persona import (
    MODES,
    NIGHT_END_HOUR,
    NIGHT_START_HOUR,
    TIMEZONE,
    force_mode,
    forced_mode,
    get_persona_status,
    is_xmas,
)
from ..text import truncate_words
from .common import _now, _now_local

log = logging.getLogger(__name__)

_HELP_GROUPS = (
    ("rozmowa i pamięć", ("pomoc", "pamiec", "tryb", "charakter", "raport", "radio", "sponsor")),
    ("słowa i osoby", ("kod", "slownik", "epidemia", "symbioza", "wzor", "cmentarz", "gramatyka")),
    ("archiwum", ("duch", "rytm", "cisza", "detonator", "nauka", "sejsmograf", "kosmos", "sobowtor", "bylo", "wedrowki", "szukaj", "rownolegly")),
    ("stan bota", ("api",)),
    ("głosowy", ("sad", "glosowy", "echo", "dolacz", "wyjdz")),
    ("obrazki", ("masakra", "dziwadlo", "anomalia", "ewolucja", "jezyk")),
)
_HELP_ABOUT = (
    "cipereusz premium, dla znajomych cipek: bot, który siedzi na serwerze jak jeszcze jeden kumpel, "
    "tylko bardziej chamski. Gada przez model językowy, w dzień i w nocy ma inny charakter (/tryb), "
    "pamięta ludzi i wyciąga z historii czatu statystyki, wykresy i głupoty."
)
_HELP_ABILITIES = (
    ("bez komend: oznacz mnie albo odpowiedz na moją wiadomość", (
        "• pogadam, a jak wrzucisz obrazek, to go obejrzę",
        "• zrobię mema: „zrób z tego mema”",
        "• przypomnę: „za godzinę napisz mi, że obiad”",
        "• policzę: „kto tu najwięcej pisze”, „kto przesiaduje na głosowym”",
        "• znajdę dawną rozmowę: „kiedy kłóciliśmy się o pizzę?”",
        "• sprawdzę w internecie, na Wikipedii, pogodę, krypto i filmy",
    )),
    ("co robię sam z siebie", (
        "• czasem się wtrącam, zaczepiam i wrzucam memy, zwłaszcza gdy jest cicho",
        "• zapisuję wiadomości, obrazki i to, kto kiedy siedzi na głosowym (bez nagrywania); z tego są komendy niżej",
        "• jak admin ustawi kanał, hoduję tam organizmy, które jedzą wasze wiadomości",
        "• uczę się, kto jest kim: /pamiec pokazuje, co wiem o tobie, a skasować to może admin",
    )),
)
_NIGHT_TEST = "Napisz po polsku trzy krótkie, śmieszne zdania o kebabie o czwartej nad ranem."


class StatusMixin:
    def _register_status_commands(self) -> None:
        @self.bridge_command(name="pomoc", aliases=["komendy", "help"])
        async def pomoc(ctx: bridge.BridgeContext) -> None:
            """czym jest ten bot, co umie i lista komend"""
            embed = discord.Embed(title="cipereusz premium", description=_HELP_ABOUT, color=discord.Color.dark_teal())
            for title, lines in _HELP_ABILITIES:
                embed.add_field(name=title, value="\n".join(lines), inline=False)
            for group, names in _HELP_GROUPS:
                lines = []
                for name in names:
                    command = self.get_command(name)
                    about = (command.help or "") if command is not None else ""
                    lines.append(f"**/{name}** {about}".strip())
                embed.add_field(name=group, value="\n".join(lines)[:1024], inline=False)
            embed.add_field(
                name="tylko dla admina bota",
                value=f"**/admin** {', '.join(command.name for command in self._admin_commands())}"[:1024],
                inline=False,
            )
            embed.set_footer(text="dziala tez z prefiksem !")
            await ctx.respond(embed=embed)

        @self.admin_command(name="status")
        async def status(ctx: bridge.BridgeContext) -> None:
            """co bot robi teraz w tle, co ma w planie i w kolejkach; widzisz to tylko ty"""
            if await self._needs_slash(ctx, "admin status"):
                return
            await ctx.defer(ephemeral=True)
            await ctx.respond(embed=await self._status_embed(ctx.guild), ephemeral=True)

        @self.admin_command(name="mysli")
        @bridge.bridge_option("numer", int, required=False, default=1, description="1 = ostatnia, 2 = przedostatnia...")
        async def mysli(ctx: bridge.BridgeContext, numer: int = 1) -> None:
            """co nocny model kminil, zanim odpowiedzial; widzisz to tylko ty"""
            if await self._needs_slash(ctx, "admin mysli"):
                return
            night = self.llm.night
            if night is None or not night.think:
                await ctx.respond("model odpowiada bez myślenia; włącz NIGHT_THINK=low w .env", ephemeral=True)
                return
            if not 1 <= numer <= len(night.thoughts):
                await ctx.respond(f"zapisanych myśli od startu: {len(night.thoughts)}", ephemeral=True)
                return
            thought = night.thoughts[-numer]
            embed = discord.Embed(
                title=f"🧠 {thought.at:%d.%m %H:%M}, {self._seconds(thought.seconds)}",
                description=thought.text[:3500],
                color=discord.Color.dark_teal(),
            )
            embed.set_footer(text=f"zadanie: {thought.task}")
            full = f"ZADANIE: {thought.task}\n\nMYŚLI:\n{thought.text}\n\nODPOWIEDŹ:\n{thought.answer}\n"
            file = discord.File(io.BytesIO(full.encode()), filename="mysli.txt")
            await ctx.respond(embed=embed, file=file, ephemeral=True)

        @self.bridge_command(name="api", aliases=["apiinfo", "requests"])
        async def api(ctx: bridge.BridgeContext) -> None:
            """stan modeli i ile zapytan poszlo od startu"""
            stats = self.llm.stats
            await ctx.defer()
            spending = await self.llm.openrouter_spending()
            status = "**modele, w kolejności pytania**\n" + "\n".join(self.llm.model_status())
            if spending:
                status += f"\n\n**openrouter:** {spending}"
            embed = discord.Embed(title="api", description=status[:4000], color=discord.Color.dark_teal())
            embed.add_field(name="chat", value=str(stats.chat_requests), inline=True)
            embed.add_field(name="vision", value=str(stats.vision_requests), inline=True)
            embed.add_field(name="memory", value=str(stats.memory_requests), inline=True)
            embed.add_field(name="stt", value=str(stats.stt_requests), inline=True)
            embed.add_field(name="tts", value=str(stats.tts_requests), inline=True)
            embed.add_field(name="tool", value=str(stats.tool_calls), inline=True)
            embed.add_field(name="fail", value=str(stats.failures), inline=True)
            embed.add_field(name="platne", value=str(stats.paid_requests), inline=True)
            embed.add_field(name="tokens", value=str(stats.total_tokens), inline=True)
            embed.add_field(name="prompt", value=str(stats.prompt_tokens), inline=True)
            embed.add_field(name="completion", value=str(stats.completion_tokens), inline=True)
            embed.add_field(name="total time", value=f"{stats.total_time:.3f}s", inline=True)
            embed.add_field(name="queue", value=f"{stats.queue_time:.3f}s", inline=True)

            await ctx.respond(embed=embed)

        @self.bridge_command(name="tryb", aliases=["persona", "mode"])
        async def tryb(ctx: bridge.BridgeContext) -> None:
            """pokazuje, jaki charakter bot ma teraz i kiedy go zmienia"""
            await ctx.respond(embed=self._mode_embed())

        @self.admin_command(name="tryb", aliases=["persona", "mode"])
        @bridge.bridge_option("nowy", str, choices=list(MODES), description="auto = harmonogram")
        async def ustaw_tryb(ctx: bridge.BridgeContext, nowy: str) -> None:
            """ustawia tryb: day, night, santa albo auto"""
            if nowy == "santa" and not is_xmas():
                await ctx.respond("mikołaj wraca dopiero na święta", ephemeral=True)
                return
            force_mode(nowy)
            await self.memory.set_setting("mode", nowy)
            await ctx.respond(embed=self._mode_embed())

        @self.admin_command(name="noc")
        async def noc(ctx: bridge.BridgeContext) -> None:
            """stan nocnego serwera i probne zapytanie z pomiarem predkosci"""
            night = self.llm.night
            if night is None:
                await ctx.respond("nocny serwer wyłączony: ustaw NIGHT_LLM_URL i NIGHT_LLM_MODEL", ephemeral=True)
                return
            await ctx.defer(ephemeral=True)
            if not await night.ping():
                night.wake()
                await ctx.respond(f"{night.status()}\n`{night.url}` {night.last_reason}", ephemeral=True)
                return
            started = time.monotonic()
            try:
                text = await night.ask([{"role": "user", "content": _NIGHT_TEST}], 200)
            except Exception:
                await ctx.respond(f"serwer odpowiada, ale model nie: {night.last_reason}", ephemeral=True)
                return
            await ctx.respond(
                f"{night.status()}\nodpowiedź w {time.monotonic() - started:.0f} s "
                f"({night.last_speed:.1f} tok/s, razem z wczytaniem modelu i czytaniem pytania):\n"
                f">>> {truncate_words(text, 1500)}",
                ephemeral=True,
            )

        @self.admin_command(name="eksport", aliases=["export", "backup"])
        async def eksport(ctx: bridge.BridgeContext) -> None:
            """kopia zapasowa bazy w pliku zip"""
            if await self._needs_slash(ctx, "admin eksport"):
                return

            await ctx.defer(ephemeral=True)

            # limit podaje discord przy kazdej komendzie, 10MB to najnizszy, jaki bywal
            limit = ctx.attachment_size_limit or 10 * 1024 * 1024
            text = "twoj eksport (baza danych + logi + statystyki api + pomysly)"
            try:
                zip_path = await self._build_export_zip()
                if os.path.getsize(zip_path) > limit:
                    os.remove(zip_path)
                    zip_path = await self._build_export_zip(zipfile.ZIP_BZIP2)
                    text += "\nzwykly zip byl za duzy, wiec ten otworzysz 7-zipem albo unzipem, sam windows moze go nie otworzyc"
            except Exception:
                log.exception("eksport danych nieudany")
                await ctx.respond("eksport sie nie udal, sprawdz logi", ephemeral=True)
                return

            size = os.path.getsize(zip_path)
            if size > limit:
                # plik zostaje, bo inaczej nie byloby czego zabrac
                await ctx.respond(
                    f"eksport gotowy ({size / 1024 / 1024:.1f}MB) ale to za duzo zeby "
                    f"wyslac przez discorda - zabierz go recznie z kontenera: {zip_path}",
                    ephemeral=True,
                )
                return

            try:
                await ctx.respond(
                    text,
                    file=discord.File(zip_path, filename=os.path.basename(zip_path)),
                    ephemeral=True,
                )
            finally:
                try:
                    os.remove(zip_path)
                except OSError:
                    pass

    @staticmethod
    def _mode_embed() -> discord.Embed:
        mode, now_warsaw = get_persona_status()
        embed = discord.Embed(title="tryb", color=discord.Color.dark_teal())
        source = "ustawiony przez admina" if forced_mode() else "auto"
        embed.add_field(name="persona", value=f"{mode} ({source})", inline=True)
        embed.add_field(name="czas", value=f"{now_warsaw.strftime('%H:%M')} ({TIMEZONE})", inline=True)
        embed.add_field(
            name="harmonogram",
            value="do konca 25 grudnia co pol godziny losowanie: santa, day albo night" if is_xmas() else f"noc: {NIGHT_START_HOUR:02d}:00-{NIGHT_END_HOUR - 1:02d}:59 | dzien: {NIGHT_END_HOUR:02d}:00-{NIGHT_START_HOUR - 1:02d}:59",
            inline=False,
        )
        return embed

    async def _build_export_zip(self, compression: int = zipfile.ZIP_DEFLATED) -> str:
        """Pakuje do jednego zip-a: bezpieczna kopie bazy danych, wszystkie
        pliki logow (glowny + rotowane), krotki info.json ze statystykami
        oraz pomysly.json z pomyslami na moduly.
        Nigdy nie pakuje .env / tokenow / kluczy api.
        """
        export_dir = tempfile.mkdtemp(prefix="cipereusz-export-")
        try:
            db_export_path = os.path.join(export_dir, "database.sqlite3")
            await self.memory.export_to(db_export_path)

            stats = self.llm.stats
            info = {
                "exported_at": _now().isoformat(),
                "bot_user": str(self.user) if self.user else None,
                "guild_ids": [guild.id for guild in self.guilds],
                "api_stats": {
                    "chat_requests": stats.chat_requests,
                    "vision_requests": stats.vision_requests,
                    "memory_requests": stats.memory_requests,
                    "stt_requests": stats.stt_requests,
                    "tts_requests": stats.tts_requests,
                    "tool_calls": stats.tool_calls,
                    "failures": stats.failures,
                    "total_tokens": stats.total_tokens,
                    "prompt_tokens": stats.prompt_tokens,
                    "completion_tokens": stats.completion_tokens,
                },
            }
            ideas = await self.memory.export_ideas()
            zip_path = os.path.join(tempfile.gettempdir(), f"cipereusz-eksport-{int(time.time())}.zip")

            def pack() -> None:
                # zwykly zip otwiera sie wszedzie; bzip2 jest ciasniejszy, ale windows moze go sam nie rozpakowac
                with zipfile.ZipFile(zip_path, "w", compression, compresslevel=9) as zf:
                    zf.write(db_export_path, arcname="database.sqlite3")
                    log_path = Path(self.config.log_file)
                    if log_path.parent.exists():
                        for candidate in sorted(log_path.parent.glob(log_path.name + "*")):
                            if candidate.is_file():
                                zf.write(candidate, arcname=f"logs/{candidate.name}")
                    zf.writestr("info.json", json.dumps(info, indent=2, ensure_ascii=False))
                    zf.writestr("pomysly.json", json.dumps(ideas, indent=2, ensure_ascii=False))

            # w watku, bo pakowanie trwa kilka sekund i bot by w tym czasie zamarl
            await asyncio.to_thread(pack)
            log.info("eksport danych gotowy: %s (%d bajtow)", zip_path, os.path.getsize(zip_path))
            return zip_path
        finally:
            shutil.rmtree(export_dir, ignore_errors=True)

    async def _status_embed(self, guild: discord.Guild | None) -> discord.Embed:
        embed = discord.Embed(
            title="co robię w tle",
            description=f"działam od <t:{int(self._started_at)}:R>",
            color=discord.Color.dark_teal(),
        )
        now = [f"⚙️ {name}, od <t:{int(started)}:R>" for name, started in self.jobs.running()]
        if self._archive_tasks:
            now.append(f"⚙️ zapisuje obrazki z {len(self._archive_tasks)} wiadomości")
        now += [f"🔊 siedzi na głosowym {session.channel.name}" for session in self.voice_sessions.values()]
        sections = [("teraz", now or ["nic, czeka"])]

        broken = [
            f"⚠️ {name}: pętla stoi" + (", padła na błędzie, szczegóły w logach" if loop.failed() else "")
            for name, loop, enabled in self._loops() if enabled and (loop.failed() or not loop.is_running())
        ]
        if broken:
            sections.append(("zepsute", broken))
        if guild is not None:
            sections.append(("w planie", await self._status_plan(guild)))
            sections.append(("w kolejkach", await self._status_queues(guild)))
        done = [
            f"{'❌' if job.error else '✅'} {job.name}, <t:{int(job.at)}:R>, trwało {self._seconds(job.seconds)}"
            + (f" ({job.error})" if job.error else "")
            for job in list(self.jobs.done)[-8:][::-1]
        ]
        sections.append(("ostatnio skończone", done or ["od startu jeszcze nic dłuższego"]))
        if self.llm.night is not None:
            sections.append(("nocny serwer", [self.llm.night.status()]))
        for name, lines in sections:
            embed.add_field(name=name, value="\n".join(lines)[:1024], inline=False)
        return embed

    @staticmethod
    def _seconds(seconds: float) -> str:
        return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min"

    def _loops(self) -> list[tuple[str, tasks.Loop, bool]]:
        """Petle w tle i czy sa wlaczone w ustawieniach."""
        config = self.config
        return [
            ("zaczepki po ciszy", self.idle_watchdog, True),
            ("losowe zaczepki", self.random_ping_watchdog, True),
            ("nawiedzenia", self.haunt_watchdog, config.voice_enabled and config.haunt_enabled),
            ("pomysły", self.ideas_watchdog, config.ideas_enabled),
            ("archiwum i nocne zadania", self.archive_watchdog, config.archive_enabled),
            ("sejsmograf", self.seismo_watchdog, config.archive_enabled and config.seismograph_enabled),
            ("sobowtór", self.double_watchdog, config.archive_enabled),
            ("indeks do /szukaj", self.search_watchdog, config.archive_enabled and config.search_enabled),
            ("życie w kanałach", self.life_watchdog, True),
            ("opisy obrazków", self.describe_images, config.memes_enabled),
            ("ewolucja obrazków", self.evolution_watchdog, config.memes_enabled),
            ("własny język", self.language_watchdog, config.memes_enabled),
        ]

    async def _status_plan(self, guild: discord.Guild) -> list[str]:
        today = f"{_now_local():%Y-%m-%d}"
        night = self.llm.night

        async def tonight(key: str) -> str:
            return "dziś już zrobione" if await self.memory.get_setting(key) == today else "czekają na noc"

        lines = []
        if self.config.ideas_enabled:
            if night is None:
                when = "tylko przez /admin wymysl, w tle potrzebny jest nocny serwer"
            else:
                when = "co kwadrans" if night.always() else await tonight(f"ideas:{guild.id}")
            lines.append(f"pomysły na moduły: {when}")
        if self.config.archive_enabled:
            lines.append(f"nocne zadania (gwara, słownik, przepowiednia): {await tonight(f'noc:{guild.id}')}")
            if await self.memory.get_setting(f"kod_czeka:{guild.id}"):
                lines.append("przepowiednia gotowa, pójdzie, gdy ktoś będzie pisał")
        ping = self.next_random_ping.get(guild.id)
        if self.config.random_ping_enabled and ping is not None:
            lines.append(f"losowa zaczepka <t:{int(ping.timestamp())}:R>")
        return lines or ["nic"]

    async def _status_queues(self, guild: discord.Guild) -> list[str]:
        lines = [
            f"wiadomości do nauki: {len(await self.memory.get_pending(guild.id))}",
            f"pomysły do przejrzenia: {len(await self.memory.get_ideas(guild.id))}",
        ]
        if self.gallery.is_open:
            pictures, described = await self.gallery.count()
            lines.append(f"obrazki bez opisu: {pictures - described} z {pictures}"
                         + (", opisuje nocny serwer" if self.llm.describes_at_home else ""))
        if self.archive.is_open:
            lines.append(f"archiwum: {(await self.archive.summary(guild.id))[0]} wiadomości")
        if left := self._search_left.get(guild.id):
            lines.append(f"rozmowy do przeczytania dla /szukaj: {left}")
        return lines
