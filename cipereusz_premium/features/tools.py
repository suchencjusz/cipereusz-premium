"""Narzedzia, ktorych model moze uzyc w rozmowie: oznaczenie, obrazek, mem i dane z archiwum czatu."""

from __future__ import annotations

from typing import Any

from ..memes import ANIMATIONS, DEFAULT_FONT, EFFECTS, FONTS
from ..reminders import EXAMPLES
from .common import _EFFECT_LIST, _FONT_LIST, _tool_context
from .reminders import REMIND_TRIGGER

_ARCHIVE_OFF = "archiwum czatu jest wyłączone, więc nie ma z czego policzyć"


class ToolsMixin:
    def _register_tools(self) -> None:
        @self.tools.register(
            name="ping_target",
            description="oznacza rozmowce w twojej odpowiedzi, sam tekst i tak musisz napisac",
            trigger=r"\b(?:oznacz|pingn|pinguj|zawolaj)",
            parameters={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        )
        async def ping_target(_args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None:
                return "no_context"
            context.ping_used = True
            return "ok, oznaczenie doklei sie samo, teraz napisz tekst"

        @self.tools.register(
            name="przypomnij",
            description=(
                "zapisuje przypomnienie: bot sam oznaczy osobe o danej porze albo gdy na kanale glosowym zbierze sie tylu "
                "ludzi. tylko gdy rozmowca prosi o cos na pozniej"
            ),
            trigger=REMIND_TRIGGER,
            parameters={
                "type": "object",
                "properties": {
                    "kiedy": {"type": "string", "description": f"slowa rozmowcy, w formie jak: {EXAMPLES}"},
                    "kogo": {"type": "string", "description": "nick osoby do oznaczenia, puste = sam rozmowca"},
                    "co": {"type": "string", "description": "o czym przypomniec, krotko"},
                },
                "required": ["kiedy"],
                "additionalProperties": False,
            },
        )
        async def przypomnij(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            return await self._reminder_from_chat(
                context, str(args.get("kogo") or ""), str(args.get("kiedy") or ""), str(args.get("co") or "")
            )

        @self.tools.register(
            name="lista_przypomnien",
            description="pokazuje zapisane przypomnienia rozmowcy albo kasuje jedno; bez numeru najpierw pokaz liste",
            trigger=r"\bprzypomnien",
            parameters={
                "type": "object",
                "properties": {"usun": {"type": "integer", "description": "numer do skasowania, tylko gdy rozmowca chce skasowac"}},
                "additionalProperties": False,
            },
        )
        async def lista_przypomnien(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            try:
                # modele wpisuja 0 zamiast pominac pole, a numery sa od 1
                delete_id = int(args.get("usun") or 0) or None
            except (TypeError, ValueError):
                return "numer musi byc liczba"
            return await self._own_reminders(context, delete_id)

        @self.tools.register(
            name="statystyki_czatu",
            description=(
                "statystyki TEGO czatu z archiwum: kto ile pisze, o ktorej godzinie, jak czesto pada slowo. "
                "pytania o ludzi stad sprawdzaj tutaj, nie w internecie"
            ),
            trigger=(
                r"\b(?:statyst|kto\s+(?:\w+\s+){0,3}(?:pisze|pisal|napisal|spam|gada)|(?:naj)*aktywn"
                r"|najwiecej\s+(?:\w+\s+){0,2}(?:pisz|spam|gada|wiadomosci)"
                r"|ile\s+(?:\w+\s+){0,3}(?:pisz|pisal|napisa|wiadomosci|pada|padl)"
                r"|(?:jak czesto|ile razy)\s+(?:\w+\s+){0,4}(?:pisz|napisa|mowi|uzyw|slow))"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "co": {"type": "string", "enum": ["ludzie", "godziny", "slowo"]},
                    "slowo": {"type": "string", "description": "jedno slowo, tylko dla co=slowo"},
                    "osoba": {"type": "string", "description": "nick, gdy pytanie jest o jedna osobe; o siebie pyta rozmowca"},
                    "dni": {"type": "integer", "description": "ile ostatnich dni, 1 to dzisiaj, 0 to cale archiwum"},
                },
                "required": ["co"],
                "additionalProperties": False,
            },
        )
        async def statystyki_czatu(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.archive.is_open:
                return _ARCHIVE_OFF
            try:
                days = int(args.get("dni") or 0)
            except (TypeError, ValueError):
                days = 0
            return await self._chat_stats(
                context.guild_id, context.channel, str(args.get("co", "ludzie")),
                word=str(args.get("slowo") or ""), person=str(args.get("osoba") or ""), days=days,
            )

        @self.tools.register(
            name="sejsmograf",
            description="wstrzasy tego czatu z ostatniej doby (nagle wybuchy pisania) i prawdziwe trzesienia ziemi",
            trigger=r"\b(?:sejsmo|wstrzas|trzesien|epicentr|magnitud)",
        )
        async def sejsmograf(_args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.archive.is_open:
                return _ARCHIVE_OFF
            return await self._seismo_facts(context.guild_id, context.channel)

        @self.tools.register(
            name="duch",
            description="duch czatu: dawny dzien najbardziej podobny do dzisiejszego i co wtedy bylo potem",
            trigger=r"\b(?:duch(?:a|em|owi|u|y|ow)?\b|seans|(?:podobn|dawn)\w* (?:dzien|dni))",
        )
        async def duch(_args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.archive.is_open:
                return _ARCHIVE_OFF
            return await self._seance_facts(context.guild_id, context.channel)

        @self.tools.register(
            name="send_image",
            description=(
                "dolacza obrazek wrzucony kiedys na serwer albo losowy gif do twojej odpowiedzi, "
                "tekst odpowiedzi jest wtedy podpisem"
            ),
            trigger=r"\b(?:gif|obraz|zdjec|fotk|foto|mem(?:a|y|em|ow)?\b|wrzuc|wyslij)",
            parameters={
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "enum": ["archiwum", "kranus", "url"],
                        "description": "archiwum = obrazki z tego serwera (domyslnie), kranus = losowy gif",
                    },
                    "topic": {"type": "string", "description": "kto albo co ma byc na obrazku z archiwum"},
                    "url": {"type": "string", "description": "Direct image URL when source=url"},
                },
                "additionalProperties": False,
            },
        )
        async def send_image(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None:
                return "no_context"

            source = str(args.get("source", "")).strip().lower() or "archiwum"
            if source == "url":
                url = str(args.get("url", "")).strip()
                if not self._is_image_url(url):
                    return "bad_url"
            else:
                found = None
                if source != "kranus":
                    found = await self._archive_file(context.channel, str(args.get("topic", "")))
                if found is not None:
                    picture, context.meme = found
                    context.meme_picture_id = picture.id
                    return f"ok, doklei sie sam ten obrazek: {picture.about}. teraz napisz krotki podpis"
                url = await self._pick_image_url()

            if not url:
                return "nie ma zadnego obrazka i nic sie nie wysle, powiedz to wprost"

            context.image_url = url
            return "ok, obrazek doklei sie sam, teraz napisz krotki podpis bez linku"

        @self.tools.register(
            name="make_meme",
            description=(
                "robi mema: twoj tekst na bialym pasku nad wybranym obrazkiem i wysyla go. "
                "dobierz font do nastroju, a jak chcesz, to animuj albo przysmaz efektem. "
                "z efektem tekst moze byc pusty, wtedy idzie sam przerobiony obrazek"
            ),
            # decyduje _compose, bo potrzebna jest lista obrazkow
            trigger=r"(?!)",
            parameters={
                "type": "object",
                "properties": {
                    "image_id": {"type": "integer", "description": "numer obrazka z listy"},
                    "text": {"type": "string", "description": "tekst na gore, najwyzej 12 slow, bez emoji"},
                    "font": {"type": "string", "enum": list(FONTS), "description": _FONT_LIST},
                    "animation": {"type": "string", "enum": list(ANIMATIONS)},
                    "effect": {"type": "string", "enum": list(EFFECTS), "description": _EFFECT_LIST},
                },
                "required": ["image_id", "text"],
                "additionalProperties": False,
            },
        )
        async def make_meme(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None:
                return "no_context"
            try:
                image_id = int(args.get("image_id", 0))
            except (TypeError, ValueError):
                image_id = 0
            made = await self._render_into(
                context, image_id, str(args.get("text", "")),
                str(args.get("font", DEFAULT_FONT)), str(args.get("animation", "brak")), str(args.get("effect", "brak")),
            )
            if not made:
                return "nie wyszlo, sprawdz numer obrazka i tekst"
            return "ok, mem doklei sie sam, teraz napisz najwyzej krotki komentarz i nie powtarzaj tekstu z mema"
