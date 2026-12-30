"""Rownolegly serwer: /rownolegly pokazuje sztuczny dzien albo swiat, w ktorym kogos nigdy nie bylo."""

from __future__ import annotations

import asyncio
import io
import time
from typing import Any

import discord
import numpy as np
from discord.ext import bridge, commands

from .. import double, journeys, parallel
from .common import _get_local_tz

_CAVEAT = (
    "to zabawa z liczbami, nie wróżba. kopie nie piszą zdań, znają tylko pory, kanały, tematy i to, kto po kim się odzywa"
)
_WITHOUT_CAVEAT = (
    f"{_CAVEAT}. „po kimś” to nie zawsze „przez kogoś”, a bot nie wie, czy ktoś inny nie zająłby pustego miejsca"
)
_CHECKS = {
    "count": "ile wiadomości", "people": "kto ile pisze", "hours": "o której", "places": "na jakich kanałach",
    "after": "kto po kim", "topics": "o czym",
}
# kto mial na dzien mniej, u tego strata to juz tylko szum
_LEAST_PERSON, _LEAST_TOPIC = 0.3, 0.1
# od takiej straty osoba milknie, a temat znika; mniejszej niz _WORTH nie wymieniamy
_GONE, _WORTH = 0.5, 0.05


def _verdict(study: parallel.Study) -> str:
    passed = sum(check.passed for check in study.checks)
    share = passed / len(study.checks)
    if share >= 0.8:
        text = "sprawdzian wypadł nieźle"
    elif share >= 0.5:
        text = "sprawdzian wypadł tak sobie, bierz to z dużym przymrużeniem oka"
    else:
        text = "sprawdzian wypadł słabo, więc nie wierz w te liczby"
    if share >= 0.5 and not all(check.passed for check in study.checks if check.kind == "after"):
        text += "; bot słabo odtworzył, kto po kim pisze, a na tym stoi cała symulacja"
    return f"**{text}** (zaliczone {passed} z {len(study.checks)})"


def _exam(study: parallel.Study, short: bool = False) -> str:
    """short: tylko wynik i to, co nie wyszlo."""
    lines = [
        _verdict(study),
        f"uczę się bez ostatnich {parallel.TEST_DAYS} dni i zgaduję je: wyszło {study.simulated_month} wiadomości, "
        f"naprawdę było {study.real_month}" + ("" if short else ". w nawiasie zgadywanie „będzie jak miesiąc wcześniej”"),
    ]
    lines += [
        f"{'✅' if check.passed else '❌'} {_CHECKS[check.kind]}: {check.score:.0%} zgodności ({check.naive:.0%})"
        for check in study.checks if not (short and check.passed)
    ]
    if sum(check.naive > check.score for check in study.checks) > len(study.checks) / 2:
        lines.append("zwykłe „będzie jak miesiąc wcześniej” trafia tu częściej niż symulacja")
    return "\n".join(lines)


def _number(value: float) -> str:
    return f"{value:.{0 if value >= 10 else 1}f}".replace(".", ",")


def _clock(seconds: float) -> str:
    minutes = int(seconds // 60) + double.DAY_START * 60
    return f"{minutes // 60 % 24}:{minutes % 60:02d}"


def _speed(seconds: float) -> str:
    return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.0f} min"


class ParallelMixin:
    def _register_parallel_commands(self) -> None:
        @self.bridge_command(name="rownolegly")
        @bridge.bridge_option("bez", discord.User, required=False, default=None, description="co, gdyby tej osoby nigdy nie bylo")
        @commands.cooldown(1, 30, commands.BucketType.guild)
        async def rownolegly(ctx: bridge.BridgeContext, bez: discord.User = None) -> None:
            """sztuczny dzien serwera z kopiami was albo swiat, w ktorym kogos nigdy nie bylo"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            person = (bez.id, bez.display_name) if bez is not None else None
            await ctx.respond(**await self._parallel_reply(ctx.guild.id, ctx.channel, person))

    async def _parallel_study(self, guild_id: int, channel: Any) -> tuple[parallel.Study | str, dict[int, str]]:
        """Liczone raz dziennie dla tych samych kanalow; tekst, gdy archiwum jest za male. Do tego nazwy kanalow."""
        places, names = {}, {}
        for channel_id in await self.archive.channels(guild_id):
            if not self._can_show_from(channel_id, channel):
                continue
            place = channel if channel_id == channel.id else channel.guild.get_channel_or_thread(channel_id)
            # tylko watek ma rodzica
            place = getattr(place, "parent", None) or place
            places[channel_id], names[place.id] = place.id, place.name
        now, tz = time.time(), _get_local_tz()
        today = double.day_of(now, tz)
        # jedno liczenie naraz, a kto czekal, dostaje gotowe
        async with self._parallel_lock:
            channels, day, study = self._parallel.get(guild_id, (None, 0, None))
            if study is not None and channels == frozenset(places) and day == today:
                return study, names
            with self.jobs.track("uczy równoległy serwer"):
                collector = parallel.Collector(places)
                since = double.start_of(today - parallel.DAYS, tz)
                async for page in self.archive.pages(guild_id, places, since=since):
                    await asyncio.to_thread(collector.add, page)
                study = await asyncio.to_thread(
                    parallel.study, collector.rows, today, tz, await self._names(guild_id), today
                )
            if not isinstance(study, str):
                self._parallel[guild_id] = (frozenset(places), today, study)
        return study, names

    async def _parallel_reply(self, guild_id: int, channel: Any, person: tuple[int, str] | None = None) -> dict[str, Any]:
        study, channel_names = await self._parallel_study(guild_id, channel)
        if isinstance(study, str):
            return {"content": f"{study}. liczę tylko kanały, które widzą wszyscy tutaj"}
        if person is not None and person[0] not in study.without:
            name = discord.utils.escape_markdown(person[1])
            return {"content": (
                f"{name} nie ma kopii: potrzeba co najmniej {parallel.MIN_PERSON} wiadomości z ostatnich {study.days} dni "
                f"i miejsca w pierwszej {parallel.MAX_PEOPLE}. liczę tylko kanały, które widzą wszyscy tutaj"
            )}
        nicks = await self.archive.author_names(guild_id)
        people = ["reszta", *(nicks.get(author, "?") for author in study.people[1:])]
        places = [channel_names[place] for place in study.places]
        if person is None:
            embed, image = await self._parallel_day(study, people, places)
        else:
            embed, image = await self._parallel_without(study, person[0], people, places)
        embed.add_field(name="🎓 sprawdzian", value=_exam(study, short=person is not None)[:1024], inline=False)
        embed.set_image(url="attachment://rownolegly.png")
        embed.set_footer(text=(
            f"nauczone na {study.messages} wiadomościach z {study.days} dni. ✅ = co najmniej {parallel.PASS:.0%} tego, "
            f"co dałby idealny symulator, a przy liczbie wiadomości pomyłka do {parallel.COUNT_MARGIN:.0%}. "
            "liczę tylko kanały, które widzą wszyscy tutaj"
        ))
        return {"embed": embed, "file": discord.File(io.BytesIO(image), filename="rownolegly.png")}

    @staticmethod
    async def _parallel_day(study: parallel.Study, people: list[str], places: list[str]) -> tuple[discord.Embed, bytes]:
        weekend = double.day_of(time.time(), _get_local_tz()) % 7 in (0, 6)
        rng = np.random.default_rng()
        events = await asyncio.to_thread(study.a_day, weekend, rng)
        embed = discord.Embed(
            title="🪐 równoległy serwer: wymyślony dzień",
            description=f"nikt tego nie napisał, to dzień kopii. {_CAVEAT}.\n`/rownolegly bez:` pokaże świat bez wybranej osoby",
            color=discord.Color.dark_teal(),
        )

        def name(who: int) -> str:
            return f"**{discord.utils.escape_markdown(people[who])}**"

        if len(events):
            talk = parallel.longest_talk(events)
            subjects = np.bincount(talk.topic)
            subjects[0] = 0
            about = f", temat: „{study.topics[subjects.argmax()]}”" if subjects.any() else ""
            present = [name(who) for who in np.argsort(-np.bincount(talk.who), kind="stable")[:5] if who in talk.who]
            embed.add_field(name="📜 co się działo", inline=False, value=(
                f"wiadomości: {len(events)}\n"
                f"{_clock(events.at[0])} zaczyna {name(events.who[0])} na <#{study.places[events.place[0]]}>\n"
                f"{_clock(talk.at[0])}–{_clock(talk.at[-1])} najdłuższa rozmowa, <#{study.places[talk.place[0]]}>{about}, "
                f"wiadomości: {len(talk)}, najwięcej: {', '.join(present)}"
            )[:1024])
        else:
            embed.add_field(name="📜 co się działo", value="nic, tego dnia nikt się nie odezwał", inline=False)
        return embed, await asyncio.to_thread(parallel.render_day, events, people, places)

    @staticmethod
    async def _parallel_without(
        study: parallel.Study, author_id: int, people: list[str], places: list[str]
    ) -> tuple[discord.Embed, bytes]:
        who, before, after = study.people.index(author_id), study.everyone, study.without[author_id]
        plain, name = people[who], discord.utils.escape_markdown(people[who])
        usual, left, own = before.totals.mean(), after.totals.mean(), before.people[who]
        busy = before.totals > 0
        low, high = np.quantile(1 - after.totals[busy] / before.totals[busy], (0.1, 0.9))
        embed = discord.Embed(
            title=f"🪐 równoległy serwer bez: {plain}"[:256],
            description=(
                f"**−{1 - left / usual:.0%} wiadomości**: średnio {_number(usual)} → {_number(left)} dziennie\n"
                f"{_number(own)} to własne wiadomości, a {_number(usual - left - own)} to rozmowy innych, które by się nie zaczęły\n"
                f"w {study.runs} sztucznych dniach ubywa zwykle od {low:.0%} do {high:.0%}\n-# {_WITHOUT_CAVEAT}"
            ),
            color=discord.Color.dark_teal(),
        )
        hurt = [
            item for item in parallel.losses(before.people, after.people, _LEAST_PERSON, [who]) if item[1] >= _WORTH
        ]
        lines = [
            f"{'🔇 milknie' if share >= _GONE else '🔉 pisze mniej'} **{discord.utils.escape_markdown(people[other])}**: −{share:.0%}"
            for other, share in hurt[:5]
        ]
        embed.add_field(name="kto by ucichł", value="\n".join(lines) or "nikt, reszta pisałaby prawie tyle samo", inline=False)
        lines = [
            f"{'💀 znika' if share >= _GONE else '📉 rzadziej'} „{study.topics[topic]}”: −{share:.0%}"
            for topic, share in parallel.losses(before.topics, after.topics, _LEAST_TOPIC)[:5] if share >= _WORTH
        ]
        embed.add_field(name="które tematy", value="\n".join(lines) or "żadne", inline=False)

        copy = study.copies[author_id]
        facts = [f"wiadomości: {copy.messages}, najczęściej {journeys.peak(copy.hours)}, " + ", ".join(
            f"<#{study.places[place]}> {count / copy.messages:.0%}" for place, count in copy.places
        )]
        if copy.after:
            facts.append("reaguje najczęściej na: " + ", ".join(
                f"{discord.utils.escape_markdown(people[other])} {share:.0%}" for other, share in copy.after
            ))
        if copy.seconds is not None:
            facts.append(f"odzywa się po kimś zwykle po {_speed(copy.seconds)}")
        if copy.topics:
            facts.append("mówi o: " + ", ".join(f"„{study.topics[topic]}”" for topic, _ in copy.topics))
        embed.add_field(name=f"🧬 kopia: {plain}"[:256], value="\n".join(facts)[:1024], inline=False)
        return embed, await asyncio.to_thread(parallel.render_without, plain, before, after, people, hurt)
