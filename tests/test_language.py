import os
import random
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

try:
    from PIL import Image

    from cipereusz_premium import language
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features import language as feature
    from cipereusz_premium.language import Language, Speaker
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_anomaly import png
from tests.test_bot import GUILD, KLAKSON, ZENOBI, FakeChannel

COLORS = {
    "czerwony": (220, 30, 20), "żółty": (230, 200, 30), "zielony": (30, 180, 50), "niebieski": (30, 60, 220),
    "różowy": (220, 40, 200), "ciemny": (20, 20, 25), "jasny": (240, 240, 240), "szary": (130, 130, 130),
}


def world(count: int, seed: int = 1) -> dict[int, language.Features]:
    rng = random.Random(seed)
    contents = [name for name, kind in language.KINDS.items() if kind == "treść"]
    return {
        number: frozenset((rng.choice(list(COLORS)), rng.choice(language._SHAPES), *rng.choices(contents, k=rng.randint(0, 2))))
        for number in range(1, count + 1)
    }


class TestLook(unittest.TestCase):
    def test_colour_and_shape(self) -> None:
        for name, color in COLORS.items():
            with self.subTest(name):
                self.assertEqual(language.look(png(color, (200, 100))), [name, "szeroki"])
        self.assertEqual(language.look(png((20, 20, 20), (100, 200)))[1], "wysoki")
        self.assertEqual(language.look(png((20, 20, 20), (100, 105)))[1], "kwadratowy")

    def test_content_comes_from_the_description(self) -> None:
        cases = {
            "Rudy kotek śpi na kanapie obok psa.": ["kot", "pies"],
            "Mężczyzna je kebaba w samochodzie.": ["człowiek", "jedzenie", "pojazd"],
            "Zrzut ekranu z gry.": ["ekran"],
            "Żaba na tle gór.": ["inne zwierzę"],
            "Kotwica i kotlina, piwnica zupełnie pusta od miesiąca.": [],
            # przepisany napis nie mowi, co jest na obrazku
            "Czarne tło, a na nim „pies zjadł kebab”.": ["napis"],
            "": [],
        }
        for description, expected in cases.items():
            with self.subTest(description):
                self.assertEqual(language.content(description), expected)


class TestLanguage(unittest.TestCase):
    def test_understanding_grows_from_chance_to_a_shared_dictionary(self) -> None:
        for seed in range(5):
            rng = random.Random(seed)
            spoken, pictures = Language.new(rng), world(200, seed)
            for day in range(20):
                spoken.night(pictures, str(day), rng)
            self.assertLess(spoken.nights[0].score, 0.75)
            self.assertGreater(spoken.nights[-1].score, 0.95)
            self.assertGreater(spoken.nights[-1].words, spoken.nights[0].words)
            self.assertGreaterEqual(len(spoken.dictionary()), 18)

    def test_score_is_about_words_not_a_leak(self) -> None:
        rng = random.Random(3)
        pictures = world(200)
        spoken = Language.new(rng)
        for day in range(20):
            spoken.night(pictures, str(day), rng)
        # ten sam mowiacy, ale sluchajacy nie zna jezyka
        spoken.speakers[1] = Speaker(place=spoken.speakers[1].place)
        hits = 0
        for _ in range(2000):
            hits += spoken._talk(language.draw(list(pictures.values()), rng), *spoken.speakers, rng, False)
        self.assertAlmostEqual(hits / 2000, language.CHANCE, delta=0.04)

    def test_exam_teaches_nothing_and_language_survives_saving(self) -> None:
        rng = random.Random(1)
        spoken = Language.new(rng)
        spoken.night(world(100), "a", rng)
        before = [speaker.words for speaker in Language.load(spoken.dump()).speakers]
        spoken.night(world(100), "b", rng, rounds=0)
        self.assertEqual([speaker.words for speaker in spoken.speakers], before)
        self.assertEqual(Language.load(spoken.dump()), spoken)

    def test_identical_pictures_do_not_hang_or_crash(self) -> None:
        rng = random.Random(1)
        spoken = Language.new(rng)
        same = {number: frozenset(("szary", "szeroki")) for number in range(30)}
        self.assertEqual(spoken.night(same, "a", rng).score, 0)
        self.assertIsNone(spoken.puzzle(same, rng))
        self.assertIsNone(spoken.puzzle({}, rng))

    def test_puzzle_uses_only_agreed_words_and_has_one_answer(self) -> None:
        rng = random.Random(2)
        spoken, pictures = Language.new(rng), world(100)
        for day in range(20):
            spoken.night(pictures, str(day), rng)
        agreed = spoken.dictionary()
        for _ in range(50):
            puzzle = spoken.puzzle(pictures, rng)
            meant = {agreed[word] for word in puzzle.words}
            fitting = [index for index, number in enumerate(puzzle.pictures) if meant <= pictures[number]]
            self.assertEqual(fitting, [puzzle.answer])

    def test_three_guesses_a_day(self) -> None:
        both = {"raba": {"kot": 0.9}}
        spoken = Language([Speaker(dict(both)), Speaker(dict(both))])
        self.assertEqual([spoken.guess("raba", "pies", 7, "a") for _ in range(4)], [False] * 3 + [None])
        self.assertTrue(spoken.guess("raba", "kot", 7, "b"))
        self.assertEqual(spoken.solved, {"kot": 7})


class TestBotLanguage(unittest.IsolatedAsyncioTestCase):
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

    async def fill(self, *, channel: int = 5) -> None:
        for color in COLORS.values():
            for size in ((90, 40), (40, 90), (60, 60)):
                await self.bot.gallery.add(
                    png(color, size), guild_id=GUILD, channel_id=channel, user_id=KLAKSON.id, username="Klakson"
                )

    async def learn(self, nights: int = 25) -> Language:
        _, features = await self.bot._language_pictures(GUILD)
        spoken = None
        for _ in range(nights):
            spoken = await self.bot._language_lesson(GUILD, spoken, features)
        return spoken

    async def test_first_use_starts_the_language_and_later_shows_a_puzzle(self) -> None:
        await self.fill()
        reply = await self.bot._language_reply(self.channel)
        self.assertEqual(len((await self.bot._load_language(GUILD)).nights), 1)
        await self.learn()
        reply = await self.bot._language_reply(self.channel)
        self.assertEqual(Image.open(reply["file"].fp).size, (830, 830))
        self.assertEqual(len(reply["view"].children), 4)
        # tlumaczen nie wolno zdradzic
        text = " ".join(field.value for field in reply["embed"].fields if "szyk" not in field.value)
        for meaning in COLORS:
            self.assertNotIn(meaning, text)

    async def test_too_few_pictures(self) -> None:
        self.assertIn("za mało obrazków", (await self.bot._language_reply(self.channel))["content"])

    async def test_hidden_pictures_teach_but_are_not_shown(self) -> None:
        await self.fill(channel=77)
        self.channel.guild.get_channel_or_thread = lambda _id: None
        await self.learn()
        self.assertNotIn("file", await self.bot._language_reply(self.channel))

    async def test_each_picture_is_measured_once(self) -> None:
        await self.fill()
        with mock.patch.object(language, "look", wraps=language.look) as look:
            await self.bot._language_pictures(GUILD)
            await self.bot._language_pictures(GUILD)
        self.assertEqual(look.call_count, 24)

    async def test_one_lesson_a_night(self) -> None:
        await self.fill()
        with (
            mock.patch.object(CipekBot, "guilds", new_callable=mock.PropertyMock, return_value=[SimpleNamespace(id=GUILD)]),
            mock.patch.object(feature, "_now_local") as now,
        ):
            for day, hour, expected in ((1, 2, 0), (1, 3, 1), (1, 4, 1), (2, 3, 2)):
                now.return_value = feature.discord.utils.utcnow().replace(year=2026, month=12, day=day, hour=hour)
                await self.bot.language_watchdog.coro(self.bot)
                spoken = await self.bot._load_language(GUILD)
                self.assertEqual(len(spoken.nights) if spoken else 0, expected)

    async def test_answers_are_counted_once_per_person(self) -> None:
        await self.fill()
        await self.learn()
        view = (await self.bot._language_reply(self.channel))["view"]
        good = view.puzzle.answer
        for user, index in ((KLAKSON, good), (KLAKSON, good), (ZENOBI, (good + 1) % 4)):
            interaction = SimpleNamespace(user=user, response=SimpleNamespace(send_message=mock.AsyncMock()))
            await view.children[index].callback(interaction)
            self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])
        spoken = await self.bot._load_language(GUILD)
        self.assertEqual((spoken.human_hits, spoken.human_tries), (1, 2))

    async def test_guessing_words_and_forgetting_the_person(self) -> None:
        await self.fill()
        word, meaning = next(iter((await self.learn()).dictionary().items()))
        wrong = "kot" if meaning != "kot" else "pies"
        self.assertIn("❌", await self.bot._guess_word(GUILD, ZENOBI.id, word, wrong))
        self.assertIn("nie ma takiego", await self.bot._guess_word(GUILD, ZENOBI.id, "xyz", wrong))
        self.assertIn("🔓", await self.bot._guess_word(GUILD, ZENOBI.id, word.upper(), meaning))
        self.assertIn("już odgadnięte", await self.bot._guess_word(GUILD, KLAKSON.id, word, meaning))
        embed = (await self.bot._language_reply(self.channel))["embed"]
        self.assertTrue(any(meaning in field.value and str(ZENOBI.id) in field.value for field in embed.fields))
        with mock.patch.object(CipekBot, "guilds", new_callable=mock.PropertyMock, return_value=[SimpleNamespace(id=GUILD)]):
            await self.bot._forget_in_language(ZENOBI.id)
        self.assertEqual((await self.bot._load_language(GUILD)).solved, {})
