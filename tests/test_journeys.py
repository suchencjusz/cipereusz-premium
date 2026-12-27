import io
import os
import tempfile
import time
import unittest
from datetime import timezone
from types import SimpleNamespace
from unittest import mock

try:
    from PIL import Image

    from cipereusz_premium import journeys
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import ToolContext, _tool_context
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, FakeChannel

DAY = 86400
GENERAL, MEMES, GAMES, PRIVATE, THREAD = 5, 6, 7, 66, 70


def walk(steps: list[tuple[float, int, int]], person: int | None = None) -> dict:
    """Kroki (minuta, osoba, kanal) -> szlaki z liczba przeskokow."""
    places = {GENERAL: GENERAL, MEMES: MEMES, GAMES: GAMES, THREAD: GENERAL}
    walker = journeys.Walker(places, timezone.utc, person)
    for number, (minute, who, channel) in enumerate(steps):
        # po jednej, bo stan ma przetrwac miedzy kawalkami archiwum
        walker.add([ArchivedMessage(number, GUILD, channel, who, "x", minute * 60, "hej")])
    return dict(walker.result().ranking)


class TestJumps(unittest.TestCase):
    def test_jump_only_within_a_quarter(self) -> None:
        self.assertEqual(walk([(0, 1, GENERAL), (15, 1, MEMES)]), {(GENERAL, MEMES): 1})
        self.assertEqual(walk([(0, 1, GENERAL), (15.1, 1, MEMES)]), {})

    def test_two_channels_at_once_count_each_way_once(self) -> None:
        busy = [(minute, 1, (GENERAL, MEMES)[minute % 2]) for minute in range(20)]
        self.assertEqual(walk(busy), {(GENERAL, MEMES): 1, (MEMES, GENERAL): 1})
        later = [(minute + 60, who, channel) for minute, who, channel in busy]
        self.assertEqual(walk(busy + later), {(GENERAL, MEMES): 2, (MEMES, GENERAL): 2})

    def test_people_do_not_mix(self) -> None:
        steps = [(0, 1, GENERAL), (1, 2, MEMES), (2, 1, GAMES), (3, 2, GENERAL)]
        self.assertEqual(walk(steps), {(GENERAL, GAMES): 1, (MEMES, GENERAL): 1})
        self.assertEqual(walk(steps, person=2), {(MEMES, GENERAL): 1})

    def test_thread_is_its_channel(self) -> None:
        self.assertEqual(walk([(0, 1, GENERAL), (1, 1, THREAD), (2, 1, MEMES)]), {(GENERAL, MEMES): 1})

    def test_peak(self) -> None:
        self.assertEqual(journeys.peak({21: 3, 22: 4, 9: 5}), "21–23")
        self.assertEqual(journeys.peak({23: 3, 0: 4}), "23–1")


class TestDrawing(unittest.TestCase):
    def test_draws_any_size(self) -> None:
        for count in (2, 3, 12):
            routes = {(a, b): journeys.Counter({a: a + b}) for a in range(count) for b in range(count) if a != b}
            found = journeys.Journeys(routes)
            channels, shown = journeys._shown(found)
            self.assertLessEqual(len(channels), journeys.MAX_CHANNELS)
            self.assertLessEqual(len(shown), journeys.MAX_ROUTES)
            data = journeys.render("🐢 wędrówki" * 20, found, {place: "🎮-dlugi" * 20 for place in range(count)})
            self.assertEqual(Image.open(io.BytesIO(data)).width, 1100)


class TestBotJourneys(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3", "TZ": "Europe/Warsaw"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bot = CipekBot(load_config())
        await self.bot.memory.open()
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.channel = FakeChannel(GENERAL)
        others = {
            MEMES: SimpleNamespace(id=MEMES, name="memy"), PRIVATE: SimpleNamespace(id=PRIVATE, name="tajny"),
            THREAD: SimpleNamespace(id=THREAD, name="watek", parent=self.channel),
        }
        self.channel.guild.get_channel_or_thread = others.get
        patcher = mock.patch.object(self.bot, "_can_show_from", side_effect=lambda source, _channel: source != PRIVATE)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def add_jumps(self, days: range, who: int = 1, start: int = GENERAL, end: int = MEMES) -> None:
        """Jeden przeskok na kazdy podany dzien wstecz."""
        base = time.time() - 3600
        await self.bot.archive.add([
            ArchivedMessage(who * 10**6 + end * 10**4 + day * 2 + step, GUILD, channel, who, f"osoba{who}", base - day * DAY + step * 60, "hej")
            for day in days for step, channel in enumerate((start, end))
        ])

    async def call_tool(self, arguments: dict) -> tuple[str, ToolContext]:
        context = ToolContext(GUILD, GENERAL, 1, channel=self.channel)
        token = _tool_context.set(context)
        try:
            return await self.bot.tools.call("wedrowki", arguments), context
        finally:
            _tool_context.reset(token)

    async def test_reply_skips_private_channels_and_old_days(self) -> None:
        await self.add_jumps(range(25))
        await self.add_jumps(range(200, 230))
        await self.add_jumps(range(30), who=2, end=PRIVATE)
        reply = await self.bot._journeys_reply(GUILD, self.channel)
        self.assertIn(f"<#{GENERAL}> → <#{MEMES}>: **25**", reply["embed"].fields[0].value)
        self.assertNotIn(str(PRIVATE), reply["embed"].fields[0].value)
        self.assertIn("przeskoki: 25.", reply["embed"].footer.text)
        self.assertEqual(reply["file"].filename, "wedrowki.png")
        everything = await self.bot._journeys_reply(GUILD, self.channel, days=0)
        self.assertIn("całe archiwum, przeskoki: 55.", everything["embed"].footer.text)

    async def test_tool_for_one_person(self) -> None:
        await self.add_jumps(range(25))
        await self.add_jumps(range(21), who=2, start=MEMES, end=THREAD)
        facts, context = await self.call_tool({"osoba": "osoba2"})
        self.assertIn("wędrówki: osoba2", facts)
        self.assertIn("#memy → #ogolny: 21", facts)
        self.assertNotIn("#ogolny → #memy", facts)
        self.assertEqual(context.meme[1], "wedrowki.png")
        self.assertIn("nie ma nikogo", (await self.call_tool({"osoba": "zenek"}))[0])

    async def test_too_little(self) -> None:
        self.assertIn("za mało przeskoków na mapę: 0", (await self.bot._journeys_reply(GUILD, self.channel))["content"])
        facts, context = await self.call_tool({})
        self.assertIn("za mało", facts)
        self.assertIsNone(context.meme)

    async def test_help_lists_the_command(self) -> None:
        ctx = mock.Mock(respond=mock.AsyncMock())
        await self.bot.get_command("pomoc").callback(ctx)
        fields = {item.name: item.value for item in ctx.respond.await_args.kwargs["embed"].fields}
        self.assertIn("**/wedrowki** z ktorego kanalu", fields["archiwum"])
        self.assertEqual([name for name, value in fields.items() if len(value) >= 1024], [])


if __name__ == "__main__":
    unittest.main()
