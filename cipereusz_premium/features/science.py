"""Bot naukowiec: losowe zaczepki przez dwa tygodnie sa proba, a na koniec bot oglasza, czy mial racje."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import timedelta
from typing import Any

import discord
from discord.ext import bridge

from .. import science
from ..science import ACTIONS, EFFECTS, Study, Trial
from .common import _now

log = logging.getLogger(__name__)

_CONCLUSIONS = {
    "potwierdzono": "miałem rację. tak duża różnica rzadko bierze się z samego przypadku.",
    "jest odwrotnie": "myliłem się, i to w drugą stronę: ze mną jest gorzej niż beze mnie.",
    "nie potwierdzono": "nie mam dowodu, że miałem rację. taką różnicę spokojnie robi sam przypadek "
                        "(mały efekt mógł mi umknąć, prób jest niewiele).",
    "za mało danych": "badanie się nie udało, prób było za mało, żeby cokolwiek twierdzić.",
}


def _number(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def _percent(p_value: float) -> str:
    return "mniej niż 1%" if p_value < 0.01 else f"{p_value:.0%}"


class ScienceMixin:
    def _register_science_commands(self) -> None:
        @self.bridge_command(name="nauka")
        async def nauka(ctx: bridge.BridgeContext) -> None:
            """co bot teraz bada na was i co wyszlo z poprzednich badan"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum", ephemeral=True)
                return
            await ctx.respond(embed=await self._science_embed(ctx.guild.id))

    async def _science_embed(self, guild_id: int) -> discord.Embed:
        studies = await self.archive.studies(guild_id)
        embed = discord.Embed(title="🔬 bot naukowiec", color=discord.Color.dark_teal())
        current = studies[-1] if studies and studies[-1].ended is None else None
        if current is not None:
            trials = await self.archive.trials(current.id)
            embed.description = (
                f"trwa badanie nr {len(studies)}, zaczęte <t:{int(current.started)}:R>, prób: {len(trials)}.\n"
                "hipotezy nie zdradzę do końca, bo zaczniecie oszukiwać"
            )
        elif self.config.science_enabled:
            embed.description = "teraz nic nie badam, następne badanie zacznie się samo"
        else:
            embed.description = "badania są wyłączone (SCIENCE_ENABLED)"
        done = [(number, study) for number, study in enumerate(studies, 1) if study.result is not None]
        if done:
            embed.add_field(name="poprzednie prace", inline=False, value="\n".join(
                f"{number}. {study.hypothesis}: **{study.result.verdict}**" for number, study in done[-10:][::-1]
            )[:1024])
        return embed

    # --- proby ---------------------------------------------------------------

    async def _science_current(self, guild_id: int) -> tuple[Study, list[Trial]] | None:
        if not self.config.science_enabled or not self.archive.is_open:
            return None
        studies = await self.archive.studies(guild_id)
        if not studies or studies[-1].ended is not None:
            return None
        return studies[-1], await self.archive.trials(studies[-1].id)

    async def _science_measuring(self, guild_id: int) -> bool:
        """Trwa godzina po probie: inna losowa zaczepka popsulaby pomiar."""
        current = await self._science_current(guild_id)
        return current is not None and bool(current[1]) and time.time() - current[1][-1].at < science.WINDOW

    async def _start_study(self, channel: Any, guild_id: int) -> None:
        studies = await self.archive.studies(guild_id)
        if studies and time.time() - studies[-1].ended < science.BREAK_DAYS * science.DAY:
            return
        actions = {"obrazek"}
        if await self._meme_pictures(channel, [], "", limit=1):
            actions.add("mem")
        picked = science.next_hypothesis(studies, [
            (action, effect) for action, effect in science.HYPOTHESES
            if action in actions and (effect != "glosowy" or self.voicelog.is_open)
        ])
        if picked is not None:
            await self.archive.add_study(guild_id, *picked, time.time())
            log.info("nauka: gildia=%s nowe badanie: %s, %s", guild_id, *picked)

    async def _science_trial(self, guild: discord.Guild, channel: Any, user_id: int, name: str) -> bool:
        """Losowa zaczepka jako proba. False: teraz nie ma badania, zaczepka ma isc zwyklym torem."""
        if not self.config.science_enabled or not self.archive.is_open:
            return False
        current = await self._science_current(guild.id)
        if current is None:
            await self._start_study(channel, guild.id)
            current = await self._science_current(guild.id)
        if current is None:
            return False
        study, trials = current
        now = time.time()
        if science.is_over(study, trials, now):
            return False
        treated = science.next_treated(trials, random.Random())
        # przed wyslaniem, zeby nieudana wysylka tez zostala w swojej grupie
        trial_id = await self.archive.add_trial(study.id, now, treated)
        sent = False
        if treated:
            if study.action == "mem":
                sent = await self._send_random_meme(channel, guild.id, user_id, name)
            else:
                sent = await self._maybe_send_image_message(channel, chance=1.0, ping_user_id=user_id)
        if sent:
            await self.archive.mark_trial_sent(trial_id)
            last = self.last_activity.get(guild.id)
            # detonator uczy sie dalej z tych samych zaczepek
            await self.archive.add_poke(guild.id, study.action, now, last.timestamp() if last else now)
        log.info("nauka: gildia=%s proba %d, %s", guild.id, len(trials) + 1,
                 "cisza" if not treated else "wyslane" if sent else "wysylka nieudana")
        return True

    # --- publikacja ----------------------------------------------------------

    async def _science_values(self, guild_id: int, study: Study, trials: list[Trial]) -> list[int]:
        if study.effect == "glosowy":
            visits = await self.voicelog.visits(guild_id, study.started - science.DAY)
            return [science.joined(visits, trial.at) for trial in trials]
        counts = [await self.archive.count_between(guild_id, trial.at, trial.at + science.WINDOW) for trial in trials]
        return [messages if study.effect == "wiadomosci" else people for messages, people in counts]

    async def _publish_science(self, guild: discord.Guild) -> bool:
        """Skonczone badanie oglasza raz, gdy ktos akurat pisze."""
        current = await self._science_current(guild.id)
        last = self.last_activity.get(guild.id)
        if current is None or last is None or _now() - last > timedelta(minutes=20):
            return False
        study, trials = current
        now = time.time()
        if not science.is_over(study, trials, now) or (trials and now - trials[-1].at < science.WINDOW):
            return False
        if study.effect == "glosowy" and not self.voicelog.is_open:
            return False
        channel = self.get_channel(self.config.random_channel_id) if self.config.random_channel_id else None
        channel = channel or self.get_channel(self._last_channel.get(guild.id, 0)) or self._pick_text_channel(guild)
        if channel is None:
            return False
        values = await self._science_values(guild.id, study, trials)
        study.result = await asyncio.to_thread(science.analyze, trials, values)
        study.ended = now
        # przed wyslaniem, zeby blad discorda nie oglaszal tego samego co kwadrans; wynik i tak jest w /nauka
        await self.archive.finish_study(study)
        number = len(await self.archive.studies(guild.id))
        await channel.send(embed=self._paper(number, study, await self._science_comment(guild.id, channel, study)))
        log.info("nauka: gildia=%s praca nr %d: %s", guild.id, number, study.result)
        return True

    @staticmethod
    def _paper(number: int, study: Study, comment: str) -> discord.Embed:
        result, unit = study.result, EFFECTS[study.effect][2]
        embed = discord.Embed(title=f"📄 praca naukowa nr {number}: {study.title}", color=discord.Color.dark_teal())
        embed.add_field(name="hipoteza", value=study.hypothesis, inline=False)
        embed.add_field(name="metoda", inline=False, value=(
            f"od <t:{int(study.started)}:d> moneta decydowała, czy {ACTIONS[study.action][1]}, czy siedzę cicho. "
            f"po każdej próbie przez godzinę liczyłem. par prób: {result.pairs}, wysłane: {result.sent} z {result.pairs}"
        ))
        if result.pairs:
            embed.add_field(name="wyniki (średnio w godzinę)", inline=False, value=(
                f"ze mną: **{_number(result.treated)}** {unit}\nbeze mnie: **{_number(result.control)}** {unit}\n"
                f"sam przypadek daje taką różnicę w {_percent(result.p_value)} powtórek"
            ))
        embed.add_field(name=f"wniosek: {result.verdict}", value=_CONCLUSIONS[result.verdict], inline=False)
        if comment:
            embed.add_field(name="od autora", value=comment[:1024], inline=False)
        embed.set_footer(text="próg to 5%, więc gdy efektu nie ma, mniej więcej co dwudzieste badanie i tak coś „odkryje”. reszta: /nauka")
        return embed

    async def _science_comment(self, guild_id: int, channel: Any, study: Study) -> str:
        """Jedno zdanie od bota; liczby i wniosek pisze kod, wiec bez modelu praca tez wychodzi."""
        try:
            draft = await self._compose(
                channel, guild_id, target_id=0, target_name="wszyscy",
                prompt=(
                    f"[publikujesz pracę naukową o ludziach z tego serwera. hipoteza: {study.hypothesis}. "
                    f"wniosek: {study.result.verdict}, {_CONCLUSIONS[study.result.verdict]} "
                    "dopisz jedno zdanie komentarza jak nadęty profesor. nie zmieniaj wniosku, nie podawaj liczb, "
                    "nikogo nie wymieniaj z imienia i nie oznaczaj]"
                ),
                temperature=0.95,
            )
            return draft.text
        except Exception:
            log.warning("nauka: praca bez komentarza, model nie odpowiedzial", exc_info=True)
            return ""
