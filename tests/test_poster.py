import io
import json
import os
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    from discord.ext.commands.view import StringView
    from PIL import Image

    from cipereusz_premium import poster
    from cipereusz_premium.features import poster as feature
    from cipereusz_premium.llm import NoModelError
    from cipereusz_premium.memes import _FONT_DIR
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests import test_bot
from tests.test_bot import BOT, GUILD, KLAKSON, ZENOBI, FakeChannel, make_message
from tests.test_wreck import attachment

FULL = poster.Recipe(
    title="kino babilon", text="zapraszamy na seans\nObcy\ndziś 20:00, pokój 718", extra="pokój 718\n20:00", background=1, photos=(2, 3),
)


def photo(size: tuple[int, int] = (300, 200)) -> Image.Image:
    return Image.merge("RGB", [Image.effect_noise(size, spread) for spread in (30, 60, 90)])


def cutout() -> Image.Image:
    picture = Image.new("RGBA", (120, 90))
    picture.paste((255, 0, 0, 255), (30, 20, 90, 70))
    return picture


def encoded(picture: Image.Image) -> bytes:
    buffer = io.BytesIO()
    picture.save(buffer, "PNG")
    return buffer.getvalue()


def difference(first: bytes, second: bytes) -> float:
    small = [Image.open(io.BytesIO(data)).convert("L").resize((40, 56)) for data in (first, second)]
    return sum(abs(a - b) for a, b in zip(*(picture.tobytes() for picture in small))) / (40 * 56)


class TestRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pictures = [photo(), photo((90, 260)), cutout()]

    def test_every_style_repeats_itself_and_varies_with_the_seed(self) -> None:
        for name in poster.STYLES:
            with self.subTest(name):
                recipe = replace(FULL, style=name, seed=1)
                first = poster.render(recipe, self.pictures)
                # ziarno smazenia jest za kazdym razem inne
                self.assertLess(difference(first, poster.render(recipe, self.pictures)), 1)
                others = [poster.render(replace(recipe, seed=seed), self.pictures) for seed in (2, 3)]
                self.assertGreater(min(difference(first, other) for other in others), 4)

    def test_every_style_survives_odd_content(self) -> None:
        long = "Nadzwyczajnie-długie-słowo-bez-spacji-na-plakacie " * 12
        cases = {
            "empty": poster.Recipe(),
            "long": poster.Recipe().changed({"title": long, "text": long, "extra": long, "photos": [1, 2, 3]}, 3),
            "extremes": replace(FULL, **{key: high for key, (_low, high) in poster._RANGES.items()}),
            "other extremes": replace(FULL, title="a\nb\nc\nd\ne\nf", text="x\n\n" * 90, **{key: low for key, (low, _high) in poster._RANGES.items()}, decorations=False),
        }
        for name in poster.STYLES:
            for case, recipe in cases.items():
                with self.subTest(style=name, case=case):
                    self.assertGreater(len(poster.render(replace(recipe, style=name), self.pictures)), 5000)

    def test_a_correction_moves_only_its_own_element(self) -> None:
        # tytul bez wplywu na dol plakatu, gdzie sa karta i kartka
        for change in ({"title_size": 0.5}, {"title_color": "#00ff00"}, {"title_font": "wąski"}):
            with self.subTest(change):
                recipe = replace(FULL, style="ksero", seed=5)
                before, after = (Image.open(io.BytesIO(poster.render(r, self.pictures))) for r in (recipe, replace(recipe, **change)))
                bottom = (0, 1900, poster.W, poster.H)
                self.assertNotEqual(before.tobytes(), after.tobytes())
                self.assertLess(difference(encoded(before.crop(bottom)), encoded(after.crop(bottom))), 1)

    def test_every_effect_works_and_keeps_transparency(self) -> None:
        board = poster.Board(poster.Recipe(), [])
        for name in poster.EFFECTS:
            with self.subTest(name):
                changed = board.effect(cutout(), name, "", "x")
                self.assertEqual((changed.mode, changed.size), ("RGBA", (120, 90)))
                self.assertEqual(changed.getchannel("A").getextrema(), (0, 255))

    def test_fonts_have_polish_letters_and_licences(self) -> None:
        for name, (file, _about) in poster.FONTS.items():
            with self.subTest(name):
                font = poster.load_font(name, 60)
                missing = font.getmask("\uffff").getbbox(), bytes(font.getmask("\uffff"))
                for char in "ąćęłńóśźżĄĆĘŁŃÓŚŹŻ0:":
                    self.assertNotEqual((font.getmask(char).getbbox(), bytes(font.getmask(char))), missing, char)
                self.assertTrue(list(_FONT_DIR.glob(f"{Path(file).stem}-*.txt")))


class TestRecipe(unittest.TestCase):
    def test_nonsense_from_the_model_changes_nothing(self) -> None:
        nonsense = {
            "style": "nie ma", "title": 5, "title_size": "duży", "strength": True, "text_x": float("nan"), "title_color": "ładny",
            "background": 9, "photos": "1", "decorations": "nie", "title_font": ["neon"], "nieznane": 1, "seed": "x",
        }
        self.assertEqual(FULL.changed(nonsense, 3), FULL)

    def test_values_are_clamped(self) -> None:
        changed = FULL.changed({"title_size": 99, "photo_x": -5, "photos": [2, 2, 7, 1], "title": "A 😀\nB", "style": "okup"}, 3)
        self.assertEqual((changed.title_size, changed.photo_x, changed.photos, changed.title, changed.style), (2.5, -0.9, (2, 1), "A\nB", "okup"))

    def test_first_ordinary_photo_is_the_background(self) -> None:
        for cut, background, photos in (([], 0, ()), ([True, False, False], 2, (1, 3)), ([True], 0, (1,))):
            with self.subTest(cut):
                recipe = poster.assign(poster.Recipe(), cut)
                self.assertEqual((recipe.background, recipe.photos), (background, photos))

    def test_prepare_recognises_cutouts(self) -> None:
        data, is_cut = poster.prepare(encoded(cutout()))
        self.assertEqual((is_cut, Image.open(io.BytesIO(data)).size), (True, (60, 50)))
        self.assertFalse(poster.prepare(encoded(photo((3000, 100))))[1])


class TestStore(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.posters = poster.Posters(Path(directory.name) / "plakaty", keep=2)

    def test_versions_survive_restart_and_stay_on_their_server(self) -> None:
        self.posters.create("a", 10, 1, [poster.prepare(encoded(photo()))] * 3)
        self.assertEqual(self.posters.add_version("a", FULL, None), 0)
        self.assertEqual(self.posters.add_version("a", replace(FULL, style="okup"), 0), 1)
        fresh = poster.Posters(self.posters.directory)
        self.assertEqual(fresh.get("a", 0, 1), (FULL, None))
        self.assertEqual(fresh.get("a", 1, 1), (replace(FULL, style="okup"), 0))
        self.assertEqual([fresh.get("a", 0, 2), fresh.get("a", 2, 1), fresh.get("b", 0, 1)], [None] * 3)

    def test_old_ones_are_pruned_and_people_forgotten(self) -> None:
        self.assertEqual(self.posters.forget_user(10), 0)
        for age, name in enumerate("abc"):
            self.posters.create(name, 20, 1, [])
            os.utime(self.posters.directory / name, (age, age))
        self.assertEqual({path.name for path in self.posters.directory.iterdir()}, {"b", "c"})
        # czyjes zdjecie na cudzym plakacie tez znika
        self.posters.add_pictures("b", 10, [(b"x", False)])
        self.assertEqual(self.posters.forget_user(10), 1)
        self.assertEqual({path.name for path in self.posters.directory.iterdir()}, {"c"})


class TestFeature(unittest.IsolatedAsyncioTestCase):
    _create = test_bot.TestBot._create

    async def asyncSetUp(self) -> None:
        await test_bot.TestBot.asyncSetUp(self)
        self.script = self.bot.llm.write_script = mock.AsyncMock()
        self.channel = FakeChannel(5)

    def answer(self, **fields) -> None:
        self.script.return_value = f"Proszę:\n```json\n{json.dumps(fields)}\n```"

    def message(self, content: str, *files: bytes, reply_to: object = None) -> SimpleNamespace:
        reference = SimpleNamespace(message_id=1, resolved=None) if reply_to is not None else None
        if reply_to is not None:
            self.channel.fetch_message = mock.AsyncMock(return_value=reply_to)
        return make_message(
            2, ZENOBI, content, self.channel, reference=reference, reply=mock.AsyncMock(), attachments=[attachment(data) for data in files],
        )

    async def ask(self, content: str, *files: bytes, reply_to: object = None) -> dict | None:
        message = self.message(content, *files, reply_to=reply_to)
        if not await self.bot._poster_request(message, content):
            message.reply.assert_not_awaited()
            return None
        message.reply.assert_awaited_once()
        return {"content": message.reply.await_args.args[0], **message.reply.await_args.kwargs}

    def sent(self, reply: dict) -> SimpleNamespace:
        """Wiadomosc bota z plakatem, na ktora mozna odpowiedziec."""
        name = reply["file"].filename
        return make_message(1, BOT, reply["content"], self.channel, attachments=[attachment(b"", filename=name)])

    def recipe(self, reply: dict) -> poster.Recipe:
        return self.bot.posters.get(*feature._poster_in(self.sent(reply)), GUILD)[0]

    async def test_request_and_correction_in_words(self) -> None:
        self.answer(style="blok", title="kino babilon", text="Obcy\n20:00", extra="718")
        first = await self.ask("cipek zrób plakat na seans Obcy", encoded(photo()), encoded(cutout()))
        recipe = self.recipe(first)
        self.assertEqual((recipe.style, recipe.title, recipe.background, recipe.photos), ("blok", "kino babilon", 1, (2,)))
        self.assertIn("1 (zwykłe), 2 (wycięte, bez tła)", self.script.await_args.args[1])

        self.answer(title_size=1.3)
        second = await self.ask("większy tytuł", reply_to=self.sent(first))
        self.assertEqual(self.recipe(second), replace(recipe, title_size=1.3))

        # nowe zdjecie trafia na plakat, nawet gdy model je pominal
        self.answer()
        third = await self.ask("i jeszcze to", encoded(photo()), reply_to=self.sent(second))
        self.assertEqual(self.recipe(third).photos, (3, 2))

        self.answer(shuffle=True)
        fourth = await self.ask("inny układ", reply_to=self.sent(third))
        self.assertEqual(replace(self.recipe(fourth), seed=0), replace(self.recipe(third), seed=0))
        self.assertNotEqual(self.recipe(fourth).seed, self.recipe(third).seed)

    async def test_ordinary_talk_is_left_alone(self) -> None:
        for content in ("kto zrobił ten plakat", "ładny plakat", "zrób kawę", "zrób z tego mema"):
            with self.subTest(content):
                self.assertIsNone(await self.ask(content))
        self.script.assert_not_awaited()
        self.answer(style="okup")
        first = await self.ask("zrób mi jakiś plakat")
        self.answer()
        self.assertIsNone(await self.ask("haha dobre", reply_to=self.sent(first)))

    async def test_mention_reaches_the_poster(self) -> None:
        self.answer(style="ksero", title="x")
        message = self.message("cipek zrób plakat x")
        await self.bot._reply_to_mention(message)
        self.assertRegex(message.reply.await_args.kwargs["file"].filename, feature._FILE_RE)
        self.assertEqual(self.requests, [])

    async def test_works_without_a_model(self) -> None:
        self.script.side_effect = NoModelError("brak")
        with self.assertLogs(feature.log, "WARNING"):
            reply = await self.bot._poster_new("kino babilon, Obcy, 20:00", "okup", [], 10, GUILD)
            recipe = self.recipe(reply)
            self.assertEqual((recipe.style, recipe.title, recipe.text), ("okup", "kino babilon", "Obcy\n20:00"))
            changed = await self.ask("daj w stylu ksera", reply_to=self.sent(reply))
            self.assertEqual(self.recipe(changed).style, "ksero")
            self.assertEqual((await self.ask("większe", reply_to=self.sent(reply)))["content"], feature._BUSY_REPLY)

    async def test_command_with_and_without_prefix(self) -> None:
        self.answer(style="seans", title="x")
        base = dict(guild=self.channel.guild, author=ZENOBI, defer=mock.AsyncMock())
        command = self.bot.get_command("plakat")
        slash = SimpleNamespace(**base, message=None, respond=mock.AsyncMock())
        await command.callback(slash, opis="opis", styl="okup", zdjecie=attachment(encoded(photo())), zdjecie3=attachment(b"to nie obrazek"))
        reply = slash.respond.await_args.kwargs
        self.assertEqual((self.recipe(reply).style, self.recipe(reply).background), ("okup", 1))
        self.assertIn("nie umiem otworzyć", reply["content"])

        view = StringView("kino babilon „Obcy” dziś")
        prefix = SimpleNamespace(
            **base, message=self.message("!plakat …", encoded(photo())), respond=mock.AsyncMock(), view=view, bot=self.bot, command=command,
        )
        await command._parse_arguments(prefix)
        await command.callback(*prefix.args, **prefix.kwargs)
        self.assertIn("Prośba:\nkino babilon „Obcy” dziś", self.script.await_args.args[1])
        self.assertEqual(self.recipe(prefix.respond.await_args.kwargs).background, 1)

        empty = SimpleNamespace(**base, message=self.message("!plakat"), respond=mock.AsyncMock())
        await command.callback(empty)
        self.assertEqual(empty.respond.await_args.kwargs, {"content": feature._NOTHING_TO_DO})

    async def press(self, reply: dict, action: str, guild_id: int = GUILD) -> dict | str:
        self.bot._poster_next.clear()
        interaction = SimpleNamespace(
            channel_id=5, guild_id=guild_id, message=self.sent(reply), followup=SimpleNamespace(send=mock.AsyncMock()),
            response=SimpleNamespace(defer=mock.AsyncMock(), send_message=mock.AsyncMock()),
        )
        await self.bot._poster_button(interaction, action)
        if interaction.followup.send.await_args is None:
            return interaction.response.send_message.await_args.args[0]
        return interaction.followup.send.await_args.kwargs

    async def test_buttons(self) -> None:
        self.answer(style="blok", title="x")
        first = await self.ask("zrób plakat")
        start = self.recipe(first)
        self.assertIn("pierwsza wersja", await self.press(first, "cofnij"))
        shuffled = await self.press(first, "uklad")
        self.assertEqual({key for key, value in asdict(self.recipe(shuffled)).items() if value != asdict(start)[key]}, {"seed"})
        restyled = await self.press(shuffled, "styl")
        self.assertNotEqual(self.recipe(restyled).style, "blok")
        self.assertEqual((await self.press(restyled, "cofnij"))["file"].filename, shuffled["file"].filename)
        stronger = first
        for _ in range(3):
            stronger = await self.press(stronger, "mocniej")
        self.assertEqual((self.recipe(stronger).strength, self.recipe(stronger).finish), (2, "smażenie"))
        self.assertIn("nie da", await self.press(stronger, "mocniej"))
        self.assertEqual(await self.press(first, "uklad", guild_id=999), feature._GONE)

    async def test_buttons_work_after_restart(self) -> None:
        self.bot.add_view(feature.PosterView(self.bot, store=True))
        self.assertTrue(self.bot.persistent_views)

    async def test_forgetting_a_person_removes_their_posters(self) -> None:
        self.answer(style="blok", title="x")
        reply = await self.bot._poster_new("x", "", [encoded(photo())], KLAKSON.id, GUILD)
        admin = SimpleNamespace(id=self.bot.config.admin_user_id, display_name="admin", bot=False)
        ctx = SimpleNamespace(author=admin, guild=self.channel.guild, channel=self.channel, message=None, respond=mock.AsyncMock())
        await self.bot.get_command("admin zapomnij").callback(ctx, "wszystko", KLAKSON)
        self.assertIn("plakaty (1)", ctx.respond.await_args.args[0])
        self.assertIsNone(self.bot.posters.get(*feature._poster_in(self.sent(reply)), GUILD))
