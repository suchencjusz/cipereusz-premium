"""Zaczepki bota: po dluzszej ciszy i o losowej porze."""

from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import tasks

from ..config import POKE_END_HOUR, POKE_START_HOUR
from ..memory import MessageRecord
from .common import _get_local_tz, _now, _now_local

log = logging.getLogger(__name__)


class PingsMixin:
    def _record_time(self, record: MessageRecord) -> datetime | None:
        try:
            return datetime.fromisoformat(record.created_at)
        except ValueError:
            return None

    def _recent_records(self, guild_id: int, since: datetime) -> list[MessageRecord]:
        records: list[MessageRecord] = []

        for record in self.recent_messages[guild_id]:

            if not record.content:
                continue

            record_time = self._record_time(record)

            if record_time is None or record_time < since:
                continue

            records.append(record)

        return records

    def _pick_recent_participant(self, guild_id: int, since: datetime) -> MessageRecord | None:
        current_bot_id = str(self.user.id) if self.user else ""
        records = self._recent_records(guild_id, since)

        if not records:
            return None

        latest_by_user: dict[str, MessageRecord] = {}

        for record in records:
            if record.user_id == current_bot_id:
                continue
            existing = latest_by_user.get(record.user_id)
            if existing is None:
                latest_by_user[record.user_id] = record
                continue
            existing_time = self._record_time(existing)
            record_time = self._record_time(record)
            if record_time is not None and existing_time is not None and record_time > existing_time:
                latest_by_user[record.user_id] = record

        if not latest_by_user:
            return None

        return random.choice(list(latest_by_user.values()))

    def _resolve_ping_channel(
        self,
        guild: discord.Guild,
        fallback: discord.abc.Messageable | None,
        preferred_channel_id: int,
    ) -> discord.abc.Messageable | None:
        channel = self.get_channel(preferred_channel_id) if preferred_channel_id else None

        if channel is None:
            channel = fallback

        if channel is None:
            return None

        me = guild.me
        if me is not None and hasattr(channel, "permissions_for"):
            if not channel.permissions_for(me).send_messages:
                return None

        return channel

    async def _maybe_ping_allowed_bot(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable | None,
    ) -> bool:
        bot_id = self.config.allowed_bot_id

        if not bot_id:
            return False
        if self.config.allowed_bot_ping_chance <= 0:
            return False
        if random.random() >= self.config.allowed_bot_ping_chance:
            return False
        if guild.get_member(bot_id) is None:
            return False

        resolved_channel = self._resolve_ping_channel(guild, channel, 0)
        if resolved_channel is None:
            return False

        await resolved_channel.send(f"<@{bot_id}>")

        return True

    def _next_random_time(self, base: datetime) -> datetime:
        min_seconds = self.config.random_ping_min_seconds
        max_seconds = self.config.random_ping_max_seconds

        delay_seconds = random.uniform(min_seconds, max_seconds)
        candidate = base + timedelta(seconds=delay_seconds)

        if POKE_START_HOUR <= candidate.hour <= POKE_END_HOUR:
            return candidate

        next_day = candidate.date()

        if candidate.hour > POKE_END_HOUR:
            next_day = (candidate + timedelta(days=1)).date()

        base_tz = base.tzinfo or timezone.utc
        start = datetime.combine(next_day, datetime.min.time(), tzinfo=base_tz)
        window_start = start.replace(hour=POKE_START_HOUR)
        window_length_seconds = (POKE_END_HOUR - POKE_START_HOUR + 1) * 3600

        return window_start + timedelta(seconds=delay_seconds % window_length_seconds)

    async def _run_random_ping(self, guild: discord.Guild | None, channel: discord.abc.Messageable | None) -> None:
        if guild is None:
            return

        now = _now()
        recent_window = timedelta(minutes=30)
        target_record = self._pick_recent_participant(guild.id, now - recent_window)
        if target_record is None:
            return

        # dedykowany kanal ma pierwszenstwo, bez niego zaczepia tam, gdzie ktos pisal
        preferred_channel_id = 0 if self.config.random_channel_id else target_record.channel_id
        resolved_channel = self._resolve_ping_channel(guild, channel, preferred_channel_id)
        if resolved_channel is None:
            return

        if await self._science_trial(guild, resolved_channel, int(target_record.user_id), target_record.username):
            return

        if self.config.detonator_enabled and self.archive.is_open:
            await self._detonate(guild, resolved_channel, int(target_record.user_id), target_record.username)
            return

        if random.random() < self.config.meme_random_chance and await self._send_random_meme(
            resolved_channel, guild.id, int(target_record.user_id), target_record.username
        ):
            return

        image_sent = await self._maybe_send_image_message(
            resolved_channel,
            chance=self.config.random_image_chance,
            ping_user_id=target_record.user_id,
        )
        if image_sent:
            return

        await self._poke(
            resolved_channel,
            guild.id,
            int(target_record.user_id),
            target_record.username,
            "nudzi ci się i szukasz zaczepki.",
        )

    @tasks.loop(seconds=60)
    async def random_ping_watchdog(self) -> None:
        now = _now_local()

        if not self.config.random_ping_enabled:
            return

        if not (POKE_START_HOUR <= now.hour <= POKE_END_HOUR):
            return
       
        for guild in self.guilds:
            if guild.id not in self.next_random_ping:
                self.next_random_ping[guild.id] = self._next_random_time(now)
                continue
            if now < self.next_random_ping[guild.id]:
                continue
            # wymuszenie dedykowanego kanalu zamiast losowego
            if self.config.random_channel_id:
                channel = self.get_channel(self.config.random_channel_id)
            else:
                channel = self._pick_text_channel(guild)
            try:
                if await self._science_measuring(guild.id):
                    continue
                pinged = await self._maybe_ping_allowed_bot(guild, channel)
                if not pinged:
                    await self._run_random_ping(guild, channel)
            except Exception:
                log.exception("losowa zaczepka nieudana (gildia=%s)", guild.id)
            self.next_random_ping[guild.id] = self._next_random_time(now)

    @random_ping_watchdog.before_loop
    async def _before_random_ping_watchdog(self) -> None:
        await self.wait_until_ready()

    def _idle_poke_due(self, guild_id: int, now: datetime) -> bool:
        """Jedna zaczepka na okres ciszy i tylko w godzinach zaczepek."""
        last_activity = self.last_activity.get(guild_id)
        if last_activity is None:
            return False
        if (now - last_activity).total_seconds() < self.config.idle_seconds:
            return False
        last_proactive = self.last_proactive.get(guild_id)
        if last_proactive is not None and last_proactive >= last_activity:
            return False
        local_hour = now.astimezone(_get_local_tz()).hour
        return POKE_START_HOUR <= local_hour <= POKE_END_HOUR

    @tasks.loop(seconds=60)
    async def idle_watchdog(self) -> None:
        now = _now()

        for guild in self.guilds:
            if not self._idle_poke_due(guild.id, now):
                continue

            target = self._pick_active_participant(guild.id)
            # wymuszenie dedykowanego kanalu zamiast losowego
            if self.config.random_channel_id:
                channel = self.get_channel(self.config.random_channel_id)
            else:
                channel = self._pick_text_channel(guild)
            if target is None or channel is None:
                continue

            # przed wyslaniem, zeby blad api nie powtarzal proby co minute
            self.last_proactive[guild.id] = now
            try:
                silence = await self._tape(guild, now)
                if silence is not None:
                    target, situation = await self._tape_poke(guild, silence, now, target)
                else:
                    situation = "na czacie od dawna cisza."
                if await self._poke(channel, guild.id, int(target[0]), target[1], situation) and silence is not None:
                    await self._tape_used(guild.id, silence.message_id)
            except Exception:
                log.exception("zaczepka po ciszy nieudana (gildia=%s)", guild.id)

    @idle_watchdog.before_loop
    async def _before_idle_watchdog(self) -> None:
        await self.wait_until_ready()

    def _pick_active_participant(self, guild_id: int) -> tuple[str, str] | None:
        current_bot_id = self.user.id if self.user else 0
        participants = [participant for participant in self.recent_participants[guild_id] if participant[0] != str(current_bot_id)]
        
        if not participants:
            return None
        
        return random.choice(participants)

    def _pick_text_channel(self, guild: discord.Guild):
        me = guild.me
  
        if me is None:
            return None
  
        channels = [channel for channel in guild.text_channels if channel.permissions_for(me).send_messages]
  
        if not channels:
            return None
        return random.choice(channels)
