"""Narzedzia, ktorych model moze uzyc w rozmowie: oznaczenie, obrazek, mem i dane z archiwum czatu."""

from __future__ import annotations

from typing import Any

from ..journeys import DAYS
from ..memes import ANIMATIONS, DEFAULT_FONT, EFFECTS, FONTS
from ..reminders import EXAMPLES
from .common import _EFFECT_LIST, _FONT_LIST, _tool_context
from .reminders import REMIND_TRIGGER

_ARCHIVE_OFF = "archiwum czatu jest wyłączone, więc nie ma z czego policzyć"


class ToolsMixin:
    def _register_tools(self) -> None:
        @self.tools.register(
            name="ping_target",
            short="oznacz rozmówcę teraz",
            trigger=rf"{REMIND_TRIGGER}|\bzaczep",
            description=(
                "Oznacza rozmówcę od razu. "
                "Użyj przy: „oznacz mnie”, „zawołaj mnie”. "
                "Nie do próśb na później."
            ),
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
            short="przypomnienie na później",
            trigger=(
                rf"{REMIND_TRIGGER}|\b(?:napisz|daj|powiedz|odezwij)\b.*\b(?:mi|mnie|nam)\b|\b(?:nie|za)?pamieta"
                r"|\bza\s+(?:\S+\s+)?(?:min|godz|kwadrans|pol|dzien|dni|tydz|tygod|miesi|chwil)|\b(?:jak|gdy|kiedy) (?:bed|wejd|zbier)"
            ),
            description=(
                "Zapisuje przypomnienie z pingiem na później albo na chwilę, gdy na głosowym zbierze się tylu ludzi. "
                "Użyj przy: „za godzinę napisz mi, że obiad”, „krzyknij, jak będą 4 osoby”. "
                "Nie do pytań o przeszłość."
            ),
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
            short="lista i kasowanie przypomnień",
            trigger=r"przypom|\b(?:ustawi|zapisan|zaplanowan|na pozniej|(?:s|wy)?kasuj|usun|anuluj|wywal|odwolaj)",
            description=(
                "Pokazuje albo kasuje przypomnienia rozmówcy. "
                "Użyj przy: „co mam ustawione”, „wywal to o obiedzie”. "
                "Bez numeru najpierw pokaż listę."
            ),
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
            short="kto ile pisze, kiedy, ile razy padło słowo",
            trigger=(
                r"\b(?:statyst|(?:naj)*aktywn|najwiecej|najmniej|najbardziej|najczesciej|ile\b|jak czesto|pis(?:ze|al|za)|napisa"
                r"|(?:na|roz)?(?:wij|gad)|spam|slow[oa]|o ktorej|godzin|wiadomosci|dym|czat|zyje)"
            ),
            description=(
                "Liczy, kto ile pisze, o której i jak często pada słowo. "
                "Użyj przy: „kto tu najwięcej nawija”, „o której żyjemy”. "
                "Pytania o ludzi stąd sprawdzaj tutaj, nie w internecie."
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
            name="glosowy",
            short="kto ile siedzi na głosowym",
            trigger=r"\b(?:glosow|kanal|voice|siedz|(?:prze|po)siad|posiedz|kisn|kisi|(?:po)?gada|z kim\b|csv|html)",
            description=(
                "Mówi, kto ile siedzi na głosowym, kto z kim, kto jest tam teraz i jakie są rekordy. "
                "Użyj przy: „kto najwięcej przesiaduje na głosowym”, „z kim gada Zenek”. "
                "Nie do pytań o pisanie."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "osoba": {"type": "string", "description": "nick, gdy pytanie jest o jedna osobe; o siebie pyta rozmowca"},
                    "dni": {"type": "integer", "description": "ile ostatnich dni, 1 to dzisiaj, 0 to wszystko"},
                    "plik": {"type": "string", "enum": ["html", "csv"], "description": "tylko gdy ktos prosi o plik; html ma wykresy"},
                },
                "additionalProperties": False,
            },
        )
        async def glosowy(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.voicelog.is_open:
                return "dziennik głosowego jest wyłączony"
            try:
                days = int(args.get("dni") or 0)
            except (TypeError, ValueError):
                days = 0
            return await self._voicelog_answer(
                context, str(args.get("osoba") or ""), days, str(args.get("plik") or "")
            )

        @self.tools.register(
            name="sejsmograf",
            short="wybuchy pisania i trzęsienia ziemi",
            trigger=r"\b(?:sejsmo|wstrzas|(?:za)?trzes|trzesl|epicentr|magnitud|dym|wybuch|gorac|awantur|inb)",
            description=(
                "Pokazuje nagłe wybuchy pisania z ostatniej doby i prawdziwe trzęsienia ziemi. "
                "Użyj przy: „trzęsło dzisiaj?”, „kiedy był największy dym”."
            ),
        )
        async def sejsmograf(_args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.archive.is_open:
                return _ARCHIVE_OFF
            return await self._seismo_facts(context.guild_id, context.channel)

        @self.tools.register(
            name="echo_glosowego",
            description=(
                "Sprawdza, czy posiadówka na głosowym nakręca następne, czy zabawa gaśnie. "
                "Użyj przy: „nakręcamy się na głosowym?”. "
                "Nie do pytań, kto ile siedzi."
            ),
            short="czy posiadówki się nakręcają",
            trigger=r"\b(?:glosow|posiadow|posied|nakrec|echo)",
        )
        async def echo_glosowego(_args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.archive.is_open:
                return _ARCHIVE_OFF
            return await self._echo_facts(context.guild_id)

        @self.tools.register(
            name="duch",
            short="dawny dzień podobny do dziś",
            trigger=r"\b(?:duch|seans|wywolaj|(?:podobn|dawn|tak)\w* (?:dzien|dni))",
            description=(
                "Znajduje dawny dzień czatu podobny do dzisiejszego i mówi, co było potem. "
                "Użyj przy: „wywołaj ducha”, „był już taki dzień?”."
            ),
        )
        async def duch(_args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.archive.is_open:
                return _ARCHIVE_OFF
            return await self._seance_facts(context.guild_id, context.channel)

        @self.tools.register(
            name="szukaj_rozmowy",
            short="znajdź dawną rozmowę na czacie",
            trigger=(
                r"\b(?:kiedy|pamietasz|gadali|rozmawiali|pisali|mowili|klocili|smiali|wspominal|(?:kto|co|ktos)\b.*\b(?:pisal|mowil|chwalil|zalil))"
                r"|\b(?:znajdz|poszukaj|odszukaj)\b.*\b(?:rozmow|wiadomosc|czat|jak)"
            ),
            description=(
                "Znajduje dawną rozmowę z tego czatu po sensie, nawet gdy padły inne słowa. "
                "Użyj przy: „kiedy kłóciliśmy się o pizzę”, „kto się chwalił nową robotą”. "
                "Nie do liczenia ani do pytań o świat."
            ),
            parameters={
                "type": "object",
                "properties": {"pytanie": {"type": "string", "description": "o czym byla rozmowa, pelnym zdaniem"}},
                "required": ["pytanie"],
                "additionalProperties": False,
            },
        )
        async def szukaj_rozmowy(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            return await self._search_facts(context, str(args.get("pytanie") or ""))

        @self.tools.register(
            name="epidemia",
            short="kto zaczął używać słowa",
            trigger=(
                r"\b(?:epidemi|slow[oa]|slowk|wymysl|zaraz|rozprzestrz|rozniosl|wziel[oai]"
                r"|(?:kto|od kogo)\b.*\b(?:pierwsz|zacz))|\bpierwsz\w* (?:uzyl|napisal|powiedzial)|\bskad\b"
            ),
            description=(
                "Sprawdza, kto pierwszy użył słowa na czacie i jak przeszło na kolejne osoby i kanały. "
                "Użyj przy: „kto wymyślił essa”, „od kogo się wzięło to słowo”. "
                "Nie do pytań, co słowo znaczy ani ile razy padło."
            ),
            parameters={
                "type": "object",
                "properties": {"slowo": {"type": "string", "description": "jedno slowo"}},
                "required": ["slowo"],
                "additionalProperties": False,
            },
        )
        async def epidemia(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.archive.is_open:
                return _ARCHIVE_OFF
            return await self._epidemic_facts(context, str(args.get("slowo") or ""))

        @self.tools.register(
            name="symbioza",
            short="co i kto trzyma się razem albo mija",
            trigger=(
                r"\b(?:symbio|alergi|unika|mija|laczy|kojarz|naduzyw|trzyma|kumpl|pasuje|w parze|obok|"
                r"z kim|z jakimi slow)"
            ),
            description=(
                "Sprawdza, które słowa padają obok danego słowa i kto go nadużywa albo unika, a bez słowa: kto z kim pisze na czacie, a kto się mija. "
                "Użyj przy: „z czym się u nas łączy kebab”, „kto z kim tu najczęściej pisze”. "
                "Nie do pytań o głosowy, ani kto słowo wymyślił."
            ),
            parameters={
                "type": "object",
                "properties": {"slowo": {"type": "string", "description": "jedno slowo; puste, gdy pytanie jest o pary osob"}},
                "additionalProperties": False,
            },
        )
        async def symbioza(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.archive.is_open:
                return _ARCHIVE_OFF
            return await self._symbiosis_facts(context, str(args.get("slowo") or ""))

        @self.tools.register(
            name="wzor",
            short="co pada zaraz po danym słowie",
            trigger=r"\b(?:lancuch|po slow|nastepn\w* slow|zaraz po|dalej po|konczy(?:my|cie)? zdani)",
            description=(
                "Rysuje, jakie słowa ludzie na czacie zwykle piszą zaraz po danym słowie i co dalej. "
                "Użyj przy: „co zwykle piszemy po słowie kebab”, „jakie słowo pada zaraz po idę”. "
                "Nie do pytań, co pada gdzieś obok słowa ani ile razy padło."
            ),
            parameters={
                "type": "object",
                "properties": {"slowo": {"type": "string", "description": "jedno slowo"}},
                "required": ["slowo"],
                "additionalProperties": False,
            },
        )
        async def wzor(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.archive.is_open:
                return _ARCHIVE_OFF
            return await self._chain_facts(context, str(args.get("slowo") or ""))

        @self.tools.register(
            name="wedrowki",
            short="między którymi kanałami ludzie skaczą",
            trigger=r"\b(?:wedrow|przeskak|przeskok|skacz|skaka|szlak|dokad|kanal|(?:prze|u)ciek|przechodz|przenos)",
            description=(
                "Rysuje mapę, z którego kanału tekstowego na który ludzie przeskakują i o jakiej porze. "
                "Użyj przy: „gdzie ludzie idą z ogólnego”, „po jakich kanałach skacze Zenek”. "
                "Nie do pytań o głosowy."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "osoba": {"type": "string", "description": "nick, gdy pytanie jest o jedna osobe; o siebie pyta rozmowca"},
                    "dni": {"type": "integer", "description": f"ile ostatnich dni, 0 to cale archiwum, zwykle {DAYS}"},
                },
                "additionalProperties": False,
            },
        )
        async def wedrowki(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.archive.is_open:
                return _ARCHIVE_OFF
            try:
                days = int(args.get("dni", DAYS))
            except (TypeError, ValueError):
                days = DAYS
            return await self._journeys_facts(context, str(args.get("osoba") or ""), days)

        @self.tools.register(
            name="ewolucja",
            short="ewolucja obrazków",
            trigger=r"\b(?:ewoluc|mutant|mutac|pokolen|skrzyzow|krzyzow|glosow|glosach|obraz)",
            description=(
                "Mówi, jak idzie ewolucja obrazków: które pokolenie, kto prowadzi w głosach i z czyich obrazków powstał. "
                "Użyj przy: „jak tam ewolucja”, „który mutant wygrywa”. "
                "Nowej nie zaczyna, od tego jest komenda /ewolucja."
            ),
        )
        async def ewolucja(_args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None or getattr(context.channel, "guild", None) is None:
                return "to dziala tylko na serwerze"
            if not self.gallery.is_open:
                return "archiwum obrazków jest wyłączone"
            return await self._evolution_facts(context.channel)

        @self.tools.register(
            name="send_image",
            short="wyślij obrazek albo gif",
            trigger=r"\b(?:gif|obraz|zdjec|fot[koe]|mem|wrzuc|wyslij|pokaz|zapoda|daj|dawaj|smieszn|kot)",
            description=(
                "Wysyła gotowy obrazek z serwera albo losowy gif. "
                "Użyj przy: „pokaż jakiegoś kota”, „zapodaj coś śmiesznego”. "
                "Nie do robienia nowych memów."
            ),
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
                "Robi mema: twój tekst nad obrazkiem, z animacją albo efektem. "
                "Użyj przy: „zrób z tego mema”, „przerób to”. "
                "Font dobierz do nastroju. "
                "Z efektem tekst może być pusty."
            ),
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
