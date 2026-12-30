import asyncio
import os
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

try:

    from cipereusz_premium import prophecy, rhythm, words
    from cipereusz_premium.archive import Archive, ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import BOT, GUILD, KLAKSON, ZENOBI, FakeChannel, make_message

DAY = 86400


def row(message_id: int, author: SimpleNamespace, at: float, content: str, channel: int = 5) -> ArchivedMessage:
    return ArchivedMessage(message_id, GUILD, channel, author.id, author.display_name, at, content)


class TestArchive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.archive = Archive(f"{directory.name}/a.sqlite3")
        await self.archive.open()
        self.addAsyncCleanup(self.archive.close)

    async def test_add_edit_delete_and_forget(self) -> None:
        self.assertEqual(await self.archive.add([row(1, ZENOBI, 10, "a"), row(2, KLAKSON, 20, "b")]), 2)
        self.assertEqual(await self.archive.add([row(1, ZENOBI, 10, "a"), row(3, ZENOBI, 30, "c")]), 1)
        await self.archive.edit(2, "poprawione")
        await self.archive.delete([3])
        self.assertEqual([(m.id, m.content) for m in await self.archive.messages(GUILD)], [(1, "a"), (2, "poprawione")])
        self.assertEqual(await self.archive.forget_user(ZENOBI.id), 1)
        self.assertEqual(await self.archive.summary(GUILD), (1, 20, 20))

    async def test_silences_newest_first_and_pokes_get_answers(self) -> None:
        await self.archive.add([
            row(1, ZENOBI, 0, "x"), row(2, KLAKSON, 5000, "przerwał"), row(3, ZENOBI, 5100, "y"),
            row(4, KLAKSON, 20000, "drugi raz"),
        ])
        silences = await self.archive.silences(GUILD, 4000, before=10**9)
        self.assertEqual([(s.message_id, s.seconds) for s in silences], [(4, 14900), (2, 5000)])

        await self.archive.add_poke(GUILD, "mem", 21000, 20000)
        await self.archive.answer_pokes(GUILD, 21600)
        await self.archive.answer_pokes(GUILD, 22000)
        self.assertEqual(await self.archive.pokes(GUILD), [("mem", 21000, 20000, 21600)])


class TestWords(unittest.TestCase):
    def test_server_words_skip_names_and_normal_polish(self) -> None:
        messages = []
        for day in range(6):
            for author in range(4):
                messages.append((author, f"o{author}", day * DAY + author, "ale szmulek dzisiaj zenobi idzie do domu"))
                messages.append((author, f"o{author}", day * DAY + author + 1, "szmulek szmulek"))
        corpus = words.Corpus.build(messages)
        found = [entry.word for entry in words.server_words(corpus, {"zenobi"})]
        self.assertEqual(found, ["szmulek"])

    def test_dead_word_is_old_and_used_by_many(self) -> None:
        old = [(a, f"o{a}", d * DAY + a, "kremowka kremowka") for d in range(6) for a in range(3)]
        new = [(0, "o0", 200 * DAY, "dzisiaj nic")]
        corpus = words.Corpus.build(old + new)
        dead = words.dead_words(corpus)
        self.assertEqual([entry.word for entry in dead], ["kremowka"])
        self.assertEqual(dead[0].last, 5 * DAY + 2)

    def test_superword_glues_overlapping_words(self) -> None:
        glued, parts = words.superword(["kolanko lanko kokos ankowiec", "kosmos mostek tekla"], seed=1)
        self.assertGreaterEqual(len(parts), 3)
        for left, right in zip(parts, parts[1:]):
            self.assertTrue(any(left.endswith(right[:n]) for n in range(2, 6)), (left, right))

    def test_scribe_finds_shared_suffix_but_not_one_persons_habit(self) -> None:
        rng = random.Random(3)
        base = "dzisiaj idziemy razem kupic chleb mleko piwo potem wieczorem gramy kolega dobrze".split()
        messages = []
        for index in range(1500):
            author = index % 5
            text = [w + "ex" if author < 3 and rng.random() < 0.3 else w for w in rng.sample(base, 6)]
            messages.append((author, f"o{author}", index * 600, " ".join(text)))
        rules = words.scribe_rules(words.Corpus.build(messages))
        self.assertTrue(rules)
        self.assertEqual(rules[0].key, ("koniec", "", "ex"))

        # ten sam zwyczaj u jednej osoby to jej maniera, nie gramatyka serwera
        solo = [(a, n, t, s if a == 0 else " ".join(w.removesuffix("ex") for w in s.split())) for a, n, t, s in messages]
        self.assertFalse([r for r in words.scribe_rules(words.Corpus.build(solo)) if r.key == ("koniec", "", "ex")])


class TestProphecy(unittest.TestCase):
    def test_hidden_words_are_found_and_drawn(self) -> None:
        rng = random.Random(5)
        letters = [rng.choice("abcdefghijklmnoprstuwyz") for _ in range(4000)]
        for index, letter in enumerate("kebab"):
            letters[100 + index * 30] = letter
        for index, letter in enumerate("wodka"):
            letters[131 + index * 30] = letter
        found = prophecy.search("".join(letters), "kebab", "wodka")
        self.assertIsNotNone(found)
        self.assertEqual(found.first.skip, 30)
        self.assertTrue(prophecy.render(found).startswith(b"\x89PNG"))

    def test_ugly_words_are_refused(self) -> None:
        self.assertTrue(prophecy.is_banned("Śmierć"))
        self.assertTrue(prophecy.is_banned("grubas"))
        self.assertFalse(prophecy.is_banned("zenobi"))

    def test_label_points_to_message(self) -> None:
        text = prophecy.Text(["ala ma", "kota"], ["pierwsza", "druga"])
        self.assertEqual(text.letters, "alamakota")
        self.assertEqual(text.label_at(4), "pierwsza")
        self.assertEqual(text.label_at(5), "druga")


class TestRhythm(unittest.TestCase):
    def activity(self, days: list[date], hour: int, voice: bool = False) -> rhythm.Activity:
        hours: dict[int, tuple[int, int]] = {}
        voice_hours = []
        for day in days:
            stamp = int(datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc).timestamp() // 3600)
            if voice:
                voice_hours.append(stamp)
            else:
                hours[stamp] = (10, 3)
        return rhythm.Activity(hours, voice_hours, timezone.utc)

    def test_weekly_evening_is_a_rhythm_and_missing_one_is_noticed(self) -> None:
        today = date(2026, 12, 17)  # czwartek
        thursdays = [today - timedelta(weeks=n) for n in range(1, 9)]
        activity = self.activity(thursdays, 20, voice=True)
        self.assertEqual(rhythm.find_slots(activity, today), [rhythm.Slot(3, 20, 8)])
        self.assertEqual(rhythm.missed_slot(activity, datetime(2026, 12, 17, 22, tzinfo=timezone.utc)).hour, 20)
        self.assertIsNone(rhythm.missed_slot(activity, datetime(2026, 12, 17, 21, tzinfo=timezone.utc)))

    def test_every_evening_is_not_a_weekly_rhythm(self) -> None:
        today = date(2026, 12, 17)
        activity = self.activity([today - timedelta(days=n) for n in range(1, 57)], 20)
        self.assertEqual(rhythm.find_slots(activity, today), [])

    def test_detonator_r_and_choice(self) -> None:
        values = rhythm.r_values(
            [("mem", 1000, 0, 1100), ("zaczepka", 1000, 0, 1000 + 9000), ("pytanie", 1000, 0, None)], now=10**6
        )
        self.assertAlmostEqual(values["mem"][0], 100 / 1100)
        self.assertAlmostEqual(values["zaczepka"][0], 9000 / 10000)
        self.assertAlmostEqual(values["pytanie"][0], rhythm.CAP_SECONDS / (1000 + rhythm.CAP_SECONDS))
        self.assertEqual(rhythm.choose({"mem": [0.1] * 5, "obrazek": [0.9]}, ["mem", "obrazek"]), "obrazek")
        always = {kind: [0.9] * 5 for kind in rhythm.KINDS} | {"pytanie": [0.1] * 5}
        picks = [rhythm.choose(always, rhythm.KINDS, random.Random(i)) for i in range(200)]
        self.assertGreater(picks.count("pytanie"), 140)


class TestBotArchive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "RANDOM_REPLY_CHANCE": "0", "IMAGE_REPLY_CHANCE": "0", "RANDOM_CHANNEL_ID": "0",
            "OPENROUTER_PAID_MODEL": "", "GROQ_FALLBACK_MODEL": "none",
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        self.assertTrue(self.bot.config.archive_path.endswith("archiwum.sqlite3"))
        user = SimpleNamespace(**vars(BOT), mentioned_in=lambda m: any(u.id == BOT.id for u in m.mentions))
        patcher = mock.patch.object(CipekBot, "user", new=user)
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.bot.memory.open()
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.requests: list[dict] = []
        self.answers: list[str] = []
        self.bot.llm.client.chat.completions.create = self._create

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        message = SimpleNamespace(content=self.answers.pop(0), tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    async def test_live_messages_are_archived_and_deletes_follow(self) -> None:
        channel = FakeChannel(5)
        await self.bot.on_message(make_message(1, ZENOBI, "siema", channel))
        await self.bot.on_message(make_message(2, BOT, "bot nie idzie do archiwum", channel))
        await self.bot.on_message(make_message(3, KLAKSON, "!nieznana_komenda", channel))
        self.assertEqual([m.content for m in await self.bot.archive.messages(GUILD)], ["siema"])

        await self.bot.on_raw_message_edit(SimpleNamespace(message_id=1, guild_id=None, data={"content": "siemka"}))
        self.assertEqual((await self.bot.archive.messages(GUILD))[0].content, "siemka")
        await self.bot.on_raw_message_delete(SimpleNamespace(message_id=1))
        self.assertEqual(await self.bot.archive.messages(GUILD), [])

    @staticmethod
    def _history(channel_id: int, count: int) -> FakeChannel:
        channel = FakeChannel(channel_id)
        channel.past = [
            make_message(channel_id * 10_000 + i, ZENOBI, f"wiadomość {i}", channel) for i in range(1, count + 1)
        ]
        return channel

    async def test_download_fills_gap_behind_many_known_messages(self) -> None:
        channel, report, guild = self._history(5, 2000), FakeChannel(6), SimpleNamespace(id=GUILD)
        await self.bot._download_history(guild, [channel], report)
        self.assertIn("nowych 2000", report.sent[-1])
        # przerwa w dzialaniu bota, po ktorej na zywo doszlo ponad 1000 wiadomosci
        await self.bot.archive.delete(message.id for message in channel.past[500:900])
        await self.bot._download_history(guild, [channel], report)
        self.assertIn("nowych 400, razem 2000", report.sent[-1])

    async def test_download_goes_on_after_broken_channel_and_says_so(self) -> None:
        broken, working, report = FakeChannel(5), self._history(7, 3), FakeChannel(6)
        broken.name = "zepsuty"

        async def history(**_kwargs):
            raise RuntimeError("discord padł")
            yield

        broken.history = history
        with self.assertLogs("cipereusz_premium.features.archive", "ERROR"):
            await self.bot._download_history(SimpleNamespace(id=GUILD), [broken, working], report)
        self.assertIn("nowych 3", report.sent[-1])
        self.assertIn("#zepsuty", report.sent[-1])

    async def _night(self, guild: SimpleNamespace, day: int, hour: int = 3) -> None:
        await self.bot._start_night_download(guild, datetime(2026, 12, day, hour))
        await asyncio.gather(*self.bot._archive_tasks)

    async def test_night_download_is_silent_and_reads_only_new_every_few_days(self) -> None:
        channel = self._history(5, 3)
        guild = SimpleNamespace(id=GUILD, me=None, text_channels=[channel])
        await self._night(guild, 10, hour=12)
        self.assertEqual(channel.history_args, {})
        # za pierwszym razem cala historia, a zmieniona wczesniej tresc zostaje
        await self.bot.archive.add([row(50_001, ZENOBI, 10, "poprawione")])
        await self._night(guild, 10)
        self.assertIsNone(channel.history_args["after"])
        messages = await self.bot.archive.messages(GUILD)
        self.assertEqual(sorted(m.content for m in messages), ["poprawione", "wiadomość 2", "wiadomość 3"])

        channel.history_args = {}
        await self._night(guild, 12)
        self.assertEqual(channel.history_args, {})
        await self._night(guild, 13)
        age = datetime.now(timezone.utc) - channel.history_args["after"]
        self.assertAlmostEqual(age.total_seconds(), 3600, delta=60)
        self.assertEqual(channel.sent, [])

    async def test_night_download_returns_next_night_after_error(self) -> None:
        broken, working = FakeChannel(5), self._history(7, 3)
        guild = SimpleNamespace(id=GUILD, me=None, text_channels=[broken, working])
        with mock.patch.object(broken, "history", side_effect=RuntimeError("discord padł")):
            with self.assertLogs("cipereusz_premium.features.archive", "ERROR"):
                await self._night(guild, 10)
        self.assertEqual((await self.bot.archive.summary(GUILD))[0], 3)
        await self._night(guild, 10, hour=4)
        self.assertEqual(broken.history_args, {})
        await self._night(guild, 11)
        self.assertIsNone(broken.history_args["after"])
        self.assertIsNotNone(working.history_args["after"])
        self.assertEqual(broken.sent + working.sent, [])

    async def test_tape_recalls_the_last_equally_long_silence(self) -> None:
        tz = timezone(timedelta(hours=1))
        old = datetime(2026, 11, 3, 12, tzinfo=tz).timestamp()
        await self.bot.archive.add([
            row(1, ZENOBI, old, "nudy"), row(2, KLAKSON, old + 5 * 3600, "żyjecie? kupiłem nowe kolano"),
        ])
        now = datetime(2026, 12, 10, 18, tzinfo=tz)
        self.bot.last_activity[GUILD] = now - timedelta(hours=4)
        guild = SimpleNamespace(id=GUILD, get_member=lambda _id: None)
        with mock.patch("cipereusz_premium.features.rhythm._get_local_tz", return_value=tz):
            silence = await self.bot._tape(guild, now)
            self.assertEqual(silence.message_id, 2)
            target, situation = await self.bot._tape_poke(guild, silence, now, ("10", "Zenobi"))
        self.assertEqual(target, ("10", "Zenobi"))
        self.assertIn("03.11.2026", situation)
        self.assertIn("kupiłem nowe kolano", situation)
        await self.bot._tape_used(GUILD, 2)
        self.assertIsNone(await self.bot._tape(guild, now))

    async def test_detonator_logs_what_it_sent(self) -> None:
        channel = FakeChannel(5)
        self.bot.last_activity[GUILD] = datetime.now(timezone.utc) - timedelta(hours=2)
        self.answers = ["@Zenobi co tam"]
        with mock.patch("cipereusz_premium.rhythm.choose", return_value="zaczepka"):
            sent = await self.bot._detonate(SimpleNamespace(id=GUILD), channel, ZENOBI.id, "Zenobi")
        self.assertEqual(sent, "zaczepka")
        kind, at, before, answered = (await self.bot.archive.pokes(GUILD))[0]
        self.assertEqual(kind, "zaczepka")
        self.assertAlmostEqual(at - before, 7200, delta=5)
        self.assertIsNone(answered)

    async def test_prophecy_command_finds_words_in_chat(self) -> None:
        rng = random.Random(7)
        letters = [rng.choice("abcdefghijklmnoprstuwyz") for _ in range(3000)]
        for index, letter in enumerate("kebab"):
            letters[200 + index * 25] = letter
        for index, letter in enumerate("zenek"):
            letters[226 + index * 25] = letter
        text = "".join(letters)
        start = datetime(2026, 11, 5, 12, tzinfo=timezone.utc).timestamp()
        await self.bot.archive.add([row(i + 1, ZENOBI, start + i, text[i * 100:(i + 1) * 100]) for i in range(30)])
        reply = await self.bot._prophecy_reply(GUILD, "Kebab", "Zenek")
        self.assertIn("KEBAB", reply["content"])
        self.assertIn("co 25. literę", reply["content"])
        self.assertIn("05.11.2026", reply["content"])
        self.assertIn("file", reply)
        self.assertEqual((await self.bot._prophecy_reply(GUILD, "trupy", "zenek"))["content"], "tego wyrocznia nie czyta")
        self.assertIn("od 5 do", (await self.bot._prophecy_reply(GUILD, "sejm", "zenek"))["content"])

    async def test_night_prophecy_skips_short_words(self) -> None:
        self.bot.config.prophecy_days = 1
        self.bot._names = mock.AsyncMock(return_value=["Kizz", "Zenobi"])
        self.bot._chat_letters = mock.AsyncMock(return_value=SimpleNamespace(letters="abc" * 100))
        tried: list[tuple[str, str]] = []

        def search(_letters, first, second, _hits=None):
            tried.append((first, second))
            return None

        with mock.patch("cipereusz_premium.prophecy.search", side_effect=search):
            await self.bot._night_prophecy(SimpleNamespace(id=GUILD))
        self.assertTrue(tried)
        self.assertEqual({first for first, _ in tried}, {"zenobi"})
        self.assertTrue(all(len(second) >= 5 for _, second in tried))

    async def test_dictionary_definitions_come_from_one_request_and_stay(self) -> None:
        messages = [
            row(i * 10 + a, author, d * DAY + a, "znowu szmulek, szmulek jest dobry")
            for i, d in enumerate(range(5)) for a, author in enumerate([ZENOBI, KLAKSON, SimpleNamespace(id=30, display_name="Ola")])
        ]
        await self.bot.archive.add(messages)
        guild = SimpleNamespace(id=GUILD)
        self.answers = ["szmulek — potrawa narodowa tego serwera, podawana na obiad"]
        embed = await self.bot._dictionary_embed(guild, "")
        self.assertIn("szmulek", embed.description)
        self.assertIn("potrawa narodowa", embed.description)
        embed = await self.bot._dictionary_embed(guild, "Szmulek")
        self.assertIn("potrawa narodowa", embed.description)
        self.assertEqual(len(self.requests), 1)

    async def test_slang_goes_to_persona_until_admin_turns_it_off(self) -> None:
        await self.bot.memory.set_setting(
            f"gramatyka:{GUILD}",
            '{"at": 0, "rules": [{"text": "dopisujecie „-ex” na końcu", "examples": ["piwoex"], "uses": 9, "people": 3}]}',
        )
        self.assertIn("piwoex", (await self.bot._slang_note(GUILD))[0])
        await self.bot.memory.set_setting(f"slang_off:{GUILD}", "1")
        self.assertEqual(await self.bot._slang_note(GUILD), [])

    async def test_missed_weekly_evening_gets_one_quiet_remark(self) -> None:
        tz = timezone.utc
        now = datetime(2026, 12, 17, 22, 10, tzinfo=tz)  # czwartek
        for week in range(1, 9):
            day = now - timedelta(weeks=week)
            await self.bot.archive.add_voice_hour(GUILD, int(day.replace(hour=20, minute=0).timestamp() // 3600))
        channel = FakeChannel(5)
        guild = SimpleNamespace(id=GUILD, me=object(), text_channels=[channel], get_member=lambda _id: None)
        self.bot._last_channel[GUILD] = 5
        self.answers = ["coś cicho dziś, jakby kogoś brakowało"]
        with mock.patch("cipereusz_premium.features.rhythm._get_local_tz", return_value=tz), \
                mock.patch("cipereusz_premium.features.rhythm._now_local", return_value=now), \
                mock.patch.object(self.bot, "get_channel", return_value=channel), \
                mock.patch("cipereusz_premium.features.rhythm.time.time", return_value=now.timestamp()):
            self.assertTrue(await self.bot._check_rhythm(guild))
            self.assertFalse(await self.bot._check_rhythm(guild))
        self.assertEqual(channel.sent, ["coś cicho dziś, jakby kogoś brakowało"])
        prompt = self.requests[0]["messages"][-1]["content"]
        self.assertIn("nikogo nie wymieniaj", prompt)

    async def test_judge_drops_coincidences_and_remembers_verdicts(self) -> None:
        rules = [
            words.Rule("koniec", "", "ex", [("hrabia", "hrabiaex"), ("wiec", "wiecex")], 40, {1, 2, 3}),
            words.Rule("poczatek", "por", "kl", [("porucznik", "klucznik")], 30, {1, 2}),
            words.Rule("zamiana", "ch", "ff", [("ktorych", "ktoryff")], 20, {1, 2}),
        ]
        self.answers = ["1: tak\n2: nie"]
        with mock.patch("cipereusz_premium.words.scribe_rules", return_value=rules):
            saved = await self.bot._refresh_grammar(GUILD, judge=True)
            self.assertEqual([rule["examples"][0] for rule in saved], ["hrabiaex", "ktoryff"])
            self.assertEqual([rule["judged"] for rule in saved], [True, False])
            self.assertIn("porucznik → klucznik", self.requests[0]["messages"][-1]["content"])

            self.answers = ["1: nie"]
            saved = await self.bot._refresh_grammar(GUILD, judge=True)
            self.assertEqual([rule["examples"][0] for rule in saved], ["hrabiaex"])
            # o pierwsze dwie juz nie pyta
            self.assertNotIn("hrabia", self.requests[1]["messages"][-1]["content"])

            # w dzien bez sedziego, werdykty dalej obowiazuja
            saved = await self.bot._refresh_grammar(GUILD)
            self.assertEqual(len(self.requests), 2)
            self.assertEqual([rule["examples"][0] for rule in saved], ["hrabiaex"])

    def test_help_lists_every_command_with_description(self) -> None:
        from cipereusz_premium.features.status import _HELP_GROUPS

        listed = [name for _, names in _HELP_GROUPS for name in names]
        self.assertEqual(sorted(listed), sorted(command.name for command in self.bot.commands if command.name != "admin"))
        for command in self.bot.walk_commands():
            self.assertTrue(command.help, command.name)
            self.assertLessEqual(len(command.help), 100, command.name)

    async def test_forget_command_path_clears_archive(self) -> None:
        await self.bot.archive.add([row(1, ZENOBI, 1, "a"), row(2, KLAKSON, 2, "b")])
        self.assertEqual(await self.bot.archive.forget_user(ZENOBI.id), 1)
        self.assertEqual([m.author_id for m in await self.bot.archive.messages(GUILD)], [KLAKSON.id])


if __name__ == "__main__":
    unittest.main()
