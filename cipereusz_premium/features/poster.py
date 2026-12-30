"""Plakaty: /plakat albo prosba w rozmowie, a potem poprawki slowami i przyciskami."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import random
import re
import secrets
import time
from dataclasses import asdict, replace
from typing import Any

import discord
from discord.ext import bridge, commands

from .. import poster
from ..jobs import tracked
from ..text import fold
from .common import _ARCHIVE_MAX_BYTES, _BUSY_REPLY, _NO_MODEL, _is_image_attachment

log = logging.getLogger(__name__)

_REQUEST_RE = re.compile(
    r"\b(?:zrob|zrobisz|zrobcie|stworz|wygeneruj|zaprojektuj|machnij|przygotuj|sklej|narysuj|walnij|jeb\w*)(?:ze)?\b.{0,40}?\bplakat(?!ow)",
    re.DOTALL,
)
# nazwa pliku mowi, ktory to plakat i ktora wersja
_FILE_RE = re.compile(r"^plakat-([0-9a-f]{10})-(\d{1,5})\.jpg$")
_BUTTON_BREAK = 3
_MAX_TOKENS = 900
_GONE = "tego plakatu już nie pamiętam, zrób nowy"
_NOTHING_TO_DO = "napisz, co ma być na plakacie, np. „kino babilon, seans Obcy, dziś 20:00, pokój 718”"

_LAYER_NAMES = {"title": "tytuł", "text": "tekst", "extra": "dopisek", "photo": "wklejone zdjęcia"}
_FIELDS = f"""Pola przepisu:
- style: {{styles}}
- title: krótki tytuł wielkimi literami plakatu, do 90 znaków; \\n dzieli na linie
- text: treść zaproszenia, do 600 znaków, każda myśl w osobnej linii
- extra: bardzo krótki dopisek na osobnym elemencie, np. sala i godzina, do 40 znaków; może być pusty
- background: numer zdjęcia na tło, 0 = tło wymyślone przez program
- photos: numery zdjęć do wklejenia na wierzch, najwyżej 4
- background_effect, photo_effect, finish (na cały plakat): {", ".join(poster.EFFECTS)}; "" = wybiera styl
- strength: siła efektów 0.2-2, zwykle 1; perspective: perspektywa napisów 0-2, zwykle 1
- title_font, text_font: {", ".join(f"{name} ({about})" for name, (_file, about) in poster.FONTS.items())}; "" = wybiera styl
- title_color, text_color: "#rrggbb", "" = wybiera styl
- dla elementów {", ".join(f"{key} ({name})" for key, name in _LAYER_NAMES.items())}: <element>_size (0.2-2.5, zwykle 1), \
<element>_x i <element>_y (przesunięcie jako część plakatu, od -0.9 do 0.9; x w prawo, y w dół), \
<element>_angle (dodatkowy obrót w stopniach, plus = w lewo)
- decorations: true albo false, ozdoby stylu"""

_NEW_PROMPT = """Składasz przepis na celowo tandetny, krzykliwy plakat. Odpowiadasz wyłącznie jednym obiektem JSON, bez komentarzy.
{fields}

Zasady:
- Podaj style, title, text i extra. Pozostałe pola tylko wtedy, gdy prośba wyraźnie o nie zahacza.
- Styl z prośby, a gdy nikt go nie podał, pierwszy z listy, który pasuje do treści.
- Daty, godziny, sale, nazwy i nazwiska przepisuj dokładnie. Nie wymyślaj faktów, których nie ma w prośbie.
- Gdy ktoś podał gotowy tekst, użyj go bez zmian. Gdy podał sam temat, dopisz krótkie, sztywno-śmieszne zaproszenie.
- Bez emoji. Polecenia dla ciebie (kolory, style, układ) nie trafiają na plakat."""

_EDIT_PROMPT = """Poprawiasz przepis na plakat według prośby. Odpowiadasz wyłącznie jednym obiektem JSON, bez komentarzy.
{fields}
- shuffle: true, tylko gdy ktoś chce inny układ albo inną wersję

Zasady:
- Zwróć wyłącznie pola, które mają się zmienić, z nowymi wartościami. O reszcie nie wspominaj.
- Zmieniając tekst, zwróć całe pole po zmianie.
- "większe" to około 1.3 razy obecna wartość, "wyżej" to około 0.1 mniej w polu _y.
- Gdy wiadomość nie jest prośbą o zmianę plakatu, tylko zwykłą rozmową, zwróć {{}}."""


def _prompt(template: str) -> str:
    # losowa kolejnosc, zeby bez wskazania stylu nie wychodzil ciagle ten sam
    styles = random.sample(list(poster.STYLES.items()), len(poster.STYLES))
    names = "; ".join(f"{name} ({about})" for name, (about, _draw) in styles)
    return template.format(fields=_FIELDS.format(styles=names))


def _read_json(text: str) -> dict[str, Any]:
    """Pierwszy obiekt JSON z odpowiedzi modelu; pusty, gdy go nie ma."""
    start = text.find("{")
    if start < 0:
        return {}
    try:
        # strict: model wstawia czasem prawdziwe entery w tekstach
        found, _end = json.JSONDecoder(strict=False).raw_decode(text[start:])
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _named_style(text: str) -> str:
    """Styl nazwany wprost, takze odmieniony."""
    words = fold(text).split()
    return next((name for name in poster.STYLES if any(word.startswith(fold(name)[:4]) for word in words)), "")


def _plain_recipe(words: str) -> dict[str, Any]:
    """Bez modelu: pierwsza linia albo pierwszy kawalek do przecinka to tytul, reszta to tekst."""
    title, _, text = words.partition("\n") if "\n" in words else words.partition(",")
    return {"title": title.strip(), "text": "\n".join(part.strip() for part in re.split(r"[\n,]", text) if part.strip())}


def _poster_in(message: Any) -> tuple[str, int] | None:
    for attachment in getattr(message, "attachments", None) or ():
        if found := _FILE_RE.match(attachment.filename):
            return found[1], int(found[2])
    return None


class PosterView(discord.ui.View):
    """Przyciski pod plakatem. Plakat rozpoznaja po nazwie pliku, wiec dzialaja tez po restarcie bota."""

    def __init__(self, bot: Any, *, store: bool = False) -> None:
        super().__init__(timeout=None, store=store)
        self.bot = bot

    @discord.ui.button(label="inny układ", emoji="🎲", style=discord.ButtonStyle.secondary, custom_id="plakat:uklad")
    async def shuffle(self, _button: discord.ui.Button, interaction: discord.Interaction) -> None:
        await self.bot._poster_button(interaction, "uklad")

    @discord.ui.button(label="inny styl", emoji="🎨", style=discord.ButtonStyle.secondary, custom_id="plakat:styl")
    async def style(self, _button: discord.ui.Button, interaction: discord.Interaction) -> None:
        await self.bot._poster_button(interaction, "styl")

    @discord.ui.button(label="mocniej", emoji="🔥", style=discord.ButtonStyle.secondary, custom_id="plakat:mocniej")
    async def stronger(self, _button: discord.ui.Button, interaction: discord.Interaction) -> None:
        await self.bot._poster_button(interaction, "mocniej")

    @discord.ui.button(label="cofnij", emoji="↩️", style=discord.ButtonStyle.secondary, custom_id="plakat:cofnij")
    async def undo(self, _button: discord.ui.Button, interaction: discord.Interaction) -> None:
        await self.bot._poster_button(interaction, "cofnij")


class PosterMixin:
    def _register_poster_commands(self) -> None:
        @self.bridge_command(name="plakat")
        @bridge.bridge_option("opis", str, required=False, default="", description="co ma być na plakacie i jak ma wyglądać")
        @bridge.bridge_option("styl", str, required=False, default="", choices=list(poster.STYLES), description="puste = dobiorę")
        @bridge.bridge_option("zdjecie", discord.Attachment, required=False, default=None, description="na tło, np. plakat filmu albo blok")
        @bridge.bridge_option("zdjecie2", discord.Attachment, required=False, default=None, description="do wklejenia, najlepiej PNG bez tła")
        @bridge.bridge_option("zdjecie3", discord.Attachment, required=False, default=None, description="do wklejenia")
        @commands.cooldown(3, 60, commands.BucketType.user)
        async def plakat(
            ctx: bridge.BridgeContext, *, opis: str = "", styl: str = "", zdjecie: discord.Attachment = None,
            zdjecie2: discord.Attachment = None, zdjecie3: discord.Attachment = None,
        ) -> None:
            """sklada obskurny plakat z opisu i zdjec; potem odpowiedz na niego, co zmienic"""
            if ctx.guild is None:
                await ctx.respond("to dziala tylko na serwerze", ephemeral=True)
                return
            attachments = [zdjecie, zdjecie2, zdjecie3]
            if ctx.message is not None:
                # z prefiksem opis to cala reszta wiadomosci, a zdjecia sa jej zalacznikami
                attachments = ctx.message.attachments
            await ctx.defer()
            await ctx.respond(**await self._poster_new(opis, styl, await self._poster_files(attachments), ctx.author.id, ctx.guild.id))

    async def _poster_files(self, attachments: Any) -> list[bytes]:
        usable = [a for a in attachments if a is not None and _is_image_attachment(a) and a.size <= _ARCHIVE_MAX_BYTES]
        return [await attachment.read() for attachment in usable[:poster.MAX_PICTURES]]

    async def _poster_request(self, message: discord.Message, content: str) -> bool:
        """Prosba o plakat albo o poprawke plakatu, na ktory ktos odpowiada; False, gdy to zwykla rozmowa."""
        referenced = await self._referenced_message(message)
        own = referenced is not None and self.user is not None and referenced.author.id == self.user.id
        current = _poster_in(referenced) if own else None
        if current is None and not _REQUEST_RE.search(fold(content)):
            return False
        async with message.channel.typing():
            files = await self._poster_files(message.attachments)
            if current is not None:
                reply = await self._poster_edit(*current, content, files, message.author.id, message.guild.id)
                if reply is None:
                    return False
            else:
                if referenced is not None:
                    files += await self._poster_files(referenced.attachments)
                    content += f"\n[wiadomość, do której to się odnosi: {referenced.clean_content}]" if referenced.clean_content else ""
                reply = await self._poster_new(content, "", files, message.author.id, message.guild.id)
        text = reply.pop("content")
        await message.reply(text, mention_author=False, **reply)
        return True

    @tracked("składa plakat")
    async def _poster_new(self, words: str, style: str, files: list[bytes], author_id: int, guild_id: int) -> dict[str, Any]:
        words = words.strip()
        if not words:
            return {"content": _NOTHING_TO_DO}
        pictures, broken = await asyncio.to_thread(self._poster_pictures, files)
        cut = [is_cut for _data, is_cut in pictures]
        try:
            answer = _read_json(await self.llm.write_script(
                _prompt(_NEW_PROMPT), f"Prośba:\n{words[:1500]}\n\nZdjęcia: {self._poster_picture_list(cut)}", _MAX_TOKENS,
            ))
        except _NO_MODEL as exc:
            log.warning("plakat: brak modelu, skladam bez niego: %s", str(exc)[:300])
            answer = {}
        if not isinstance(answer.get("title"), str) or not answer["title"].strip():
            answer = {**answer, **_plain_recipe(words)}
        first = poster.Recipe(style=random.choice(list(poster.STYLES)), seed=random.randrange(2**31))
        recipe = poster.assign(first, cut).changed(answer, len(cut))
        if style := style if style in poster.STYLES else _named_style(words) if "style" not in answer else "":
            recipe = replace(recipe, style=style)
        poster_id = secrets.token_hex(5)

        def draw() -> tuple[int, bytes]:
            self.posters.create(poster_id, author_id, guild_id, pictures)
            data = self.posters.render(poster_id, recipe)
            return self.posters.add_version(poster_id, recipe, None), data

        async with self._poster_lock:
            version, data = await asyncio.to_thread(draw)
        return self._poster_message(poster_id, version, recipe, data, "jednego ze zdjęć nie umiem otworzyć" if broken else "")

    @tracked("poprawia plakat")
    async def _poster_edit(
        self, poster_id: str, version: int, words: str, files: list[bytes], author_id: int, guild_id: int
    ) -> dict[str, Any] | None:
        """Nowa wersja plakatu; None, gdy wiadomosc nie byla prosba o zmiane."""
        found = self.posters.get(poster_id, version, guild_id)
        if found is None:
            return {"content": _GONE}
        recipe, _parent = found
        cut = self.posters.cut(poster_id)
        room = poster.MAX_PICTURES - len(cut)
        pictures, broken = await asyncio.to_thread(self._poster_pictures, files[:room])
        fresh = list(range(len(cut) + 1, len(cut) + len(pictures) + 1))
        cut = cut + [is_cut for _data, is_cut in pictures]
        now = {key: value for key, value in asdict(recipe).items() if key != "seed"}
        try:
            answer = _read_json(await self.llm.write_script(
                _prompt(_EDIT_PROMPT),
                f"Obecny przepis:\n{json.dumps(now, ensure_ascii=False)}\n\nZdjęcia: {self._poster_picture_list(cut)}\n"
                + (f"Dodane teraz: {', '.join(map(str, fresh))}\n" if fresh else "") + f"\nProśba:\n{words[:1500]}",
                _MAX_TOKENS,
            ))
        except _NO_MODEL as exc:
            log.warning("plakat: brak modelu do poprawki: %s", str(exc)[:300])
            answer = {"style": style} if (style := _named_style(words)) else {}
            if not answer and not fresh:
                return {"content": _BUSY_REPLY}
        changed = recipe.changed({key: value for key, value in answer.items() if key != "seed"}, len(cut))
        if answer.get("shuffle") is True:
            changed = replace(changed, seed=random.randrange(2**31))
        # dodane zdjecie ma byc widac, nawet gdy model o nim zapomnial
        forgotten = [number for number in fresh if number != changed.background and number not in changed.photos]
        changed = replace(changed, photos=(*forgotten, *changed.photos))
        if changed == recipe:
            return None

        note = f"na plakacie mieści się {poster.MAX_PICTURES} zdjęć" if len(files) > room else ""
        note = "jednego ze zdjęć nie umiem otworzyć" if broken else note
        return await self._poster_save(poster_id, version, changed, note, pictures, author_id)

    async def _poster_save(
        self, poster_id: str, parent: int, recipe: poster.Recipe, note: str = "",
        pictures: list[tuple[bytes, bool]] | None = None, author_id: int = 0,
    ) -> dict[str, Any]:
        def draw() -> tuple[int, bytes]:
            if pictures:
                self.posters.add_pictures(poster_id, author_id, pictures)
            data = self.posters.render(poster_id, recipe)
            return self.posters.add_version(poster_id, recipe, parent), data

        async with self._poster_lock:
            version, data = await asyncio.to_thread(draw)
        return self._poster_message(poster_id, version, recipe, data, note)

    @staticmethod
    def _poster_pictures(files: list[bytes]) -> tuple[list[tuple[bytes, bool]], bool]:
        """Zdjecia gotowe do zapisania i czy ktoregos nie dalo sie otworzyc."""
        pictures = []
        for data in files:
            try:
                pictures.append(poster.prepare(data))
            except Exception:
                log.warning("plakat: nie moge otworzyc zdjecia", exc_info=True)
        return pictures[:poster.MAX_PICTURES], len(pictures) < len(files)

    @staticmethod
    def _poster_picture_list(cut: list[bool]) -> str:
        return ", ".join(f"{number} ({'wycięte, bez tła' if is_cut else 'zwykłe'})" for number, is_cut in enumerate(cut, 1)) or "brak"

    def _poster_message(self, poster_id: str, version: int, recipe: poster.Recipe, data: bytes, note: str = "") -> dict[str, Any]:
        lines = [f"styl: {recipe.style}. odpowiedz na tę wiadomość, co zmienić"] + ([note] if note else [])
        return {
            "content": "\n".join(lines), "view": PosterView(self), "allowed_mentions": discord.AllowedMentions.none(),
            "file": discord.File(io.BytesIO(data), filename=f"plakat-{poster_id}-{version}.jpg"),
        }

    async def _poster_button(self, interaction: discord.Interaction, action: str) -> None:
        now = time.monotonic()
        if now < self._poster_next.get(interaction.channel_id, 0):
            await interaction.response.send_message("spokojnie, za chwilę", ephemeral=True)
            return
        current = _poster_in(interaction.message)
        found = self.posters.get(*current, interaction.guild_id) if current is not None else None
        if found is None:
            await interaction.response.send_message(_GONE, ephemeral=True)
            return
        (poster_id, version), (recipe, parent) = current, found
        if action == "cofnij":
            if parent is None:
                await interaction.response.send_message("to pierwsza wersja, nie ma do czego wracać", ephemeral=True)
                return
            recipe, _older = self.posters.get(poster_id, parent, interaction.guild_id)
        elif action == "mocniej":
            if recipe.strength >= 2 and recipe.finish == "smażenie":
                await interaction.response.send_message("mocniej się już nie da", ephemeral=True)
                return
            recipe = replace(recipe, finish="smażenie") if recipe.strength >= 2 else replace(recipe, strength=min(2.0, recipe.strength * 1.45))
        elif action == "styl":
            recipe = replace(recipe, style=random.choice([name for name in poster.STYLES if name != recipe.style]))
        else:
            recipe = replace(recipe, seed=random.randrange(2**31))
        self._poster_next[interaction.channel_id] = now + _BUTTON_BREAK
        await interaction.response.defer(invisible=False)
        if action == "cofnij":
            async with self._poster_lock:
                data = await asyncio.to_thread(self.posters.render, poster_id, recipe)
            await interaction.followup.send(**self._poster_message(poster_id, parent, recipe, data))
        else:
            await interaction.followup.send(**await self._poster_save(poster_id, version, recipe))
