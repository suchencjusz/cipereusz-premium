import io
import random
import unittest
from types import SimpleNamespace
from unittest import mock

try:
    import discord
    from PIL import Image

    from cipereusz_premium import wreck
    from cipereusz_premium.features import wreck as feature
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests import test_bot
from tests.test_anomaly import png
from tests.test_bot import KLAKSON, ZENOBI, FakeChannel, make_message


def picture(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


def attachment(data: bytes, **extra) -> SimpleNamespace:
    fields = {"content_type": "image/png", "filename": "a.png", "size": len(data), "read": mock.AsyncMock(return_value=data)}
    return SimpleNamespace(**{**fields, **extra})


class TestEffects(unittest.TestCase):
    def test_every_effect_changes_the_picture(self) -> None:
        buffer = io.BytesIO()
        Image.merge("RGB", [Image.effect_noise((400, 300), spread) for spread in (30, 60, 90)]).save(buffer, "PNG")
        plain = wreck._save(picture(buffer.getvalue()).resize((800, 600), Image.Resampling.LANCZOS))
        for name in wreck.EFFECTS:
            with self.subTest(name):
                result = wreck.wreck(buffer.getvalue(), name, random.Random(1))
                self.assertEqual((picture(result).format, picture(result).size), ("JPEG", (800, 600)))
                self.assertNotEqual(result, plain)

    def test_odd_files_do_not_break_effects(self) -> None:
        gif = io.BytesIO()
        Image.new("P", (40, 30)).save(gif, "GIF", save_all=True, append_images=[Image.new("P", (40, 30), 1)])
        cases = {
            "pixel": png((1, 2, 3), (1, 1)), "wide": png((9, 9, 9), (3000, 2)), "tall": png((9, 9, 9), (2, 3000)),
            "transparent": png((1, 2, 3, 0)), "gif": gif.getvalue(),
        }
        for case, data in cases.items():
            for name in wreck.EFFECTS:
                for seed in range(3):
                    with self.subTest(case=case, effect=name, seed=seed):
                        width, height = picture(wreck.wreck(data, name, random.Random(seed))).size
                        self.assertLessEqual(max(width, height), 1000)

    def test_same_word_is_the_same_creature(self) -> None:
        self.assertEqual(wreck.creature("Żabka"), wreck.creature(" zabka "))
        self.assertNotEqual(wreck.creature("żabka"), wreck.creature("biedronka"))

    def test_creatures_and_dreams_always_come_out(self) -> None:
        for seed in range(60):
            with self.subTest(seed):
                self.assertEqual(picture(wreck.creature(str(seed))).size, (640, 640))
        for seed in range(10):
            self.assertEqual(picture(wreck.dream(random.Random(seed))).size, (640, 640))


class TestCommands(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_bot.TestBot.asyncSetUp
    _create = test_bot.TestBot._create

    def context(self, channel: FakeChannel, message: object = None) -> SimpleNamespace:
        return SimpleNamespace(
            guild=channel.guild, channel=channel, message=message, author=ZENOBI,
            defer=mock.AsyncMock(), respond=mock.AsyncMock(),
        )

    async def masakra(self, ctx: SimpleNamespace, **options) -> dict:
        await self.bot.get_command("masakra").callback(ctx, **options)
        ctx.respond.assert_awaited_once()
        return ctx.respond.await_args.kwargs

    async def test_picture_comes_from_the_most_direct_place(self) -> None:
        old, new, replied, own, direct, avatar = (png((shade, 0, 0)) for shade in range(6))
        channel = FakeChannel(5)
        channel.past = [
            make_message(1, KLAKSON, "", channel, attachments=[attachment(old)]),
            make_message(2, KLAKSON, "", channel, attachments=[attachment(new)]),
            make_message(3, KLAKSON, "sam tekst", channel),
        ]
        reply = make_message(4, ZENOBI, "!masakra", channel, reference=SimpleNamespace(
            resolved=make_message(2, KLAKSON, "", channel, attachments=[attachment(replied)])))
        both = make_message(5, ZENOBI, "!masakra", channel, attachments=[attachment(own)], reference=reply.reference)
        person = SimpleNamespace(display_avatar=mock.Mock())
        person.display_avatar.with_size.return_value.read = mock.AsyncMock(return_value=avatar)
        cases = [
            (None, {}, new), (reply, {}, replied), (both, {}, own),
            (None, {"osoba": person}, avatar), (None, {"obrazek": attachment(direct)}, direct),
        ]
        for message, options, expected in cases:
            with self.subTest(options=list(options), message=message and message.id):
                with mock.patch.object(wreck, "wreck", return_value=b"x") as called:
                    sent = await self.masakra(self.context(channel, message), efekt="wir", **options)
                self.assertEqual(called.call_args.args[:2], (expected, "wir"))
                self.assertEqual(sent["content"], "wir")

    async def test_no_picture_and_broken_picture_are_explained(self) -> None:
        channel = FakeChannel(5)
        self.assertEqual(await self.masakra(self.context(channel)), {"content": feature._NO_IMAGE})
        with self.assertLogs(feature.log, "WARNING"):
            sent = await self.masakra(self.context(channel), obrazek=attachment(b"to nie obrazek"))
        self.assertEqual(sent, {"content": feature._UNREADABLE})
        sent = await self.masakra(self.context(channel), obrazek=attachment(b"x", filename="a.pdf", content_type="application/pdf"))
        self.assertEqual(sent, {"content": feature._NO_IMAGE})

    async def test_menu_command_uses_the_clicked_message(self) -> None:
        channel = FakeChannel(5)
        command = next(c for c in self.bot.pending_application_commands if c.name == "Zmasakruj")
        ctx = self.context(channel)
        await command.callback(ctx, make_message(1, KLAKSON, "", channel, attachments=[attachment(png((9, 9, 9)))]))
        self.assertIn(ctx.respond.await_args.kwargs["content"], wreck.EFFECTS)

    async def test_button_adds_another_effect_and_has_a_break(self) -> None:
        channel = FakeChannel(5)
        message = make_message(1, KLAKSON, "stwór: kebab + wir", channel, attachments=[attachment(png((9, 9, 9)))])
        interaction = SimpleNamespace(
            channel_id=5, message=message, followup=SimpleNamespace(send=mock.AsyncMock()),
            response=SimpleNamespace(defer=mock.AsyncMock(), send_message=mock.AsyncMock()),
        )
        await self.bot._wreck_again(interaction)
        before, effect = interaction.followup.send.await_args.kwargs["content"].rsplit(" + ", 1)
        self.assertEqual(before, "stwór: kebab + wir")
        self.assertIn(effect, set(wreck.EFFECTS) - {"wir"})
        await self.bot._wreck_again(interaction)
        interaction.followup.send.assert_awaited_once()
        interaction.response.send_message.assert_awaited_once()

    async def test_button_works_after_restart(self) -> None:
        self.bot.add_view(feature.WreckView(self.bot, store=True))
        # wyslane kopie nie zostaja w pamieci
        self.bot._connection.store_view(feature.WreckView(self.bot), 77)
        views = self.bot._connection._view_store
        self.assertEqual([key[1:] for key in views._views], [(None, "masakra:dobij")])

    async def test_oddity_from_word_cannot_ping(self) -> None:
        ctx = self.context(FakeChannel(5))
        await self.bot.get_command("dziwadlo").callback(ctx, slowo="  @everyone \n kebab ")
        sent = ctx.respond.await_args.kwargs
        self.assertEqual(sent["content"], "stwór: @everyone kebab")
        self.assertFalse(sent["allowed_mentions"].everyone)
        self.assertIsInstance(sent["file"], discord.File)

    async def test_options_fit_discord_limits(self) -> None:
        command = next(c for c in self.bot.pending_application_commands if c.name == "masakra")
        self.assertEqual([option.name for option in command.options], ["efekt", "osoba", "obrazek"])
        self.assertFalse(any(option.required for option in command.options))
        self.assertLessEqual(len(command.options[0].choices), 25)
        for name in ("masakra", "dziwadlo"):
            command = next(c for c in self.bot.pending_application_commands if c.name == name)
            self.assertLessEqual(max(len(text) for text in (command.description, *(o.description for o in command.options))), 100)


if __name__ == "__main__":
    unittest.main()
