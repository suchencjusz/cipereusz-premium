import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

try:
    from PIL import Image

    from cipereusz_premium import anomaly
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, KLAKSON, ZENOBI, FakeChannel


def png(color: tuple[int, ...], size: tuple[int, int] = (120, 90)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA" if len(color) == 4 else "RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


def greys(count: int) -> dict[int, anomaly.Look]:
    """Zwykly tydzien: szare obrazki o jasnosci 110-130."""
    return {i: anomaly.Look(*[110 + i * 7 % 21] * 3, 0) for i in range(count)}


class TestAnomaly(unittest.TestCase):
    def test_measures_mean_colour_and_colourfulness(self) -> None:
        look = anomaly.measure(png((200, 100, 40)))
        for value, expected in zip(look, (200, 100, 40, 160)):
            self.assertAlmostEqual(value, expected, delta=1)

    def test_black_and_white_noise_is_not_colourful_and_transparent_is_white(self) -> None:
        self.assertAlmostEqual(anomaly.measure(png((1, 1, 1))).colorfulness, 0, delta=1)
        self.assertAlmostEqual(anomaly.measure(png((0, 0, 0, 0))).brightness, 255, delta=1)

    def test_each_kind_of_oddity_is_named(self) -> None:
        cases = {
            "ciemniejszy": anomaly.Look(0, 0, 0, 0), "jaśniejszy": anomaly.Look(255, 255, 255, 0),
            "cieplejszy": anomaly.Look(180, 120, 60, 0), "zimniejszy": anomaly.Look(60, 120, 180, 0),
            "bardziej zielony": anomaly.Look(90, 180, 90, 0), "bardziej różowy": anomaly.Look(150, 60, 150, 0),
            "bardziej kolorowy": anomaly.Look(120, 120, 120, 200),
        }
        week = {i: anomaly.Look(look.red + i % 3, look.green, look.blue - i % 4, i % 5) for i, look in greys(40).items()}
        for word, odd in cases.items():
            with self.subTest(word=word):
                found = anomaly.find({**week, 99: odd})
                self.assertEqual((found.id, found.word), (99, word))

    def test_sigma_is_distance_from_the_mean_in_standard_deviations(self) -> None:
        looks = {i: anomaly.Look(*[100 + 20 * (i % 2)] * 3, 0) for i in range(20)} | {50: anomaly.Look(200, 200, 200, 0)}
        found = anomaly.find(looks)
        self.assertAlmostEqual(found.mean, (20 * 110 + 200) / 21)
        self.assertAlmostEqual(found.sigma, (200 - found.mean) / found.spread)

    def test_too_few_or_identical_pictures_give_nothing(self) -> None:
        self.assertIsNone(anomaly.find(greys(anomaly.MIN_IMAGES - 1)))
        self.assertIsNone(anomaly.find({i: anomaly.Look(9, 9, 9, 0) for i in range(30)}))

    def test_verdict_follows_the_cern_thresholds(self) -> None:
        self.assertIn("BRAK ODKRYCIA", anomaly.verdict(2.99))
        self.assertIn("POSZLAKA", anomaly.verdict(3.4))
        self.assertIn("1,6σ", anomaly.verdict(3.4))
        self.assertIn("ODKRYCIE", anomaly.verdict(5.0))


class TestBotAnomaly(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "IMAGES_DIR": f"{directory.name}/images",
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.memory.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        await self.bot.gallery.open()
        self.channel = FakeChannel(5)

    async def add(self, color: tuple[int, ...], *, channel: int = 5, days_ago: float = 1, author=KLAKSON) -> None:
        when = datetime.now(timezone.utc) - timedelta(days=days_ago)
        self.assertTrue(await self.bot.gallery.add(
            png(color), guild_id=GUILD, channel_id=channel, user_id=author.id, username=author.display_name,
            created_at=when.isoformat(),
        ))

    async def week(self, count: int = 20) -> None:
        for i in range(count):
            await self.add((110 + i, 110 + i, 110 + i))

    async def test_reports_the_oddest_picture_of_the_week_with_the_picture(self) -> None:
        await self.week()
        await self.add((0, 0, 0), author=ZENOBI)
        await self.add((255, 0, 0), days_ago=8)
        reply = await self.bot._anomaly_reply(self.channel)
        embed = reply["embed"]
        text = embed.description + " ".join(field.value for field in embed.fields)
        self.assertIn("σ ciemniejszy", text)
        self.assertIn("<#5>", text)
        self.assertIn("Zenobi", text)
        self.assertIn("21", text)
        shown = Image.open(reply["file"].fp).convert("RGB")
        self.assertLess(max(shown.getpixel((5, 5))), 5)
        self.assertEqual(embed.image.url, f"attachment://{reply['file'].filename}")

    async def test_picture_from_a_hidden_channel_is_neither_shown_nor_counted(self) -> None:
        await self.week()
        await self.add((0, 0, 0), channel=77)
        # kanalu 77 nie ma wsrod widocznych, wiec _can_show go odrzuca
        self.channel.guild.get_channel_or_thread = lambda _id: None
        reply = await self.bot._anomaly_reply(self.channel)
        self.assertNotIn("<#77>", reply["embed"].description)
        self.assertIn("obrazki: 20", reply["embed"].description)

    async def test_quiet_week_and_broken_file(self) -> None:
        await self.week(anomaly.MIN_IMAGES)
        [victim, *_] = await self.bot.gallery.recent(GUILD, anomaly.DAYS)
        victim.path.write_bytes(b"zepsuty")
        self.assertIn("za mało obrazków", (await self.bot._anomaly_reply(self.channel))["content"])

    async def test_picture_is_measured_once_and_forgotten_after_a_week(self) -> None:
        await self.week()
        self.bot._looks[GUILD] = {12345: None}
        with mock.patch("cipereusz_premium.features.anomaly.anomaly.measure", wraps=anomaly.measure) as measure:
            await self.bot._anomaly_reply(self.channel)
            await self.bot._anomaly_reply(self.channel)
        self.assertEqual(measure.call_count, 20)
        self.assertNotIn(12345, self.bot._looks[GUILD])

    async def test_command_needs_the_archive(self) -> None:
        ctx = SimpleNamespace(guild=None, respond=mock.AsyncMock())
        await self.bot.get_command("anomalia").callback(ctx)
        self.assertTrue(ctx.respond.await_args.kwargs["ephemeral"])
