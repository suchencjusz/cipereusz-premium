"""Rozmowa na czacie: historia kanalu, skladanie odpowiedzi, zaczepki do konkretnej osoby i hity z gwiazdka."""

from __future__ import annotations

import asyncio
import logging
import random
import re
from typing import Any

import discord

from ..memes import DEFAULT_FONT, thumbnail
from ..memory import LoreEntry
from ..persona import REPLY_REMINDER, build_persona
from ..text import ChatTurn, build_history, drop_name_pings, drop_raw_mentions, drop_urls, fold, truncate_words
from ..voice import VoiceSession
from .common import (
    _BUSY_REPLY,
    _NO_MODEL,
    FOUND_MARK,
    REMINDER_MARK,
    _TURN_MAX_CHARS,
    Draft,
    ToolContext,
    _is_image_attachment,
    _tool_context,
)
from .reminders import REMINDER_TOOLS

log = logging.getLogger(__name__)

_NUMERIC_PING_RE = re.compile(r"(?<![\w/])@(\d{6,20})")
# ktos wprost pyta o przeszlosc: szukamy szerzej i bez przerwy dla uzytych wspomnien
_MEMORY_QUESTION_RE = re.compile(
    r"\b(?:pamieta\w*|przypomnij|(?:co|kto|kiedy)\b.{0,30}\b(?:mowil|powiedzial|pisal|obiecal|zrobil|odjebal)\w*"
    r"|(?:kto|co|ile)\b.{0,30}\bwisi\w*)"
)
# tylko bezpiecznik na zapetlony model, dlugosc odpowiedzi wybiera on sam
_REPLY_MAX_TOKENS = 800
_STAR_EMOJI = "⭐"
_STAR_THRESHOLD = 2
_HIT_MAX_CHARS = 250
_EMPTY_REPLY = "no i sie zesralo"
# prosba o mema, a nie samo slowo "mem" w rozmowie
_MEME_WORD = r"\bmem(?:a|y|e|em|ow|k\w*|ik\w*|esk\w*)?\b"
_MAKE = r"\b(?:zrob(?:cie|ze)?|rob|przerob(?:cie|ze)?|stworz\w*|(?:wy)?generuj\w*|narysuj\w*|machnij\w*)\b"
_MEME_REQUEST_RE = re.compile(
    rf"(?:{_MAKE}|\b(?:daj|dawaj|wrzuc|wyslij|poka[zj]?|zapodaj|chce|chcemy|poprosz\w*|prosze)\b).{{0,40}}{_MEME_WORD}"
    rf"|\b(?:jeszcze|kolejn\w+|nastepn\w+|nowego|nowe)\b.{{0,12}}{_MEME_WORD}"
    rf"|{_MEME_WORD}.{{0,15}}\bpro(?:sze|sz\w*)\b|{_MEME_WORD}.{{0,5}}\bpoprosz"
    rf"|{_MAKE}.{{0,40}}\b(?:obraz|zdjec|fotk|grafik|gif|animacj)"
    r"|\b(?:za)?animuj\b"
)
_NO_MEME_RE = re.compile(r"\bnie\s+(?:chc|rob|zrob|wysyl|wrzuc|dawaj|przerab|\w*smaz|przepal|przester)")
# prosba o sam efekt na obrazku, np. "przysmaz to", "daj saturacje"
_EFFECT_REQUEST_RE = re.compile(
    r"\b(?:(?:przy|u|pod|prze)?smaz|przepal|przesteruj|przesaturuj|zglitchuj)(?:cie|ze)?\s+(?:mi\s+)?"
    r"(?:to|go|ja|ten|tego|te|ta|jeszcze|mocniej|bardziej|obraz\w*|zdjec\w*|fot\w*|mem\w*|gif\w*)\b"
    r"|\bdeep ?fr(?:y|ie)|\b(?:przy|u|pod|prze)?smazon\w*\s+(?:mem|obraz|zdjec|fot)"
    rf"|(?:{_MAKE}|\b(?:daj|dawaj|dodaj|dorzuc|wal|podkrec)\b).{{0,40}}\b(?:saturacj|przester|glitch)"
)
_EFFECT_WORDS = (
    ("spalony", re.compile(r"\b(?:przepal|spalon|nuklear)")),
    ("przester", re.compile(r"\b(?:przester|z?glitch)")),
    ("smazony", re.compile(r"smaz|satur|\bdeep ?fr")),
)
# przy tych slowach model dostaje narzedzie, ale sam decyduje, czy go uzyc
_MEME_TOPIC_RE = re.compile(r"\b(?:mem(?!or|bran)|obraz(?:ek|k)|zdjec|fotk|gif)")
# dluzszy bok kopii obrazka dla modelu w rozmowie; napisy na zrzutach ekranu sa jeszcze czytelne
_MODEL_IMAGE_SIZE = 1280


def _wanted_effect(folded: str) -> str:
    """Efekt, o ktory ktos prosi w wiadomosci po fold(); "brak", gdy o zaden."""
    return next((name for name, pattern in _EFFECT_WORDS if pattern.search(folded)), "brak")


class ChatMixin:
    async def _update_hit(self, payload: discord.RawReactionActionEvent) -> None:
        """Teksty bota z gwiazdkami zapisuje jako przyklady tego, co smieszy serwer."""
        if str(payload.emoji) != _STAR_EMOJI or payload.guild_id is None:
            return
        if self.user is None or not self.memory.is_open:
            return
        channel = self.get_channel(payload.channel_id)
        if channel is None:
            return

        try:
            message = await channel.fetch_message(payload.message_id)
            if message.author.id != self.user.id:
                return

            stars = next((r.count for r in message.reactions if str(r.emoji) == _STAR_EMOJI), 0)
            reply = self._turn_text(message)
            if stars < _STAR_THRESHOLD or not reply or len(reply) > _HIT_MAX_CHARS:
                await self.memory.delete_hit(message.id)
                return

            referenced = await self._referenced_message(message)
            prompt = self._turn_text(referenced) if referenced is not None else ""
            user_id = str(referenced.author.id) if referenced is not None else ""
            await self.memory.save_hit(message.id, payload.guild_id, user_id, prompt, reply, stars)
        except Exception:
            log.exception("gwiazdki: nie udalo sie zapisac hitu %s", payload.message_id)

    def _turn_text(self, message: discord.Message) -> str:
        """Tresc wiadomosci do historii rozmowy."""
        text = self._normalize_message_content(message)

        if self.user is not None and message.author.id == self.user.id:
            # cytat rozpoznanej mowy jest juz w historii jako wypowiedz tej osoby
            # a potwierdzenie przypomnienia dokleja kod, model by je zmyslal
            text = "\n".join(line for line in text.splitlines() if not line.startswith((">", REMINDER_MARK, FOUND_MARK)))
            # linki do gifow i doklejone oznaczenia to robota kodu, model by je kopiowal
            text = drop_name_pings(drop_urls(text), [user.display_name for user in message.mentions])
        elif any(_is_image_attachment(attachment) for attachment in message.attachments):
            text = f"{text} [obrazek]".strip()
        elif message.attachments:
            text = f"{text} [plik {message.attachments[0].filename}]".strip()

        return truncate_words(text, _TURN_MAX_CHARS)

    def _make_turn(self, message: discord.Message) -> ChatTurn | None:
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return None
        if message.content and message.content.startswith(str(self.command_prefix)):
            return None
        text = self._turn_text(message)
        if not text:
            return None
        is_self = self.user is not None and message.author.id == self.user.id
        if is_self and text in (_EMPTY_REPLY, _BUSY_REPLY):
            # tekst awaryjny w historii uczylby model odpowiadac byle czym
            return None
        return ChatTurn(message.id, message.author.display_name, text, is_self)

    def _record_turn(self, message: discord.Message) -> None:
        turn = self._make_turn(message)
        if turn is not None:
            self.channel_history[message.channel.id].append(turn)

    async def _load_history(self, channel: Any) -> None:
        """Po restarcie dociaga ostatnie wiadomosci kanalu z discorda (raz na kanal)."""
        if channel.id in self._history_loaded:
            return
        self._history_loaded.add(channel.id)

        fetched: list[ChatTurn] = []
        try:
            async for message in channel.history(limit=self.config.context_messages):
                turn = self._make_turn(message)
                if turn is not None:
                    fetched.append(turn)
        except Exception:
            log.warning("nie udalo sie pobrac historii kanalu %s", channel.id, exc_info=True)
            return

        turns = {turn.message_id: turn for turn in [*fetched, *self.channel_history[channel.id]]}
        history = self.channel_history[channel.id]
        history.clear()
        history.extend(turns[message_id] for message_id in sorted(turns))

    async def _referenced_message(self, message: discord.Message) -> discord.Message | None:
        reference = message.reference
        if reference is None or reference.message_id is None:
            return None
        if isinstance(reference.resolved, discord.Message):
            return reference.resolved
        try:
            return await message.channel.fetch_message(reference.message_id)
        except Exception:
            return None

    async def _memory_section(
        self, guild_id: int, target_id: int, target_name: str, mentioned: list[int], topic: str
    ) -> tuple[str, list[LoreEntry]]:
        """Sklada to, co bot wie o ludziach i temacie rozmowy."""
        own_id = str(self.user.id) if self.user is not None else ""
        people = [str(target_id), *map(str, mentioned), *await self.memory.find_people(topic)]
        people = [user_id for user_id in dict.fromkeys(people) if user_id != own_id]

        lines = [f"Rozmawiasz z: {target_name}"]
        for index, profile in enumerate(await self.memory.get_profiles(people[:3])):
            aliases = f" (ksywki: {', '.join(profile.aliases[:3])})" if profile.aliases else ""
            about = truncate_words(profile.profile, 250 if index == 0 else 150)
            if about or aliases:
                lines.append(f"- {profile.name}{aliases}: {about or 'brak opisu'}")

        if _MEMORY_QUESTION_RE.search(fold(topic)):
            named = [user_id for user_id in people if user_id != str(target_id)]
            lore = await self.memory.search_lore(guild_id, topic, named, limit=6)
        else:
            lore = await self.memory.recall(guild_id, people, topic, limit=3)
        if lore:
            lines.append("wspomnienia z serwera:")
            lines += [f"- [{entry.date}] {entry.text}" for entry in lore]

        if len(lines) > 1:
            lines.insert(0, "CO PAMIĘTASZ (wpleć najwyżej jedną rzecz i tylko gdy pasuje, nie mów że masz notatki):")
        return "\n".join(lines), lore

    async def _compose(
        self,
        channel: Any,
        guild_id: int,
        *,
        target_id: int,
        target_name: str,
        prompt: str,
        message_text: str = "",
        topic: str = "",
        mentioned: dict[int, str] | None = None,
        before_id: int | None = None,
        image_bytes: bytes | None = None,
        temperature: float = 0.85,
    ) -> Draft:
        """Jedyne miejsce, w ktorym powstaje tekst bota na czat."""
        await self._load_history(channel)
        turns = [
            turn
            for turn in self.channel_history[channel.id]
            if before_id is None or turn.message_id < before_id
        ]
        topic = topic or " ".join(turn.content for turn in turns[-4:] if not turn.is_self)

        memory_section, lore = await self._memory_section(
            guild_id, target_id, target_name, list(mentioned or ()), topic
        )
        talk = await self._character_talk(guild_id, channel.id)
        system_prompt = "\n\n".join((
            build_persona(
                message_text, await self.memory.get_hits(guild_id, limit=2), abilities=self._abilities(),
                topic=" ".join((topic, *(turn.content for turn in turns[-4:]))) if message_text else "",
            ),
            *([talk.specimen.note()] if talk is not None else []),
            memory_section,
            *await self._haunt_note(guild_id, message_text),
            *await self._slang_note(guild_id),
            *await self._gif_note(guild_id, channel, message_text),
            "Wiadomości innych mają postać \"nick: tekst\". Ty piszesz sam tekst.",
        ))
        pinged = self.user is not None and self.user.id in (mentioned or {})
        # mem dochodzi nizej, gdy jest z czego go zrobic, a przypomnienia sa tylko po oznaczeniu bota
        hidden = {"make_meme"} if pinged else {"make_meme", *REMINDER_TOOLS}
        tools, spare_tools = self.tools.select(topic, without=hidden) if message_text else ([], [])
        history = build_history(turns)

        context = ToolContext(
            guild_id=guild_id, channel_id=channel.id, target_user_id=target_id, channel=channel, mentioned=mentioned or {},
            message_text=message_text if pinged else "",
        )
        folded = fold(message_text)
        refused = bool(_NO_MEME_RE.search(folded))
        effect_asked = bool(_EFFECT_REQUEST_RE.search(folded)) and not refused
        text_asked = bool(_MEME_REQUEST_RE.search(folded)) and not refused
        meme_asked = text_asked or effect_asked
        if effect_asked:
            context.effect = _wanted_effect(folded)
        blocked = self._meme_blocked(channel)
        if meme_asked and blocked:
            # bez modelu, bo ten potrafi napisac "masz", choc nic nie wyslal
            log.warning("memy: prosba o mema odrzucona: %s", blocked)
            return Draft(text=blocked)
        if message_text and not blocked and (
            meme_asked or _MEME_TOPIC_RE.search(folded) or random.random() < self.config.meme_reply_chance
        ):
            context.chat_image = image_bytes
            named = [str(user_id) for user_id in mentioned or []] + await self.memory.find_people(message_text)
            context.pictures = {
                picture.id: picture
                for picture in await self._meme_pictures(
                    channel, [user_id for user_id in named if self.user is None or user_id != str(self.user.id)]
                    or [str(target_id)], topic, limit=6,
                )
            }
            if meme_asked and not context.pictures and image_bytes is None:
                # puste archiwum: mem na gifie z kranusa, ktory model tez musi zobaczyc
                context.chat_image, image_bytes = await self._kranus_picture(channel)
                context.chat_image_note = "obrazek, który widzisz, sam go wybrałeś, rozmówca go nie wysłał"
                if context.chat_image is None:
                    log.warning("memy: prosba o mema, ale archiwum puste i kranus nie odpowiada")
                    return Draft(text="nie mam z czego zrobić mema, wrzuć jakiś obrazek i poproś jeszcze raz")
        if context.pictures or context.chat_image is not None:
            if meme_asked:
                tools, spare_tools = (
                    [schema for schema in group if schema["function"]["name"] != "send_image"] for group in (tools, spare_tools)
                )
            log.info(
                "memy: narzedzie dla modelu, prosba=%s z_archiwum=%d z_rozmowy=%s",
                meme_asked, len(context.pictures), context.chat_image is not None,
            )
            tools = [*tools, self.tools.schema("make_meme")]
            system_prompt += "\n\n" + self._meme_section(context, meme_asked)
        seen: bytes | None = None
        if image_bytes is not None:
            # model dostaje mniejsza kopie, oryginal zostaje w kontekscie do mema
            try:
                seen = await asyncio.to_thread(thumbnail, image_bytes, _MODEL_IMAGE_SIZE)
            except Exception:
                log.warning("obrazki: nie da sie zmniejszyc obrazka dla modelu", exc_info=True)
                prompt = f"[jest tu obrazek, ale tego obrazka nie da się otworzyć]\n{prompt}"
        token = _tool_context.set(context)
        try:
            if seen is not None:
                reply = await self.llm.analyze_image(
                    system_prompt=system_prompt,
                    user_prompt=prompt,
                    history=history,
                    image_bytes=seen,
                    max_tokens=_REPLY_MAX_TOKENS,
                    tools=tools,
                    spare_tools=spare_tools,
                )
            else:
                reply = await self.llm.generate_reply(
                    model=self.config.groq_chat_model,
                    system_prompt=system_prompt,
                    user_prompt=prompt,
                    history=history,
                    temperature=temperature,
                    max_tokens=_REPLY_MAX_TOKENS,
                    tools=tools,
                    spare_tools=spare_tools,
                )
        except _NO_MODEL:
            # przypomnienie zapisze i potwierdzi sam kod, takze bez modelu
            if not await self._reminders_note(context):
                raise
            reply = ""
        finally:
            _tool_context.reset(token)

        if context.image_url:
            reply = reply.replace(context.image_url, "")
        names = {target_name, *(turn.username for turn in turns if not turn.is_self)}
        text = drop_name_pings(drop_raw_mentions(reply), names)
        text = discord.utils.escape_mentions(text)
        if meme_asked and context.meme is None and not context.image_url and (
            context.chat_image is not None or context.pictures
        ):
            # model zamiast uzyc narzedzia sam napisal tekst, wiec to on trafia na mema
            image_id = 0 if context.chat_image is not None else next(iter(context.pictures))
            animation = "zoom" if "anim" in folded else "brak"
            if effect_asked and not text_asked:
                # prosba o sam efekt: obrazek bez paska, a tekst modelu zostaje komentarzem
                await self._render_into(context, image_id, "", DEFAULT_FONT, animation)
            elif await self._render_into(context, image_id, text, DEFAULT_FONT, animation):
                text = ""
        if context.meme_picture_id:
            await self.gallery.mark_used(context.meme_picture_id)
        if not text and not context.image_url and context.meme is None:
            log.warning("pusta odpowiedz po czyszczeniu, surowa: %r", reply)

        return Draft(
            text=text,
            ping_user_id=target_id if context.ping_used else None,
            image_url="" if context.meme is not None else context.image_url,
            lore=lore,
            meme=context.meme,
            note="\n".join(filter(None, (await self._reminders_note(context), context.found_line))),
            talk=talk,
        )

    async def _mark_lore_used(self, draft: Draft) -> None:
        try:
            await self.memory.mark_used(draft.lore, draft.text)
        except Exception:
            log.exception("teczka: nie udalo sie oznaczyc uzytych wspomnien")

    async def _reply_to_mention(
        self, message: discord.Message, *, voice_session: "VoiceSession | None" = None
    ) -> None:
        guild_id = message.guild.id if message.guild is not None else 0
        content = self._turn_text(message)

        if message.guild is not None and not message.author.bot:
            async def say(text: str) -> None:
                await message.reply(text, mention_author=False)

            if await self._radio_request(message.guild, message.channel, message.author, content, say):
                return
            if await self._poster_request(message, content):
                return

        async with message.channel.typing():
            prompt = f"{message.author.display_name}: {content}"
            topic = content
            image_bytes = await self._first_image_bytes(message)

            referenced = await self._referenced_message(message)
            if referenced is not None:
                quoted = self._turn_text(referenced)
                is_own = self.user is not None and referenced.author.id == self.user.id
                author = "twoją wiadomość" if is_own else f"wiadomość {referenced.author.display_name}"
                if quoted:
                    prompt = f"[odpowiedź na {author}: \"{quoted}\"]\n{prompt}"
                    topic = f"{content} {quoted}"
                # wlasny obrazek tylko do przerobki, np. "przysmaz to" pod memem bota
                if image_bytes is None and (not is_own or _EFFECT_REQUEST_RE.search(fold(content))):
                    image_bytes = await self._first_image_bytes(referenced)

            try:
                draft = await self._compose(
                    message.channel,
                    guild_id,
                    target_id=message.author.id,
                    target_name=message.author.display_name,
                    prompt=f"{prompt}\n{REPLY_REMINDER}",
                    message_text=content,
                    topic=topic,
                    mentioned={user.id: user.display_name for user in message.mentions},
                    before_id=message.id,
                    image_bytes=image_bytes,
                )
            except _NO_MODEL as exc:
                # zaden model nie odpowiedzial; lepiej to powiedziec niz milczec
                log.warning("brak wolnego modelu, odpowiadam zastepczo: %s", str(exc)[:300])
                await message.reply(_BUSY_REPLY, mention_author=False)
                return

        if not draft.text and not draft.image_url and draft.meme is None and not draft.note:
            draft.text, draft.talk = _EMPTY_REPLY, None

        sent = await draft.send(message.reply, mention_author=False)
        await self._character_sent(guild_id, draft, sent)
        await self._mark_lore_used(draft)

        # na glos idzie dokladnie ten sam tekst co na czat
        if voice_session is not None and voice_session.voice_client is not None:
            asyncio.create_task(voice_session.speak(draft.text))

        if not draft.image_url and draft.meme is None:
            await self._maybe_send_image_message(
                message.channel, chance=self.config.image_reply_chance, reply_to=message, topic=content
            )

    async def _random_interruption(self, message: discord.Message) -> None:
        if message.guild is None or message.guild.me is None:
            return
        if not message.channel.permissions_for(message.guild.me).send_messages:
            return

        draft = await self._compose(
            message.channel,
            message.guild.id,
            target_id=message.author.id,
            target_name=message.author.display_name,
            prompt=(
                "[nikt cię nie wołał, ale wtrącasz się do tej rozmowy jednym pełnym zdaniem z konkretną ripostą. "
                "odnieś się do ostatnich wiadomości]"
            ),
            temperature=0.95,
        )
        if not draft.text and not draft.image_url:
            return

        sent = await draft.send(message.channel.send)
        await self._character_sent(message.guild.id, draft, sent)
        await self._mark_lore_used(draft)

        if not draft.image_url:
            await self._maybe_send_image_message(
                message.channel, chance=self.config.image_reply_chance, topic=self._turn_text(message)
            )

    async def _poke(self, channel: Any, guild_id: int, user_id: int, name: str, situation: str) -> bool:
        """Zaczepia kogos z oznaczeniem. Bez tekstu nie wysyla nic, zadnych golych pingow."""
        draft = await self._compose(
            channel,
            guild_id,
            target_id=user_id,
            target_name=name,
            prompt=(
                f"[{situation} zaczep {name} jednym pełnym zdaniem. nawiąż do czegoś konkretnego "
                "z rozmowy albo ze wspomnień, nie pytaj ogólnie co słychać. "
                "nie pisz nicku, oznaczenie doklei się samo]"
            ),
            temperature=0.95,
        )
        if not draft.text:
            return False

        draft.ping_user_id = user_id
        sent = await draft.send(channel.send)
        await self._character_sent(guild_id, draft, sent)
        await self._mark_lore_used(draft)
        return True

    def _normalize_message_content(self, message: discord.Message) -> str:
        content = (message.clean_content or message.content or "").strip()
        return self._replace_numeric_mentions(content, message.guild)

    def _replace_numeric_mentions(self, content: str, guild: discord.Guild | None) -> str:
        if not content:
            return ""
        if guild is None:
            return content

        def _replace(match: re.Match[str]) -> str:
            user_id = match.group(1)
            try:
                member = guild.get_member(int(user_id))
            except Exception:
                member = None
            if member is not None:
                return f"@{member.display_name}({user_id})"
            return f"@{user_id}"

        return _NUMERIC_PING_RE.sub(_replace, content)

    async def _is_reply_to_self(self, message: discord.Message) -> bool:
        if self.user is None:
            return False
        referenced = await self._referenced_message(message)
        return referenced is not None and referenced.author.id == self.user.id
