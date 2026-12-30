import os
import random
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

try:
    from cipereusz_premium import science
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.science import DAY, WINDOW, Study, Trial
    from cipereusz_premium.voicelog import Visit
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, ZENOBI, FakeChannel


def visit(user_id: int, start: float, end: float, afk: bool = False) -> Visit:
    return Visit(0, GUILD, user_id, "x", 1, "glosowy", start, end, afk, True, False)


def pairs(count: int) -> list[Trial]:
    return [Trial(index * 7200.0, index % 2 == 0, index % 2 == 0) for index in range(count * 2)]


class TestScience(unittest.TestCase):
    def test_every_pair_has_one_of_each(self) -> None:
        trials: list[Trial] = []
        rng = random.Random(1)
        for _ in range(40):
            trials.append(Trial(0, science.next_treated(trials, rng), True))
        halves = [(trials[i].treated, trials[i + 1].treated) for i in range(0, 40, 2)]
        self.assertTrue(all(first != second for first, second in halves))
        self.assertEqual(len(set(halves)), 2)

    def test_verdicts(self) -> None:
        trials = pairs(12)
        self.assertEqual(science.analyze(trials, [3, 1] * 12).verdict, "potwierdzono")
        self.assertEqual(science.analyze(trials, [1, 3] * 12).verdict, "jest odwrotnie")
        self.assertEqual(science.analyze(trials, [3, 1, 1, 3] * 6).verdict, "nie potwierdzono")
        self.assertEqual(science.analyze(trials, [0, 0] * 12).p_value, 1.0)
        self.assertEqual(science.analyze(pairs(4), [3, 1] * 4).verdict, "za mało danych")
        self.assertEqual(science.analyze([], []).verdict, "za mało danych")
        for trial in trials:
            trial.sent = False
        self.assertEqual(science.analyze(trials, [3, 1] * 12).verdict, "za mało danych")

    def test_unfinished_pair_is_left_out(self) -> None:
        result = science.analyze([*pairs(12), Trial(0, True, True)], [3, 1] * 12 + [1000])
        self.assertEqual((result.pairs, result.treated, result.control), (12, 3.0, 1.0))

    def test_only_new_people_on_voice_count(self) -> None:
        at = 10_000.0
        visits = [
            visit(1, at - 500, at + 900),            # juz siedzial
            visit(2, at - 500, at - 60), visit(2, at + 30, at + 900),  # rozlaczylo go na chwile
            visit(3, at + 60, at + 90), visit(3, at + 1000, at + 2000),  # wszedl dwa razy, jedna osoba
            visit(4, at + WINDOW + 1, at + 9000),    # za pozno
            visit(5, at + 60, at + 900, afk=True),
        ]
        self.assertEqual(science.joined(visits, at), 1)

    def test_end_and_next_hypothesis(self) -> None:
        study = Study(1, "mem", "glosowy", 0)
        self.assertFalse(science.is_over(study, pairs(30), 13 * DAY))
        self.assertTrue(science.is_over(study, pairs(10), 14 * DAY))
        self.assertFalse(science.is_over(study, pairs(9), 14 * DAY))
        self.assertTrue(science.is_over(study, [], 28 * DAY))

        past = [Study(i, *pair, started=i + 1.0) for i, pair in enumerate(science.HYPOTHESES)]
        self.assertEqual(science.next_hypothesis(past[:2], science.HYPOTHESES), science.HYPOTHESES[2])
        self.assertEqual(science.next_hypothesis(past, science.HYPOTHESES), science.HYPOTHESES[0])
        self.assertIsNone(science.next_hypothesis([], []))


class TestBotScience(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "RANDOM_CHANNEL_ID": "0",
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        for store in (self.bot.memory, self.bot.archive, self.bot.voicelog):
            await store.open()
            self.addAsyncCleanup(store.close)
        self.channel = FakeChannel(5)
        self.guild = SimpleNamespace(id=GUILD)
        self.bot.last_activity[GUILD] = datetime.now(timezone.utc) - timedelta(minutes=5)

    async def _trial(self) -> bool:
        return await self.bot._science_trial(self.guild, self.channel, ZENOBI.id, "Zenobi")

    async def test_one_trial_sends_and_the_other_is_silent(self) -> None:
        with (mock.patch.object(self.bot, "_maybe_send_image_message", return_value=True) as send,
              mock.patch.object(self.bot, "_poke") as poke):
            self.assertTrue(await self._trial())
            self.assertTrue(await self.bot._science_measuring(GUILD))
            self.assertTrue(await self._trial())
        study = (await self.bot.archive.studies(GUILD))[0]
        # bez obrazkow w archiwum nie ma z czego robic mema
        self.assertEqual((study.action, study.effect), ("obrazek", "wiadomosci"))
        trials = await self.bot.archive.trials(study.id)
        self.assertEqual(sorted(trial.treated for trial in trials), [False, True])
        self.assertTrue(all(trial.sent == trial.treated for trial in trials))
        send.assert_awaited_once()
        poke.assert_not_called()
        self.assertEqual([kind for kind, *_ in await self.bot.archive.pokes(GUILD)], ["obrazek"])

    async def test_failed_send_stays_in_its_group(self) -> None:
        with mock.patch.object(self.bot, "_maybe_send_image_message", side_effect=RuntimeError):
            for _ in range(2):
                try:
                    await self._trial()
                except RuntimeError:
                    pass
        trials = await self.bot.archive.trials(1)
        self.assertEqual(sorted((trial.treated, trial.sent) for trial in trials), [(False, False), (True, False)])

    async def test_switched_off(self) -> None:
        self.bot.config.science_enabled = False
        self.assertFalse(await self._trial())
        self.assertEqual(await self.bot.archive.studies(GUILD), [])

    async def _finished_study(self) -> None:
        start = time.time() - 15 * DAY
        await self.bot.archive.add_study(GUILD, "obrazek", "wiadomosci", start)
        messages = []
        for index in range(24):
            at = start + index * DAY / 2
            trial_id = await self.bot.archive.add_trial(1, at, index % 2 == 0)
            if index % 2 == 0:
                await self.bot.archive.mark_trial_sent(trial_id)
            count = 5 if index % 2 == 0 else 1
            messages += [ArchivedMessage(index * 10 + n + 1, GUILD, 5, ZENOBI.id, "Zenobi", at + 60 + n, "x") for n in range(count)]
        await self.bot.archive.add(messages)

    async def test_publishes_once_and_then_takes_a_break(self) -> None:
        await self._finished_study()
        hidden = (await self.bot._science_embed(GUILD)).description
        self.assertIn("nie zdradzę", hidden)
        self.assertNotIn("obraz", hidden)
        with (mock.patch.object(self.bot, "_pick_text_channel", return_value=self.channel),
              mock.patch.object(self.bot, "_compose", side_effect=TimeoutError),
              mock.patch.object(self.channel, "send", mock.AsyncMock()) as send):
            self.assertTrue(await self.bot._publish_science(self.guild))
            self.assertFalse(await self.bot._publish_science(self.guild))
        send.assert_awaited_once()
        embed = send.await_args.kwargs["embed"]
        fields = {field.name: field.value for field in embed.fields}
        self.assertIn("wniosek: potwierdzono", fields)
        self.assertIn("ze mną: **5,0** wiadomości\nbeze mnie: **1,0**", fields["wyniki (średnio w godzinę)"])
        self.assertIn("**potwierdzono**", (await self.bot._science_embed(GUILD)).fields[0].value)
        # tydzien przerwy, potem inna hipoteza
        self.assertFalse(await self._trial())
        with (mock.patch("time.time", return_value=time.time() + 8 * DAY),
              mock.patch.object(self.bot, "_maybe_send_image_message", return_value=True)):
            self.assertTrue(await self._trial())
        self.assertEqual((await self.bot.archive.studies(GUILD))[1].effect, "glosowy")

    async def test_waits_with_paper_until_someone_writes(self) -> None:
        await self._finished_study()
        self.bot.last_activity[GUILD] -= timedelta(hours=1)
        self.assertFalse(await self.bot._publish_science(self.guild))
        self.assertIsNone((await self.bot.archive.studies(GUILD))[0].ended)


if __name__ == "__main__":
    unittest.main()
