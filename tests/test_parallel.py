import io
import os
import random
import tempfile
import time
import unittest
from datetime import timezone
from types import SimpleNamespace
from unittest import mock

try:
    import numpy as np
    from PIL import Image

    from cipereusz_premium import double, parallel
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, FakeChannel

ANIA, BARTEK, CZAREK, DARIA = 1, 2, 3, 4
GENERAL, GAMES, PRIVATE = 5, 7, 66
TODAY = double.day_of(time.time(), timezone.utc)
WORDS = ("", "szlifierka", "kebabownia", "wulkanizacja")


def truth() -> parallel.Model:
    """Bartek odzywa sie tylko po Ani, Daria prawie tylko po Bartku, Czarek siedzi sam na innym kanale."""
    people, places = 5, 2
    base = np.zeros((people, 2, 24))
    base[ANIA, :, 12:18] = 1.0
    base[CZAREK, :, 3:15] = 0.8
    base[DARIA, :, 14:17] = 0.1
    pull = np.zeros((people, people, 3))
    for person in range(1, people):
        pull[person, person] = (0.2, 0.1, 0)
    pull[BARTEK, ANIA] = (0.3, 0.3, 0.1)
    pull[DARIA, BARTEK] = (0.1, 0.4, 0)
    base_place = np.tile([1.0, 0.0], (people, 1))
    base_place[CZAREK] = (0, 1)
    tastes = np.zeros((people, 4))
    tastes[:, 1:] = (0.4, 0.4, 0.2)
    tastes[ANIA] = (0, 1, 0, 0)
    tastes[BARTEK] = (0, 0.5, 0.5, 0)
    tastes[CZAREK] = (0, 0, 0, 1)
    return parallel.Model(
        base, base_place, pull, np.ones((people, places)), np.full(people, 0.3), np.full(people, 0.05), tastes, np.zeros((people, people)),
    )


def archive_rows(days: int = 150) -> list[tuple]:
    """Archiwum napisane przez symulator ze znanymi zwyczajami."""
    calendar = np.arange(TODAY - days, TODAY)
    events = parallel.simulate(truth(), parallel._is_weekend(calendar), np.random.default_rng(3))
    chance = random.Random(3)
    return [
        (
            double.start_of(int(calendar[day]), timezone.utc) + at, who, (GENERAL, GAMES)[place],
            (WORDS[topic],) if topic and chance.random() < 0.6 else ("cokolwiek",),
        )
        for at, who, place, topic, day in zip(
            events.at.tolist(), events.who.tolist(), events.place.tolist(), events.topic.tolist(), events.day.tolist()
        )
    ]


class TestStudy(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = archive_rows()
        cls.study = parallel.study(cls.rows, TODAY, timezone.utc, set())

    def share_lost(self, person: int, other: int) -> float:
        number = self.study.people.index(other)
        return 1 - self.study.without[person].people[number] / self.study.everyone.people[number]

    def test_silence_spreads_along_who_answers_whom(self) -> None:
        self.assertGreater(self.share_lost(ANIA, BARTEK), 0.9)
        self.assertGreater(self.share_lost(ANIA, DARIA), 0.7)
        self.assertLess(self.share_lost(ANIA, CZAREK), 0.05)
        self.assertLess(self.share_lost(DARIA, ANIA), 0.1)
        self.assertEqual(self.share_lost(BARTEK, BARTEK), 1)

    def test_volume_matches_the_model_that_wrote_the_archive(self) -> None:
        made = parallel.simulate(truth(), (np.arange(2000) % 7 >= 5).astype(np.int64), np.random.default_rng(1))
        self.assertAlmostEqual(self.study.everyone.totals.mean() / (len(made) / 2000), 1, delta=0.15)
        for person in (ANIA, BARTEK, CZAREK):
            real = ((made.roots >> person) & 1).mean()
            guessed = 1 - self.study.without[person].totals.mean() / self.study.everyone.totals.mean()
            self.assertAlmostEqual(guessed, real, delta=0.08)

    def test_topics(self) -> None:
        # o wulkanizacji mowi prawie tylko Czarek, wiec bez Ani nie znika
        lost = {self.study.topics[topic]: share for topic, share in parallel.losses(self.study.everyone.topics, self.study.without[ANIA].topics, 0.1)}
        self.assertGreater(lost["szlifierka"], 0.7)
        self.assertLess(lost.get("wulkanizacja", 0), 0.3)

    def test_exam_passes_on_habits_and_fails_when_they_change(self) -> None:
        self.assertEqual([check.kind for check in self.study.checks if not check.passed], [])
        swap = {ANIA: CZAREK, CZAREK: DARIA, DARIA: ANIA}
        start = double.start_of(TODAY - parallel.TEST_DAYS, timezone.utc)
        changed = [
            (at + 6 * 3600, swap.get(who, who), place, words) if at >= start else (at, who, place, words)
            for at, who, place, words in self.rows
        ]
        failed = {check.kind for check in parallel.study(sorted(changed), TODAY, timezone.utc, set()).checks if not check.passed}
        self.assertLessEqual({"people", "hours", "after"}, failed)

    def test_copy(self) -> None:
        copy = self.study.copies[BARTEK]
        self.assertEqual(self.study.people[copy.after[0][0]], ANIA)
        self.assertGreater(copy.after[0][1], 0.8)
        self.assertEqual([self.study.places[place] for place, _ in copy.places], [GENERAL])

    def test_pictures(self) -> None:
        names = ["reszta", "🐢", *("bardzo długi nick " * 5 for _ in self.study.people[2:])]
        for events in (self.study.a_day(False, np.random.default_rng(1)), self.study.a_day(False, np.random.default_rng(1)).pick(np.array([], int))):
            data = parallel.render_day(events, names, ["🎮-gierki", "memy" * 40])
            self.assertEqual(Image.open(io.BytesIO(data)).width, 1100)
        world = self.study.without[ANIA]
        for hurt in ([], [(1, 0.5), (2, 1.0)]):
            data = parallel.render_without("Ania" * 60, self.study.everyone, world, names, hurt)
            self.assertEqual(Image.open(io.BytesIO(data)).width, 1100)

    def test_too_little(self) -> None:
        self.assertIn("za mało archiwum", parallel.study([], TODAY, timezone.utc, set()))
        self.assertIn("za mało archiwum", parallel.study(self.rows[-600:], TODAY, timezone.utc, set()))
        start = double.start_of(TODAY - parallel.TEST_DAYS, timezone.utc)
        self.assertIn("sprawdzianu", parallel.study([row for row in self.rows if row[0] < start], TODAY, timezone.utc, set()))


class TestRunaway(unittest.TestCase):
    def test_talk_that_feeds_itself_still_ends(self) -> None:
        # dwie osoby odpisuja sobie bez konca co sekunde: bez hamulca symulacja by nie stanela
        rows = [
            (double.start_of(day, timezone.utc) + second, ANIA + second % 2, GENERAL, ())
            for day in range(TODAY - 70, TODAY) for second in range(200)
        ]
        study = parallel.study(rows, TODAY, timezone.utc, set())
        self.assertLess(study.everyone.totals.mean(), 2000)


class TestTopicWords(unittest.TestCase):
    def test_filler_and_nicks_are_not_topics(self) -> None:
        rows = []
        for day in range(20):
            for talk in range(5):
                start = day * 86400 + talk * 7200
                rows += [(start + step * 30, 1 + step % 2, GENERAL, ("nwmm",) if step == 0 else ("zenobiusz",)) for step in range(3)]
            rows += [(day * 86400 + 80000 + step, 1 + step % 2, GENERAL, ("szlifierka", "szlifierki")[step % 2:][:1]) for step in range(4)]
        names, words = parallel.find_topics(rows, {"zenobiusz"})
        self.assertEqual(names, ["", "szlifierka"])
        self.assertEqual(words, {"szlifierka": 1, "szlifierki": 1})


class TestBotParallel(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3", "TZ": "UTC", "ADMIN_USER_ID": "9",
        }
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
        self.channel.guild.get_channel_or_thread = {
            GAMES: SimpleNamespace(id=GAMES, name="gierki"), PRIVATE: SimpleNamespace(id=PRIVATE, name="tajny"),
        }.get
        patcher = mock.patch.object(self.bot, "_can_show_from", side_effect=lambda source, _channel: source != PRIVATE)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def fill(self) -> None:
        nicks = {ANIA: "Ania", BARTEK: "Bartek", CZAREK: "Czarek", DARIA: "Daria"}
        rows = archive_rows(100)
        await self.bot.archive.add([
            ArchivedMessage(number, GUILD, place, who, nicks[who], at, " ".join(words))
            for number, (at, who, place, words) in enumerate(rows, 1)
        ])
        # osoba tylko z prywatnego kanalu nie moze nigdzie wyjsc
        await self.bot.archive.add([
            ArchivedMessage(10**7 + number, GUILD, PRIVATE, 77, "Tajniak", at, "tajemnica") for number, (at, *_) in enumerate(rows[:500])
        ])

    async def test_day_and_world_without_someone(self) -> None:
        await self.fill()
        reply = await self.bot._parallel_reply(GUILD, self.channel)
        text = str(reply["embed"].to_dict())
        self.assertIn("wymyślony dzień", text)
        self.assertIn("zabawa z liczbami", text)
        self.assertIn("sprawdzian", text)
        self.assertNotIn("Tajniak", text)
        self.assertEqual(reply["file"].filename, "rownolegly.png")

        with mock.patch.object(parallel, "study", side_effect=AssertionError("drugi raz tego samego dnia")):
            reply = await self.bot._parallel_reply(GUILD, self.channel, (ANIA, "Ania"))
        fields = {item.name: item.value for item in reply["embed"].fields}
        self.assertIn("milknie **Bartek**", fields["kto by ucichł"])
        self.assertNotIn("Czarek", fields["kto by ucichł"])
        self.assertIn("znika „szlifierka”", fields["które tematy"])
        self.assertLess(max(map(len, fields.values())), 1024)
        hidden = await self.bot._parallel_reply(GUILD, self.channel, (77, "Tajniak"))
        self.assertIn("nie ma kopii", hidden["content"])

    async def test_forgetting_someone_drops_the_copy(self) -> None:
        await self.fill()
        await self.bot._parallel_reply(GUILD, self.channel)
        ctx = mock.Mock(respond=mock.AsyncMock(), author=SimpleNamespace(id=9))
        await self.bot.get_command("admin zapomnij").callback(ctx, "wszystko", SimpleNamespace(id=BARTEK, display_name="Bartek"))
        self.assertIn("nie ma kopii", (await self.bot._parallel_reply(GUILD, self.channel, (BARTEK, "Bartek")))["content"])

    async def test_empty_archive(self) -> None:
        self.assertIn("za mało archiwum", (await self.bot._parallel_reply(GUILD, self.channel))["content"])

    def test_weak_exam_is_admitted(self) -> None:
        from cipereusz_premium.features.parallel import _exam

        checks = [parallel.Check(kind, 0.3, 0.9, False) for kind in ("count", "people", "hours", "after")]
        text = _exam(SimpleNamespace(checks=checks, simulated_month=10, real_month=900))
        self.assertIn("nie wierz w te liczby", text)
        self.assertIn("trafia tu częściej niż symulacja", text)

    async def test_help_lists_the_command(self) -> None:
        ctx = mock.Mock(respond=mock.AsyncMock())
        await self.bot.get_command("pomoc").callback(ctx)
        fields = {item.name: item.value for item in ctx.respond.await_args.kwargs["embed"].fields}
        self.assertIn("**/rownolegly** sztuczny dzien", fields["archiwum"])
        self.assertEqual([name for name, value in fields.items() if len(value) >= 1024], [])


if __name__ == "__main__":
    unittest.main()
