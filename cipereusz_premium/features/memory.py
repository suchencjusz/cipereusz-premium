"""Teczki ludzi: nauka z rozmow oraz komendy do podgladu i kasowania pamieci."""

from __future__ import annotations

import logging
import re
from typing import Any

import discord
from discord.ext import bridge

from ..jobs import tracked
from ..memory import MessageRecord
from ..text import truncate_words, worth_learning

log = logging.getLogger(__name__)

_USER_ID_RE = re.compile(r"\d{17,20}")


class MemoryMixin:
    def _register_memory_commands(self) -> None:
        @self.bridge_command(name="teczka", aliases=["db", "baza"])
        async def teczka(ctx: bridge.BridgeContext) -> None:
            """(admin) ile bot ma profili, wspomnien i obrazkow"""
            if ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            stats = await self.memory.get_stats()
            embed = discord.Embed(title="teczka", color=discord.Color.dark_teal())
            embed.add_field(name="profile", value=str(stats["profiles"]), inline=True)
            embed.add_field(name="wspomnienia", value=str(stats["lore"]), inline=True)
            embed.add_field(name="hity z gwiazdka", value=str(stats["hits"]), inline=True)
            embed.add_field(name="w kolejce", value=str(stats["pending"]), inline=True)
            if self.gallery.is_open:
                pictures, described = await self.gallery.count()
                embed.add_field(name="obrazki (opisane)", value=f"{pictures} ({described})", inline=True)
            await ctx.respond(embed=embed)

        @self.bridge_command(name="pamiec", aliases=["comniewiesz"])
        @bridge.bridge_option("kto", discord.User, required=False, default=None, description="o kim (domyslnie ty)")
        async def pamiec(ctx: bridge.BridgeContext, kto: discord.User = None) -> None:
            """pokazuje co cipek pamieta o tobie albo o wskazanej osobie"""
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze", ephemeral=True)
                return
            if await self._needs_slash(ctx, "pamiec"):
                return
            target = kto or ctx.author
            embed = await self._memory_embed(ctx.guild.id, target, is_self=target.id == ctx.author.id)
            if embed is None:
                about = "ciebie" if target.id == ctx.author.id else target.display_name
                await ctx.respond(f"nic na {about} nie mam", ephemeral=True)
                return
            await ctx.respond(embed=embed, ephemeral=True)

        @self.bridge_command(name="zapomnij", aliases=["forget"])
        @bridge.bridge_option("co", str, required=False, default="", description="numer wpisu albo: wszystko")
        @bridge.bridge_option("kto", discord.User, required=False, default=None, description="czyje wszystko")
        async def zapomnij(ctx: bridge.BridgeContext, co: str = "", kto: discord.User = None) -> None:
            """(admin) kasuje wpis o numerze z /pamiec albo wszystko o wskazanej osobie"""
            if ctx.author.id != self.config.admin_user_id:
                await ctx.respond("zapominac moze tylko admin bota", ephemeral=True)
                return
            co = co.strip().lower()
            if co.isdecimal():
                found = await self.memory.forget_entry(int(co))
                message = f"skasowane: wpis {co}" if found else f"nie ma wpisu {co}"
            elif co == "wszystko" and kto is not None:
                removed = await self.memory.forget_user(str(kto.id))
                pictures = await self.gallery.forget_user(str(kto.id)) if self.gallery.is_open else 0
                if self.gallery.is_open:
                    await self._forget_in_evolution()
                    await self._forget_in_language(kto.id)
                archived = await self.archive.forget_user(kto.id) if self.archive.is_open else 0
                visits = await self.voicelog.forget_user(kto.id) if self.voicelog.is_open else 0
                message = (
                    f"skasowane: profil, wspomnienia ({removed}), obrazki ({pictures}), "
                    f"wiadomości w archiwum ({archived}) i wizyty na głosowym ({visits}) {kto.display_name}"
                )
            else:
                message = "podaj numer wpisu z /pamiec albo: wszystko @osoba"
            await ctx.respond(message, ephemeral=True)

        @self.bridge_command(name="dbtest", aliases=["bazatest", "testdb"])
        async def dbtest(ctx: bridge.BridgeContext) -> None:
            """(admin) sprawdza, czy baza danych dziala"""
            if ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            await ctx.defer(ephemeral=True)
            result = await self.memory.health_check()
            if result.get("ok"):
                message = (
                    f"db ok profile={result.get('profile_ok')} lore={result.get('lore_ok')}"
                )
            else:
                message = f"db fail {result.get('error', 'unknown')}"
            await ctx.respond(message, ephemeral=True)

        @self.bridge_command(name="uczsie", aliases=["learn", "historia"])
        async def uczsie(ctx: bridge.BridgeContext) -> None:
            """(admin) uczy pamiec bota z 1000 ostatnich wiadomosci tego kanalu"""
            if ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            if ctx.guild is None:
                await ctx.respond("brak gildii", ephemeral=True)
                return
            await ctx.defer(ephemeral=True)

            result = await self._learn_from_channel_history(ctx.channel, limit=1000)
            if result.get("status") == "busy":
                message = "pamiec zajeta sproboj za chwile"
            elif result.get("messages", 0) <= 0:
                message = "brak nowych wiadomosci do nauki"
            else:
                message = (
                    "ok nauczone "
                    f"wiadomosci={result.get('messages')} "
                    f"batch={result.get('batches')} "
                    f"profile={result.get('profiles')} "
                    f"wspomnienia={result.get('lore')} "
                    f"fail={result.get('failures')}"
                )

            await ctx.respond(message, ephemeral=True)

    async def _memory_embed(self, guild_id: int, target: Any, *, is_self: bool) -> discord.Embed | None:
        """Wszystko, co bot ma o danej osobie: opis, ksywki i wspomnienia z numerami."""
        user_id = str(target.id)
        profile = await self.memory.get_profile(user_id)
        entries = await self.memory.user_lore(guild_id, [user_id], limit=15)
        if profile is None and not entries:
            return None

        lines: list[str] = []
        if profile is not None:
            lines.append(profile.profile or "opisu jeszcze brak")
            if profile.aliases:
                lines.append(f"ksywki: {', '.join(profile.aliases)}")
        lines += [f"**{entry.id}** [{entry.date}] {entry.text}" for entry in entries]
        # limit opisu embeda to 4096 znakow
        description = truncate_words("\n\n".join(lines), 4000)
        title = "twoja teczka" if is_self else f"teczka: {target.display_name}"
        embed = discord.Embed(title=title, description=description, color=discord.Color.dark_teal())
        embed.set_footer(text="kasowac moze tylko admin bota: /zapomnij <numer> albo /zapomnij wszystko @osoba")
        return embed

    def _own_names(self, guild_id: int) -> set[str]:
        guild = self.get_guild(guild_id)
        me = guild.me if guild is not None else None
        return {user.display_name for user in (self.user, me) if user is not None}

    async def _learn_batch(self, guild_id: int, records: list[MessageRecord]) -> tuple[int, int]:
        """Wyciaga z partii wiadomosci profile i wspomnienia. Zwraca ile zapisano."""
        usernames = {record.user_id: record.username for record in records}
        known = "\n".join(
            f"user_id={profile.user_id} name={profile.name} "
            f"aliases={', '.join(profile.aliases) or 'brak'} profile={profile.profile}"
            for profile in await self.memory.get_profiles(usernames)
        )
        transcript = "\n".join(
            f"user_id={record.user_id} name={record.username} text={record.content}" for record in records
        )
        # bez tego model bral "@szary cipereuszek" za wyzwisko albo czyjs nick
        for name in self._own_names(guild_id):
            transcript = re.sub(re.escape(f"@{name}"), "@BOT", transcript, flags=re.IGNORECASE)
        payload = await self.llm.extract_memory(transcript, known)

        def _dicts(key: str) -> list[dict[str, Any]]:
            items = payload.get(key)
            return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

        def _strings(value: Any) -> list[str]:
            return [str(item).strip() for item in value] if isinstance(value, list) else []

        people_saved = 0
        for person in _dicts("people"):
            user_id = str(person.get("user_id", "")).strip()
            profile = str(person.get("profile") or "").strip()
            # model potrafi zmyslic id, zapisujemy tylko autorow z tej partii
            if user_id not in usernames or not profile:
                continue
            await self.memory.save_profile(
                user_id, usernames[user_id], profile, _strings(person.get("aliases"))
            )
            people_saved += 1

        lore_saved = 0
        valid_ids = set(usernames) | set(_USER_ID_RE.findall(transcript))
        for entry in _dicts("lore"):
            text = str(entry.get("text") or "").strip()
            if not text:
                continue
            user_ids = [user_id for user_id in _strings(entry.get("user_ids")) if user_id in valid_ids]
            lore_saved += await self.memory.add_lore(
                guild_id,
                str(entry.get("kind", "")),
                text,
                user_ids or await self.memory.find_people(text),
                created_at=records[-1].created_at,
                tags=_strings(entry.get("tags")),
            )

        return people_saved, lore_saved

    @tracked("uczy się z rozmów")
    async def _summarize_recent_messages(self, guild_id: int) -> int:
        if guild_id in self._summarize_inflight or not self.memory.is_open:
            return 0
        self._summarize_inflight.add(guild_id)

        learned = 0
        try:
            records = await self.memory.get_pending(guild_id)
            if len(records) < 4:
                return 0

            for batch in self._build_memory_batches(records):
                try:
                    people, lore = await self._learn_batch(guild_id, batch)
                except Exception:
                    # kolejka zostaje i sprobujemy przy nastepnej partii
                    log.warning("teczka: ekstrakcja nieudana dla gildii %s", guild_id, exc_info=True)
                    overflow = records[learned:][: -self.config.memory_pending_cap]
                    if overflow:
                        log.warning("teczka: kolejka pelna, odrzucam %d najstarszych", len(overflow))
                        await self.memory.delete_pending(record.message_id for record in overflow)
                    break

                # tylko przetworzone: to, co przyszlo w trakcie, czeka na swoja kolej
                await self.memory.delete_pending(record.message_id for record in batch)
                learned += len(batch)
                log.info(
                    "teczka: gildia=%s przetworzono=%d profile=%d wspomnienia=%d",
                    guild_id, len(batch), people, lore,
                )
        except Exception:
            log.exception("teczka: blad nauki dla gildii %s", guild_id)
        finally:
            self._summarize_inflight.discard(guild_id)
        return learned

    def _build_memory_batches(
        self,
        records: list[MessageRecord],
        max_chars: int = 6000,
        max_lines: int = 120,
    ) -> list[list[MessageRecord]]:
        batches: list[list[MessageRecord]] = []
        current: list[MessageRecord] = []
        size = 0

        for record in records:
            # ~50 znakow to id i etykiety dopisywane w logu dla modelu
            length = len(record.content) + len(record.username) + 50
            if current and (size + length > max_chars or len(current) >= max_lines):
                batches.append(current)
                current = []
                size = 0
            current.append(record)
            size += length

        if current:
            batches.append(current)

        return batches

    async def _learn_from_channel_history(
        self,
        channel: discord.abc.Messageable,
        limit: int = 1000,
    ) -> dict[str, int | str]:
        """Uczy sie z najnowszych wiadomosci kanalu, pomijajac juz przerobione."""
        result: dict[str, int | str] = {"messages": 0, "batches": 0, "profiles": 0, "lore": 0, "failures": 0}
        guild_id = getattr(getattr(channel, "guild", None), "id", 0)
        if guild_id in self._summarize_inflight:
            return {**result, "status": "busy"}

        self._summarize_inflight.add(guild_id)
        try:
            learned_until = await self.memory.get_learned_until(channel.id)
            after = discord.Object(id=learned_until) if learned_until is not None else None
            records: list[MessageRecord] = []
            # oldest_first=True bez after zaczynaloby od poczatku kanalu
            async for msg in channel.history(limit=limit, after=after, oldest_first=False):
                content = "" if msg.author.bot else self._normalize_message_content(msg)
                if not worth_learning(content) or content.startswith(str(self.command_prefix)):
                    continue
                records.append(
                    MessageRecord(
                        message_id=msg.id,
                        guild_id=guild_id,
                        channel_id=msg.channel.id,
                        user_id=str(msg.author.id),
                        username=msg.author.display_name,
                        content=content[:500],
                        created_at=msg.created_at.isoformat(),
                    )
                )

            if not records:
                return result
            records.reverse()

            batches = self._build_memory_batches(records)
            profiles = lore = failures = 0
            for batch in batches:
                try:
                    people_saved, lore_saved = await self._learn_batch(guild_id, batch)
                except Exception:
                    log.warning("uczsie: partia nieudana", exc_info=True)
                    failures += 1
                    continue
                profiles += people_saved
                lore += lore_saved

            if not failures:
                await self.memory.set_learned_until(channel.id, records[-1].message_id)

            return {
                "messages": len(records),
                "batches": len(batches),
                "profiles": profiles,
                "lore": lore,
                "failures": failures,
            }
        finally:
            self._summarize_inflight.discard(guild_id)
