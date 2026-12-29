"""Rytm serwera, tasma ciszy i detonator, czyli co naprawde budzi czat."""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import rhythm
from ..archive import Silence
from ..text import truncate_words, worth_learning
from .common import _get_local_tz, _now, _now_local

log = logging.getLogger(__name__)

# od tylu godzin przerwy liczymy, kto przerwal cisze
_SILENCE_HOURS = 6
_TOP_SILENCES = 5


def _duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = [f"{days} d" if days else "", f"{hours} h" if hours else "", f"{minutes} min" if minutes and not days else ""]
    return " ".join(part for part in parts if part) or "chwilę"


class RhythmMixin:
    def _register_rhythm_commands(self) -> None:
        @self.bridge_command(name="rytm")
        async def rytm(ctx: bridge.BridgeContext) -> None:
            """pory, o ktorych co tydzien cos sie tu dzieje; zauwaze, gdy taka minie bez niczego"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            slots = rhythm.find_slots(await self._activity(ctx.guild.id), _now_local().date())
            lines = [f"**{slot.name}** ({slot.weeks} z ostatnich {rhythm.WEEKS} tygodni)" for slot in slots]
            await ctx.respond(embed=discord.Embed(
                title="🫀 rytm serwera",
                description="\n".join(lines) or "nie widzę stałych pór, za mało historii albo żyjecie bez planu",
                color=discord.Color.dark_teal(),
            ).set_footer(text="gdy taka pora minie bez niczego, zauważę"))

        @self.bridge_command(name="cisza")
        @commands.cooldown(1, 15, commands.BucketType.guild)
        async def cisza(ctx: bridge.BridgeContext) -> None:
            """najdluzsze przerwy w pisaniu, czym sie skonczyly i kto najczesciej przerywa cisze"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.defer()
            await ctx.respond(**await self._silence_reply(ctx.guild.id, ctx.channel))

        @self.bridge_command(name="detonator")
        async def detonator(ctx: bridge.BridgeContext) -> None:
            """ktore zaczepki bota (mem, obrazek, zaczepka, pytanie) naprawde budza serwer"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            values = rhythm.r_values(await self.archive.pokes(ctx.guild.id), time.time())
            lines = [
                f"**{kind}**: {len(values[kind])} prób, R = {rhythm.mean_r(values[kind]):.2f} → {rhythm.verdict(values[kind])}"
                for kind in rhythm.KINDS
            ]
            embed = discord.Embed(title="💥 detonator", description="\n".join(lines), color=discord.Color.dark_teal())
            embed.set_footer(text=(
                "R = czas do pierwszej wiadomości po zaczepce ÷ (cisza przed + czas po). "
                "0,5 = zaczepka nic nie zmienia, mniej = budzi. najczęściej wybieram to, co budzi"
            ))
            await ctx.respond(embed=embed)

    async def _silence_reply(self, guild_id: int, channel: Any) -> dict[str, Any]:
        """Tylko kanaly, ktore widza wszyscy czytajacy odpowiedz."""
        visible = {
            channel_id for channel_id in await self.archive.channels(guild_id) if self._can_show_from(channel_id, channel)
        }
        with self.jobs.track("szuka ciszy na czacie"):
            silences = await self.archive.silences(
                guild_id, _SILENCE_HOURS * 3600, before=time.time(), limit=-1, channels=visible
            )
            if not silences:
                return {"content": f"nie było tu jeszcze {_SILENCE_HOURS} godzin ciszy, a przynajmniej nie ma jej w archiwum"}
            rows = await self.archive.hourly(guild_id, visible)
            names = await self.archive.author_names(guild_id)

        longest = []
        for place, silence in enumerate(sorted(silences, key=lambda one: one.seconds, reverse=True)[:_TOP_SILENCES], 1):
            text = discord.utils.escape_markdown(truncate_words(" ".join(silence.content.split()), 120))
            link = f"https://discord.com/channels/{guild_id}/{silence.channel_id}/{silence.message_id}"
            longest.append(
                f"{place}. **{_duration(silence.seconds)}**, do [<t:{int(silence.end)}:f>]({link})\n"
                f"{discord.utils.escape_markdown(names[silence.author_id])}: {f'„{text}”' if text else 'wiadomość bez tekstu'}"
            )

        # kto duzo pisze, ten i cisze przerywa czesciej, stad porownanie z udzialem w wiadomosciach
        written: Counter[int] = Counter()
        for author, _name, _hour, count, _at in rows:
            written[author] += count
        breakers = [
            f"{place}. **{discord.utils.escape_markdown(names[author])}**: {count} ({count / len(silences):.0%}), "
            f"a pisze {written[author] / written.total():.0%} wiadomości"
            for place, (author, count) in enumerate(
                Counter(silence.author_id for silence in silences).most_common(_TOP_SILENCES), 1
            )
        ]
        embed = discord.Embed(title="🤫 cisza na czacie", description="\n".join(longest), color=discord.Color.dark_teal())
        embed.add_field(name="kto najczęściej przerywa ciszę", value="\n".join(breakers), inline=False)
        embed.set_footer(text=(
            f"przerwy od {_SILENCE_HOURS} h, noce też: {len(silences)}. liczę tylko kanały, które widzą wszyscy tutaj. "
            "czego nie ma w archiwum, wygląda jak cisza"
        ))
        return {"embed": embed}

    async def _tape(self, guild: discord.Guild, now: datetime) -> Silence | None:
        """Ostatnia rownie dluga cisza w dzien (starsza niz doba), ktorej jeszcze nie wspominal."""
        last = self.last_activity.get(guild.id)
        if not (self.config.tape_enabled and self.archive.is_open) or last is None:
            return None
        used = set(json.loads(await self.memory.get_setting(f"tasma:{guild.id}") or "[]"))
        tz = _get_local_tz()
        current = (now - last).total_seconds()
        for silence in await self.archive.silences(guild.id, current, before=now.timestamp() - 86400):
            start, end = datetime.fromtimestamp(silence.start, tz), datetime.fromtimestamp(silence.end, tz)
            # przespana noc to nie cisza, a rano kazdy pisze "dzien dobry"
            if start.date() != end.date() or start.hour < 8:
                continue
            if silence.message_id in used or not worth_learning(silence.content):
                continue
            return silence
        return None

    async def _tape_poke(
        self, guild: discord.Guild, silence: Silence, now: datetime, fallback: tuple[str, str]
    ) -> tuple[tuple[str, str], str]:
        """Zaczepia osobe, ktora wtedy przerwala cisze (jesli jest jeszcze na serwerze)."""
        target = fallback
        member = guild.get_member(silence.author_id)
        if member is None:
            try:
                member = await guild.fetch_member(silence.author_id)
            except (discord.HTTPException, AttributeError):
                member = None
        if member is not None and not member.bot:
            target = (str(member.id), member.display_name)
        current = (now - self.last_activity[guild.id]).total_seconds()
        when = datetime.fromtimestamp(silence.end, _get_local_tz())
        situation = (
            f"na czacie cisza od {_duration(current)}. ostatnio tak długo cicho było {when:%d.%m.%Y} "
            f"({_duration(silence.seconds)}), a ciszę przerwał(a) {silence.author} wiadomością: "
            f"„{truncate_words(silence.content, 150)}”. nawiąż do tego konkretnie, podaj datę."
        )
        return target, situation

    async def _tape_used(self, guild_id: int, message_id: int) -> None:
        key = f"tasma:{guild_id}"
        used = json.loads(await self.memory.get_setting(key) or "[]")
        await self.memory.set_setting(key, json.dumps([*used, message_id][-500:]))

    async def _detonate(self, guild: discord.Guild, channel: Any, user_id: int, name: str) -> str:
        """Losowy ping, ktory sam wybiera rodzaj zaczepki po tym, co wczesniej budzilo serwer."""
        values = rhythm.r_values(await self.archive.pokes(guild.id), time.time())
        available = [kind for kind in rhythm.KINDS if kind != "mem" or self.gallery.is_open]
        kind = rhythm.choose(values, available)
        sent = ""
        if kind == "mem" and await self._send_random_meme(channel, guild.id, user_id, name):
            sent = "mem"
        elif kind == "obrazek" and await self._maybe_send_image_message(channel, chance=1.0, ping_user_id=user_id):
            sent = "obrazek"
        elif kind == "pytanie" and await self._poke(
            channel, guild.id, user_id, name,
            "nudzi ci się. tym razem zamiast docinki zadaj kontrowersyjne pytanie albo zaproponuj zakład, "
            "na który każdy będzie chciał odpowiedzieć.",
        ):
            sent = "pytanie"
        elif await self._poke(channel, guild.id, user_id, name, "nudzi ci się i szukasz zaczepki."):
            sent = "zaczepka"
        if sent:
            last = self.last_activity.get(guild.id)
            await self.archive.add_poke(guild.id, sent, time.time(), last.timestamp() if last else time.time())
        log.info("detonator: gildia=%s wybrany=%s wyslany=%s", guild.id, kind, sent or "nic")
        return sent

    async def _activity(self, guild_id: int) -> rhythm.Activity:
        since = time.time() - (rhythm.WEEKS + 1) * 7 * 86400
        return rhythm.Activity(
            await self.archive.activity(guild_id, since), await self.archive.voice_hours(guild_id, since), _get_local_tz()
        )

    async def _check_rhythm(self, guild: discord.Guild) -> bool:
        """Co tydzien o tej porze cos sie dzialo, a dzis nic: bot to zauwaza, nikogo nie wytykajac."""
        now = _now_local()
        last = self.last_activity.get(guild.id)
        if last is not None and _now() - last < timedelta(minutes=30):
            return False
        slot = rhythm.missed_slot(await self._activity(guild.id), now)
        if slot is None:
            return False
        key, mark = f"rytm:{guild.id}", f"{now:%Y-%m-%d}-{slot.hour}"
        if await self.memory.get_setting(key) == mark:
            return False
        channel = self.get_channel(self.config.random_channel_id) if self.config.random_channel_id else None
        channel = channel or self.get_channel(self._last_channel.get(guild.id, 0)) or self._pick_text_channel(guild)
        if channel is None:
            return False
        await self.memory.set_setting(key, mark)
        draft = await self._compose(
            channel, guild.id, target_id=0, target_name="wszyscy",
            prompt=(
                f"[jest {rhythm.WEEKDAYS[now.weekday()]} {now:%H:%M}. od {slot.weeks} tygodni w {rhythm.WEEKDAYS[slot.weekday]} "
                f"około {slot.hour}:00 coś się tu działo (gadanie albo granie na głosowym), a dziś pusto. "
                "napisz jednym zdaniem, że to zauważyłeś i że coś tu nie gra. nikogo nie wymieniaj z imienia, "
                "nikogo nie oznaczaj i nie zgaduj, co się komu stało]"
            ),
            temperature=0.95,
        )
        if draft.text:
            await draft.send(channel.send)
        log.info("rytm: gildia=%s pora %s minela bez niczego", guild.id, slot.name)
        return bool(draft.text)
