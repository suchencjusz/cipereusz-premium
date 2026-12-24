"""Narzedzia, ktorych model moze uzyc w rozmowie: oznaczenie, obrazek i mem."""

from __future__ import annotations

from typing import Any

from ..memes import ANIMATIONS, DEFAULT_FONT, EFFECTS, FONTS
from .common import _EFFECT_LIST, _FONT_LIST, _tool_context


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
            name="send_image",
            description="dolacza gif albo obrazek do twojej odpowiedzi, tekst odpowiedzi jest wtedy podpisem",
            trigger=r"\b(?:gif|obraz|zdjec|fotk|foto|mem(?:a|y|em|ow)?\b|wrzuc|wyslij)",
            parameters={
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "enum": ["auto", "kranus", "recent", "url"],
                        "description": "Where to get the image",
                    },
                    "url": {"type": "string", "description": "Direct image URL when source=url"},
                },
                "additionalProperties": False,
            },
        )
        async def send_image(args: dict[str, Any]) -> str:
            context = _tool_context.get()
            if context is None:
                return "no_context"

            source = str(args.get("source", "auto")).strip().lower() or "auto"
            if source == "url":
                url = str(args.get("url", "")).strip()
                if not self._is_image_url(url):
                    return "bad_url"
            else:
                url = await self._pick_image_url(context.guild_id, source=source)
                if not url and source == "recent":
                    url = await self._pick_image_url(context.guild_id, source="kranus")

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
