"""Kanal glosowy: wchodzenie, wychodzenie, rozmowa na glos i nawiedzenia."""

from __future__ import annotations

import json
import logging
import random
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import discord
from discord.ext import bridge, tasks

from ..jobs import tracked
from ..persona import REPLY_REMINDER
from ..radio import HAUNT_EFFECT, HAUNT_PERSONA
from ..text import ChatTurn, drop_raw_mentions, fold, speech_text, truncate_words
from ..voice import VoiceSession
from .common import _BUSY_REPLY, _NO_MODEL, _TURN_MAX_CHARS, Draft, _get_local_tz, _now, _now_local

log = logging.getLogger(__name__)

# w godzinach duchow kazda minuta ma taka szanse na nawiedzenie (srednio raz na poltorej godziny)
_HAUNT_CHANCE = 1 / 90
_BYE = "no to nara"
_HAUNT_TALK_RE = re.compile(r"\b(?:nawiedz|duch|noc|wszed|wchodz|kanal|glos|strasz|slysz|opetan)")


class VoiceMixin:
    def _register_voice_commands(self) -> None:
        @self.bridge_command(name="dolacz", aliases=["join", "wejdz"])
        async def dolacz(ctx: bridge.BridgeContext) -> None:
            """bot wchodzi na twoj kanal glosowy i slucha"""
            if not self.config.voice_enabled:
                await ctx.respond("funkcja glosu jest wylaczona")
                return
            if self.config.voice_admin_only and ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie")
                return
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze")
                return

            author_voice = getattr(ctx.author, "voice", None)
            if author_voice is None or author_voice.channel is None:
                await ctx.respond("wejdz najpierw na kanal glosowy")
                return

            await ctx.defer()

            try:
                session = await self._join_voice(ctx.guild, author_voice.channel, ctx.channel.id)
            except Exception as exc:
                log.exception("nie udalo sie dolaczyc do kanalu glosowego na gildii %s", ctx.guild.id)
                await ctx.respond(f"nie udalo sie dolaczyc: {type(exc).__name__}")
                return

            if session.listening:
                message = (
                    f"jestem na {author_voice.channel.name} i slucham. zawolaj mnie po imieniu "
                    "(cipereusz, cipek, cipus), to odpowiem glosem i tutaj na czacie"
                )
            else:
                message = (
                    f"jestem na {author_voice.channel.name}, ale nie slysze kanalu. "
                    "napisz tu do mnie po imieniu, to odpowiem glosem"
                )
            await ctx.respond(message)

        @self.bridge_command(name="wyjdz", aliases=["leave", "rozlacz"])
        async def wyjdz(ctx: bridge.BridgeContext) -> None:
            """bot wychodzi z kanalu glosowego"""
            if ctx.guild is None:
                return

            left = await self._leave_voice(ctx.guild.id)
            await ctx.respond(_BYE if left else "nie jestem na zadnym kanale")

        @self.bridge_command(name="nawiedz")
        async def nawiedz(ctx: bridge.BridgeContext) -> None:
            """(admin) nawiedza kanal glosowy od razu"""
            if ctx.author.id != self.config.admin_user_id or ctx.guild is None:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            await ctx.defer(ephemeral=True)
            await ctx.respond(await self._haunt(ctx.guild, min_people=1) or "zrobione, ja nic nie wiem", ephemeral=True)

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        own = self.user is not None and member.id == self.user.id
        if member.bot and not own:
            return

        if not own and before.channel != after.channel:
            await self._log_voice(member.guild)

        session = self.voice_sessions.get(member.guild.id)
        if session is None or session.voice_client is None:
            return

        if own:
            if after.channel is None:
                log.info("voice: wyrzucono mnie z kanalu (gildia=%s)", member.guild.id)
                self.voice_sessions.pop(member.guild.id, None)
                await session.disconnect()
                return
            if before.channel == after.channel:
                return
            session.channel = after.channel

        channel = after.channel if own else getattr(session.voice_client, "channel", None)
        if channel is None:
            return

        # voice_states zna wszystkich na kanale, takze osoby, ktorych nicku bot jeszcze nie ma
        present = set(channel.voice_states) - {self.user.id}
        if all(getattr(member.guild.get_member(user_id), "bot", False) for user_id in present):
            log.info("voice: kanal opustoszal, opuszczam (gildia=%s)", member.guild.id)
            await session.disconnect()
            self.voice_sessions.pop(member.guild.id, None)

    async def leave_when_told(self, session: VoiceSession, user: Any, text: str) -> None:
        """Ktos wyprosil bota na glos."""
        if self.voice_sessions.get(session.guild.id) is not session or not await self._leave_voice(session.guild.id):
            return
        channel = self.get_channel(session.text_channel_id)
        if channel is not None:
            name = getattr(user, "display_name", None) or "ktoś z głosowego"
            await channel.send(f"> {name}: {discord.utils.escape_mentions(text)}\n{_BYE}")

    async def reply_to_voice(self, session: VoiceSession, user: Any, text: str) -> None:
        """Odpowiedz na wypowiedz z kanalu glosowego: na czat (z cytatem) i na glos."""
        channel = self.get_channel(session.text_channel_id)
        if channel is None:
            return
        name = getattr(user, "display_name", None) or "ktoś z głosowego"
        text = truncate_words(text, _TURN_MAX_CHARS)
        if await self._radio_request(session.guild, channel, user, text, channel.send):
            return
        await self._load_history(channel)
        heard_at = discord.utils.time_snowflake(discord.utils.utcnow())

        async with channel.typing():
            try:
                draft = await self._compose(
                    channel,
                    session.guild.id,
                    target_id=user.id,
                    target_name=name,
                    prompt=f"{name} (mówi do ciebie na kanale głosowym): {text}\n{REPLY_REMINDER}",
                    message_text=text,
                    topic=text,
                )
            except _NO_MODEL as exc:
                log.warning("voice: brak wolnego modelu, odpowiadam zastepczo: %s", str(exc)[:300])
                draft = Draft(text=_BUSY_REPLY)
        if not draft.text and draft.meme is None:
            return

        self.channel_history[channel.id].append(ChatTurn(heard_at, name, text, False))
        await draft.send(channel.send, lead=f"> {name}: {discord.utils.escape_mentions(text)}\n")
        await self._mark_lore_used(draft)
        await session.speak(draft.text)

    async def _leave_voice(self, guild_id: int) -> bool:
        """Wychodzi z kanalu glosowego. False, gdy bota na zadnym nie ma."""
        session = self.voice_sessions.pop(guild_id, None)
        if session is None or session.voice_client is None:
            return False
        await session.disconnect()
        return True

    async def _join_voice(self, guild: discord.Guild, voice_channel: Any, text_channel_id: int) -> VoiceSession:
        previous = self.voice_sessions.pop(guild.id, None)
        if previous is not None and previous.voice_client is not None:
            await previous.disconnect()
        session = VoiceSession(self, guild, text_channel_id)
        self.voice_sessions[guild.id] = session
        try:
            await session.connect(voice_channel)
        except Exception:
            self.voice_sessions.pop(guild.id, None)
            raise
        return session

    @tasks.loop(seconds=60)
    async def haunt_watchdog(self) -> None:
        if 5 <= _now_local().hour < 23:
            return
        for guild in self.guilds:
            if random.random() >= _HAUNT_CHANCE:
                continue
            try:
                last = await self._last_haunt(guild.id)
                if last is None or _now() - last["at"] >= timedelta(days=self.config.haunt_min_days):
                    log.info("nawiedzenie: gildia=%s: %s", guild.id, await self._haunt(guild, min_people=2) or "udane")
            except Exception:
                log.exception("nawiedzenie nieudane (gildia=%s)", guild.id)

    @haunt_watchdog.before_loop
    async def _before_haunt_watchdog(self) -> None:
        await self.wait_until_ready()

    async def _last_haunt(self, guild_id: int) -> dict[str, Any] | None:
        saved = await self.memory.get_setting(f"haunt:{guild_id}")
        if not saved:
            return None
        data = json.loads(saved)
        return {**data, "at": datetime.fromisoformat(data["at"])}

    async def _haunt_note(self, guild_id: int, text: str) -> list[str]:
        """Po nawiedzeniu bot przez dwie doby wie, co zrobil, i sie wypiera."""
        if not _HAUNT_TALK_RE.search(fold(text)):
            return []
        last = await self._last_haunt(guild_id)
        if last is None or _now() - last["at"] > timedelta(days=2):
            return []
        return [
            f"NAWIEDZENIE: {last['at'].astimezone(_get_local_tz()):%d.%m o %H:%M} wszedłeś na kanał głosowy, powiedziałeś do "
            f"{last['name']}: \"{last['text']}\" i zniknąłeś. Jeśli ktoś o to pyta, wypieraj się w żywe oczy i zwalaj na "
            "zwidy, to jedyny wyjątek od zasady, że na pytania odpowiadasz prawdę. Jeśli nikt o to nie pyta, milcz o tym."
        ]

    async def _people_listening(self, guild: discord.Guild, channel: Any) -> list[Any]:
        """Ludzie na kanale, ktorzy cos slysza."""
        people = []
        for user_id, state in list(channel.voice_states.items()):
            if state.deaf or state.self_deaf or user_id == self.user.id:
                continue
            try:
                member = guild.get_member(user_id) or await guild.fetch_member(user_id)
            except discord.HTTPException:
                continue
            if not member.bot:
                people.append(member)
        return people

    @tracked("nawiedza głosowy")
    async def _haunt(self, guild: discord.Guild, *, min_people: int) -> str:
        """Nawiedza losowy kanal. Zwraca powod, gdy sie nie da."""
        if guild.id in self.voice_sessions:
            return "juz siedze na kanale glosowym"
        crowded = []
        for channel in guild.voice_channels:
            rights = channel.permissions_for(guild.me)
            if channel == guild.afk_channel or not (rights.view_channel and rights.connect and rights.speak):
                continue
            people = await self._people_listening(guild, channel)
            if len(people) >= min_people:
                crowded.append((channel, people))
        if not crowded:
            return "nie ma kogo nawiedzic"

        channel, people = random.choice(crowded)
        victim = random.choice(people)
        entries = await self.memory.user_lore(guild.id, [str(victim.id)], limit=15)
        facts = [entry.text for entry in random.sample(entries, min(2, len(entries)))]
        text = await self.llm.generate_reply(
            model=self.llm.chat_model,
            system_prompt=HAUNT_PERSONA,
            user_prompt=f"OSOBA: {victim.display_name}\nFAKT: {' / '.join(facts) or 'brak'}\nJest {_now_local():%H:%M}.",
            temperature=1.0,
            max_tokens=100,
        )
        text = drop_raw_mentions(text)
        # glos powstaje przed wejsciem, zeby duch nie stal i nie czekal
        await self.tts.warm_up()
        path = await self.tts.synthesize(speech_text(text)) if speech_text(text) else None
        if path is None:
            return "duch stracil glos"
        if guild.id in self.voice_sessions:
            Path(path).unlink(missing_ok=True)
            return "juz siedze na kanale glosowym"

        session = VoiceSession(self, guild, 0)
        self.voice_sessions[guild.id] = session
        try:
            await session.haunt(channel, path, HAUNT_EFFECT)
        finally:
            if self.voice_sessions.get(guild.id) is session:
                del self.voice_sessions[guild.id]
        saved = {"at": _now().isoformat(), "name": victim.display_name, "text": text}
        await self.memory.set_setting(f"haunt:{guild.id}", json.dumps(saved, ensure_ascii=False))
        return ""
