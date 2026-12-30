"""/sad: prokurator i obronca kloca sie na glosowym, a wyrok wydaje glosowanie."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import tempfile
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import court
from ..jobs import tracked
from ..radio import Segment
from .common import _BUSY_REPLY, _NO_MODEL, Say

log = logging.getLogger(__name__)

_COURT_MAX_TOKENS = 1500
# tyle trwa glosowanie po ostatniej mowie, a bez glosu dluzej, bo trzeba doczytac
_VOTE_SECONDS = 45
_VOTE_SECONDS_TEXT = 120


class VoteView(discord.ui.View):
    """Glosowanie nad wyrokiem: jeden glos na osobe, mozna zmienic zdanie."""

    def __init__(self, accused_id: int) -> None:
        super().__init__(timeout=None)
        self.accused_id = accused_id
        self.votes: dict[int, str] = {}

    @property
    def score(self) -> tuple[int, int]:
        guilty = sum(vote == "winny" for vote in self.votes.values())
        return guilty, len(self.votes) - guilty

    def _refresh(self) -> None:
        guilty, innocent = self.score
        self.guilty.label, self.innocent.label = f"winny ({guilty})", f"niewinny ({innocent})"

    def finish(self) -> None:
        self.disable_all_items()
        self.stop()

    async def _vote(self, interaction: discord.Interaction, vote: str) -> None:
        if interaction.user.id == self.accused_id:
            await interaction.response.send_message("nie głosujesz we własnej sprawie", ephemeral=True)
            return
        if self.is_finished():
            await interaction.response.send_message("po głosowaniu", ephemeral=True)
            return
        self.votes[interaction.user.id] = vote
        self._refresh()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="winny (0)", emoji="⛓️", style=discord.ButtonStyle.danger)
    async def guilty(self, _button: discord.ui.Button, interaction: discord.Interaction) -> None:
        await self._vote(interaction, "winny")

    @discord.ui.button(label="niewinny (0)", emoji="🕊️", style=discord.ButtonStyle.success)
    async def innocent(self, _button: discord.ui.Button, interaction: discord.Interaction) -> None:
        await self._vote(interaction, "niewinny")


class CourtMixin:
    def _register_court_commands(self) -> None:
        @self.bridge_command(name="sad", aliases=["oskarz", "pozew"])
        @bridge.bridge_option("osoba", discord.Member, description="kto staje przed sadem")
        @bridge.bridge_option("zarzut", str, description="o co oskarzasz")
        @commands.cooldown(1, 60, commands.BucketType.guild)
        async def sad(ctx: bridge.BridgeContext, osoba: discord.Member, *, zarzut: str) -> None:
            """rozprawa na glosowym: dowody z archiwum, prokurator kontra obronca, wyrok z glosowania"""
            if ctx.guild is None or not self.archive.is_open:
                await ctx.respond("to dziala tylko na serwerze z archiwum")
                return
            await ctx.defer()
            await self.hold_trial(ctx.guild, ctx.channel, ctx.author, osoba, zarzut, ctx.respond)

    async def _court_evidence(self, guild_id: int, places: list[Any], accused: Any, charge: str) -> list[Any]:
        """Dowody tylko z kanalow, ktore widza wszyscy czytajacy i wszyscy sluchajacy."""
        channels = [
            channel_id for channel_id in await self.archive.channels(guild_id)
            if all(self._can_show_from(channel_id, place) for place in places)
        ]
        if not channels:
            return []
        messages = [m for m in await self.archive.messages(guild_id) if m.channel_id in set(channels)]
        return await asyncio.to_thread(
            court.pick_evidence, messages, accused.id, accused.display_name, charge, random.Random()
        )

    async def hold_trial(
        self, guild: discord.Guild, channel: Any, accuser: Any, accused: Any, charge: str, say: Say
    ) -> None:
        charge = court.one_line(charge, court.CHARGE_MAX)
        if accused.bot:
            await say("mam immunitet, a inne boty niech sądzi ich producent")
            return
        if not channel.permissions_for(guild.me).embed_links:
            await say("bez uprawnienia \"osadzanie linków\" na tym kanale nie pokażę dowodów")
            return
        # radio i sad maja wspolna antene i wspolne dodatkowe glosy
        if guild.id in self._radio_on:
            await say("sala zajęta, trwa rozprawa albo radio")
            return
        self._radio_on.add(guild.id)
        try:
            await self._trial(guild, channel, accuser, accused, charge, say)
        except _NO_MODEL:
            log.warning("sad: zaden model nie odpowiedzial", exc_info=True)
            await say(_BUSY_REPLY)
        except Exception as exc:
            log.exception("sad: rozprawa nieudana")
            await say(f"rozprawa odwołana, woźny zgubił klucze ({type(exc).__name__})")
        finally:
            self._radio_on.discard(guild.id)
            if not self._radio_on:
                self.tts.drop_extra()

    @tracked("prowadzi rozprawę")
    async def _trial(
        self, guild: discord.Guild, channel: Any, accuser: Any, accused: Any, charge: str, say: Say
    ) -> None:
        session = self.voice_sessions.get(guild.id)
        room = getattr(getattr(accuser, "voice", None), "channel", None)
        allowed = self.config.voice_enabled and (
            not self.config.voice_admin_only or accuser.id == self.config.admin_user_id
        )
        place = session.channel if session is not None else room if allowed else None
        evidence = await self._court_evidence(guild.id, [p for p in (channel, place) if p is not None], accused, charge)
        if not evidence:
            await say("brak dowodów: nie mam w archiwum nic tej osoby ani o niej z kanałów, które wszyscy tu widzą")
            return
        if session is None and place is not None:
            session = await self._join_voice(guild, place, channel.id)
        await say("⚖️ sąd idzie, za chwilę zaczynamy" + ("" if session else ", ale tylko na piśmie, bo nie ma cię na głosowym"))

        voices = asyncio.create_task(self.tts.load_extra(court.EXTRA_VOICES)) if session is not None else None
        view = VoteView(accused.id)
        message = None
        try:
            prompt = court.court_prompt(accuser.display_name, accused.display_name, charge, evidence)
            trial = await self._write_trial(prompt, evidence, charge)
            message = await channel.send(
                f"{accused.mention}, wstań, sąd idzie",
                embeds=[self._trial_embed(trial, guild.id, accuser, accused, charge)], view=view,
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[accused]),
            )
            heard = False
            if session is not None:
                await voices
                heard = await self._court_speaks(session, trial.segments)
            seconds = _VOTE_SECONDS if heard else _VOTE_SECONDS_TEXT
            await channel.send(f"🗳️ koniec mów, głosujcie przyciskami pod aktami, wyrok za {seconds} s")
            await asyncio.sleep(seconds)
        finally:
            view.finish()
            if voices is not None:
                await voices
            if message is not None:
                try:
                    await message.edit(view=view)
                except discord.HTTPException:
                    log.info("sad: nie moge wylaczyc przyciskow", exc_info=True)

        guilty, innocent = view.score
        text = trial.verdicts["winny" if guilty > innocent else "niewinny"]
        await channel.send(embeds=[self._verdict_embed(accused, text, guilty, innocent)])
        # w trakcie glosowania ktos mogl bota wyprosic
        if session is not None and self.voice_sessions.get(guild.id) is session:
            await self._court_speaks(session, [Segment("", text, None)])

    async def _write_trial(self, prompt: str, evidence: list[Any], charge: str) -> court.Trial:
        """Drugi raz pyta tylko wtedy, gdy model nie napisal mowy ktorejs strony; potem wchodza gotowe mowy."""
        script = ""
        for attempt in range(2):
            try:
                script = await self.llm.write_script(court.COURT_PERSONA, prompt, _COURT_MAX_TOKENS)
            except _NO_MODEL:
                if not attempt:
                    raise
                break
            trial = court.parse_trial(script, evidence, charge)
            if trial is not None:
                return trial
            log.warning("sad: model nie oddal calej rozprawy (proba %d): %r", attempt + 1, script[:4000])
        return court.parse_trial(script, evidence, charge, spare=True)

    @staticmethod
    async def _court_speaks(session: Any, segments: list[Segment]) -> bool:
        fd, gavel = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        await asyncio.to_thread(court.write_gavel, gavel)
        return await session.broadcast(segments, gavel)

    @staticmethod
    def _trial_embed(trial: court.Trial, guild_id: int, accuser: Any, accused: Any, charge: str) -> discord.Embed:
        clean = discord.utils.escape_markdown
        embed = discord.Embed(
            title=f"⚖️ {accuser.display_name} kontra {accused.display_name}"[:250],
            description=f"**zarzut:** {clean(charge)}", color=discord.Color.dark_gold(),
        )
        for index, segment in enumerate(trial.segments):
            message = trial.evidence.get(index)
            if message is None:
                value = segment.text
            else:
                link = f"https://discord.com/channels/{guild_id}/{message.channel_id}/{message.id}"
                quote = clean(court.one_line(message.content, court.QUOTE_MAX))
                value = f"„{quote}”\n{clean(message.author)}, [<t:{int(message.at)}:d>]({link})"
            embed.add_field(name=segment.title, value=value[:1024], inline=False)
        embed.set_footer(text="cytaty w dowodach są prawdziwe, reszta to teatr")
        return embed

    @staticmethod
    def _verdict_embed(accused: Any, text: str, guilty: int, innocent: int) -> discord.Embed:
        name = discord.utils.escape_markdown(accused.display_name)
        embed = discord.Embed(
            title="⛓️ winny" if guilty > innocent else "🕊️ niewinny", description=f"**{name}**: {text}",
            color=discord.Color.red() if guilty > innocent else discord.Color.green(),
        )
        why = ""
        if not guilty and not innocent:
            why = ", nikt nie głosował, więc uniewinnienie"
        elif guilty == innocent:
            why = ", remis na korzyść oskarżonej osoby"
        embed.set_footer(text=f"głosy: winny {guilty}, niewinny {innocent}{why}")
        return embed
