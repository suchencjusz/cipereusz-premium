import json
import os
import random
import tempfile
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

try:
    import discord
    from discord.ext import bridge

    from cipereusz_premium import double
    from cipereusz_premium.archive import ArchivedMessage, Entry
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import _get_local_tz
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, KLAKSON, ZENOBI

TZ = ZoneInfo("Europe/Warsaw")
MONDAY = datetime(2026, 11, 2).toordinal()


def never(_word: str) -> bool:
    return False


def day(number: int, first: int = 1, peak: int = 20, count: int = 100, top: int = 2, said: str = "") -> double.Day:
    return double.Day(number, first, peak, count, top, set(said.split()))


def message(at: float, author: SimpleNamespace = ZENOBI, content: str = "siema") -> ArchivedMessage:
    return ArchivedMessage(int(at * 1000), GUILD, 5, author.id, author.display_name, at, content)


class TestDouble(unittest.TestCase):
    def test_day_starts_at_five_also_when_clocks_change(self) -> None:
        for moment in (datetime(2026, 12, 24), datetime(2026, 3, 29), datetime(2026, 10, 25)):
            start = double.start_of(moment.toordinal(), TZ)
            self.assertEqual(datetime.fromtimestamp(start, TZ).hour, 5)
            self.assertEqual(double.day_of(start, TZ), moment.toordinal())
            self.assertEqual(double.day_of(start - 1, TZ), moment.toordinal() - 1)

    def test_summary_of_a_day(self) -> None:
        start = double.start_of(MONDAY, TZ)
        found = double.summarize([
            message(start - 60, KLAKSON), message(start + 3600, KLAKSON, "kremówka xd"),
            message(start + 7200), message(start + 7300),
        ], TZ)
        self.assertEqual([d.day for d in found], [MONDAY - 1, MONDAY])
        self.assertEqual(found[1], double.Day(MONDAY, KLAKSON.id, 7, 3, ZENOBI.id, {"kremowka", "siema"}))

    def test_what_counts_as_a_hit(self) -> None:
        self.assertTrue(double.is_hit("peak", 23, 0))
        self.assertFalse(double.is_hit("peak", 23, 1))
        self.assertTrue(double.is_hit("count", 125, 100))
        self.assertFalse(double.is_hit("count", 126, 100))
        self.assertTrue(double.is_hit("words", ["a", "b"], ["b"]))
        self.assertFalse(double.is_hit("words", ["a", "b"], []))

    def test_forecast_never_looks_at_the_day_itself(self) -> None:
        past = [day(MONDAY + i) for i in range(20)]
        target = MONDAY + 20
        future = [day(target + i, first=9, peak=3, count=5, top=9) for i in range(10)]
        made = double.forecast(past + future, target, never)
        self.assertEqual(made, double.forecast(past, target, never))
        self.assertEqual(made["guess"], {"first": 1, "peak": 20, "count": 100, "top": 2})
        self.assertIsNone(double.forecast(past[:double.MIN_DAYS - 1], target, never))

    def test_recent_days_and_the_same_weekday_weigh_more(self) -> None:
        changed = [day(MONDAY + i, first=1 if i < 60 else 7) for i in range(100)]
        self.assertEqual(double.forecast(changed, MONDAY + 100, never)["guess"]["first"], 7)
        # kazdy dzien tygodnia zaczyna inna osoba
        weekly = [day(MONDAY + i, first=i % 7) for i in range(56)]
        for weekday in range(7):
            self.assertEqual(double.forecast(weekly, MONDAY + 56 + weekday, never)["guess"]["first"], weekday)

    def test_word_that_returns_often_wins(self) -> None:
        days = []
        for i in range(100):
            said = "zawsze"
            if i % 10 == 0:
                said += " wraca"
            if i < 5:
                said += " umarlo"
            days.append(day(MONDAY + i, said=said))
        target = MONDAY + 100
        made = double.forecast(days, target, never)
        self.assertEqual(made["guess"]["words"][0], "wraca")
        self.assertNotIn("zawsze", made["guess"]["words"])
        self.assertNotIn("wraca", double.forecast(days, target, lambda word: word == "wraca")["guess"]["words"])

    def test_play_fills_gaps_settles_and_keeps_old_forecasts(self) -> None:
        today = MONDAY + 40
        days = [day(MONDAY + i, first=1 + i % 2) for i in range(41) if i != 35]
        played = {e.day: e for e in double.play(days, {}, today, 1.0, never)}
        self.assertEqual(min(played), MONDAY + double.MIN_DAYS)
        self.assertEqual(max(played), today)
        # dzisiejszy dzien trwa, a cichy czeka na wiadomosci
        self.assertEqual([number for number, e in played.items() if e.truth is None], [MONDAY + 35, today])

        frozen = played[today]
        later = double.play(days + [day(today + 1)], played, today + 1, 2.0, never)
        self.assertEqual([e.day for e in later], [today, today + 1])
        self.assertEqual((later[0].forecast, later[0].made), (frozen.forecast, 1.0))
        self.assertIsNotNone(later[0].truth)
        json.dumps([later[0].forecast, later[0].truth])

    def test_chances_match_hits_and_beat_yesterday(self) -> None:
        rng = random.Random(4)
        days = [
            day(MONDAY + i, rng.choices((1, 2, 3), (6, 3, 1))[0], rng.choices((14, 20), (1, 3))[0], round(rng.gauss(200, 50)))
            for i in range(800)
        ]
        entries = []
        for number in range(MONDAY + 150, MONDAY + 800):
            made = double.forecast(days, number, never)
            entries.append(Entry(number, 0, made, double.settle(made, days[number - MONDAY])))
        found = double.scores(entries)
        for kind in ("first", "peak", "count"):
            score = found[kind]
            self.assertAlmostEqual(score.hits / score.days, score.expected / score.days, delta=0.1)
            self.assertGreater(score.hits, score.naive)

    def test_people_and_extremes(self) -> None:
        def entry(first: int, hit: bool, chance: float) -> Entry:
            return Entry(
                1, 0, {"guess": {"first": 1, "top": 2}, "chance": {"first": chance, "top": 0.5}, "naive": {}},
                {"was": {"first": first, "top": 2}, "hit": {"first": hit, "top": True}, "naive": {}},
            )

        entries = [entry(1, True, 0.2), entry(1, True, 0.6), entry(1, True, 0.6), entry(5, False, 0.9), entry(5, False, 0.3)]
        self.assertEqual(double.predictable(entries), [(2, 5, 5), (1, 3, 3)])
        worst, luckiest = double.extremes(entries)
        self.assertEqual((worst[0], worst[1]), (entries[3], "first"))
        self.assertEqual((luckiest[0], luckiest[1]), (entries[0], "first"))
        self.assertEqual(double.extremes([]), (None, None))


class TestBotDouble(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3"}
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.memory.open()
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.tz = _get_local_tz()
        self.today = double.day_of(time.time(), self.tz)

    async def history(self, days: int = 60) -> None:
        rows = []
        for back in range(days, 0, -1):
            start = double.start_of(self.today - back, self.tz)
            first = KLAKSON if back % 3 else ZENOBI
            rows.append(message(start + 3600, first, "szmulek" if back % 9 == 0 else "siema"))
            rows += [message(start + 15 * 3600 + i, ZENOBI) for i in range(20)]
        await self.bot.archive.add(rows)

    async def test_pages_from_empty_to_full(self) -> None:
        await self.bot._double_update(GUILD)
        empty = await self.bot._double_pages(GUILD)
        self.assertEqual(len(empty), 1)
        self.assertIn("za mało historii", empty[0].description)

        await self.history()
        await self.bot._double_update(GUILD)
        shown = await self.bot._double_pages(GUILD)
        titles = [embed.title.split(": ")[1].split(",")[0] for embed in shown]
        self.assertEqual(titles, ["dziś", "rozliczenie", "jak dobrze was zna", "najbardziej przewidywalni", "dzień po dniu", "dzień po dniu"])
        self.assertIn(KLAKSON.display_name, shown[0].fields[0].value)
        self.assertIn("szmulek", shown[0].fields[4].value)
        self.assertIn("rozliczonych dni: 30, w tym 30 rozegranych wstecz", shown[2].footer.text)
        for embed in shown:
            self.assertLess(len(embed), 6000)

    async def test_update_runs_once_a_day(self) -> None:
        await self.history()
        await self.bot._double_update(GUILD)
        with mock.patch.object(self.bot, "_double_play") as play:
            await self.bot._double_update(GUILD)
        play.assert_not_called()

    async def test_forgotten_person_disappears(self) -> None:
        await self.history()
        await self.bot._double_update(GUILD)
        await self.bot.archive.forget_user(KLAKSON.id)
        self.assertEqual(await self.bot.archive.doubles(GUILD, 0), [])
        await self.bot._double_update(GUILD)
        saved = await self.bot.archive.doubles(GUILD, 0)
        self.assertEqual(len(saved), 31)
        people = {part[kind] for e in saved for part in (e.forecast["guess"], e.forecast["naive"]) for kind in ("first", "top")}
        self.assertEqual(people, {ZENOBI.id})

    async def test_command_sends_buttons_and_pages_turn(self) -> None:
        await self.history()
        sent = {}

        async def respond(**kwargs: object) -> None:
            sent.update(kwargs)

        ctx = mock.MagicMock(spec=bridge.BridgeExtContext)
        ctx.is_app, ctx.guild, ctx.author = False, SimpleNamespace(id=GUILD), ZENOBI
        ctx.respond = respond
        ctx.defer = mock.AsyncMock()
        await self.bot.get_command("sobowtor").callback(ctx)
        view = sent["view"]
        self.assertIn("dziś", sent["embeds"][0].title)

        view.message = SimpleNamespace(id=1)
        click = mock.MagicMock(spec=discord.Interaction)
        click.response = mock.AsyncMock()
        click.followup = mock.AsyncMock()
        await view.goto_page(1, interaction=click)
        self.assertIn("rozliczenie", click.followup.edit_message.call_args.kwargs["embeds"][0].title)


if __name__ == "__main__":
    unittest.main()
