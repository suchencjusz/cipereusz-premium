import io
import os
import random
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

try:
    from PIL import Image

    from cipereusz_premium import echo
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import ToolContext, _tool_context
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD

UTC = timezone.utc
# sobota
NOW = datetime(2026, 12, 26, 18, tzinfo=UTC)


def hour_of(moment: datetime) -> int:
    return int(moment.timestamp() // 3600)


def evenings(weeks: int, chance, seed: int = 1, now: datetime = NOW) -> set[int]:
    """Wieczory od okolo 20 do 22; chance(dzien tygodnia, czy wczoraj cos bylo) to szansa na posiadowke."""
    rng = random.Random(seed)
    hours, before = set(), False
    for back in range(weeks * 7 + 2, 0, -1):
        day = (now - timedelta(days=back)).replace(hour=0, minute=0)
        before = rng.random() < chance(day.weekday(), before)
        if before:
            start = hour_of(day) + 19 + rng.randrange(3)
            hours |= {start, start + 1, start + 2}
    return hours


class TestSessions(unittest.TestCase):
    def test_one_empty_hour_does_not_split_a_session(self) -> None:
        first = hour_of(datetime(2026, 12, 1, 18, tzinfo=UTC))
        found = echo.find_sessions([first, first + 2, first + 5], UTC)
        self.assertEqual([end - start for start, end in found], [3, 1])

    def test_night_belongs_to_the_evening_before(self) -> None:
        # 1 w nocy w sobote czasu polskiego
        (start, _), = echo.find_sessions([hour_of(datetime(2026, 12, 5, 0, tzinfo=UTC))], ZoneInfo("Europe/Warsaw"))
        self.assertEqual(echo._weekday(start // 24), 4)

    def test_clock_change_does_not_split_a_session(self) -> None:
        for day in (datetime(2026, 10, 24, 20, tzinfo=UTC), datetime(2026, 3, 28, 20, tzinfo=UTC)):
            hours = range(hour_of(day), hour_of(day) + 8)
            self.assertEqual(len(echo.find_sessions(hours, ZoneInfo("Europe/Warsaw"))), 1)

    def test_followers_within_a_day(self) -> None:
        # konczy sie o 16: nastepna po 23 godzinach sie liczy, po 24 juz nie
        self.assertEqual(echo._followers([[(14, 16)], [(15, 17)]])[0], (1, 1))
        self.assertEqual(echo._followers([[(14, 16)], [(16, 17)]])[0], (0, 1))


class TestStudy(unittest.TestCase):
    def test_real_echo_is_found(self) -> None:
        result = echo.study(evenings(30, lambda _, before: 0.75 if before else 0.25), NOW)
        self.assertEqual(result.total.verdict, "nakręca")
        self.assertIn("nakręcają", echo.describe(result))

    def test_fading_is_found(self) -> None:
        result = echo.study(evenings(30, lambda _, before: 0.15 if before else 0.7), NOW)
        self.assertEqual(result.total.verdict, "gaśnie")

    def test_busy_weekends_and_chance_are_not_an_echo(self) -> None:
        # piatek i sobota prawie zawsze, reszta prawie nigdy, ale dni o sobie nie wiedza
        results = [
            echo.study(evenings(20, lambda weekday, _: 0.85 if weekday in (4, 5) else 0.15, seed), NOW) for seed in range(20)
        ]
        self.assertLessEqual(sum(result.total.verdict != "bez zmian" for result in results), 3)
        friday = results[0].weekdays[4]
        self.assertGreater(friday.norm, 0.6)

    def test_dead_season_is_not_an_echo(self) -> None:
        border = hour_of(NOW) - 12 * 7 * 24
        found = 0
        for seed in range(20):
            busy = {hour for hour in evenings(24, lambda *_: 0.7, seed) if hour < border}
            quiet = {hour for hour in evenings(24, lambda *_: 0.15, seed + 100) if hour >= border}
            found += echo.study(busy | quiet, NOW).total.verdict != "bez zmian"
        self.assertLessEqual(found, 3)

    def test_same_every_day_is_no_echo(self) -> None:
        total = echo.study(evenings(8, lambda *_: 1), NOW).total
        self.assertEqual(total.verdict, "bez zmian")

    def test_too_little_says_what_is_missing(self) -> None:
        self.assertEqual(echo.study([], NOW), echo.TooLittle(0, 0))
        short = echo.study(evenings(2, lambda *_: 1), NOW)
        self.assertEqual(short.weeks, 2)
        self.assertIn("pełne tygodnie: 2 (potrzeba 4)", echo.describe_missing(short))
        rare = echo.study(evenings(10, lambda weekday, _: weekday == 4), NOW)
        self.assertIsInstance(rare, echo.TooLittle)

    def test_rare_weekday_has_no_result(self) -> None:
        result = echo.study(evenings(10, lambda weekday, _: weekday != 2), NOW)
        self.assertIsNone(result.weekdays[2])
        self.assertIsNotNone(result.weekdays[4])

    def test_chart_draws_with_and_without_missing_days(self) -> None:
        full = echo.study(evenings(20, lambda *_: 0.6), NOW)
        empty = echo.Study(4, full.total, (None,) * 7)
        for result in (full, empty):
            self.assertEqual(Image.open(io.BytesIO(echo.render(result))).size, (1100, 560))


class TestBotEcho(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3"}
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)

    async def ask(self) -> str:
        context = ToolContext(GUILD, 5, 1, channel=SimpleNamespace(guild=SimpleNamespace(id=GUILD)))
        token = _tool_context.set(context)
        try:
            return await self.bot.tools.call("echo_glosowego", {})
        finally:
            _tool_context.reset(token)

    async def test_command_and_tool(self) -> None:
        self.assertIn("za mało danych", (await self.bot._echo_reply(GUILD))["content"])
        self.assertIn("za mało danych", await self.ask())
        now = datetime.fromtimestamp(time.time(), UTC)
        for hour in evenings(20, lambda _, before: 0.8 if before else 0.2, now=now):
            await self.bot.archive.add_voice_hour(GUILD, hour)
        reply = await self.bot._echo_reply(GUILD)
        self.assertIn("nakręcają", reply["embed"].fields[0].value)
        self.assertEqual(reply["file"].filename, "echo.png")
        self.assertIn("nakręcają", await self.ask())


if __name__ == "__main__":
    unittest.main()
