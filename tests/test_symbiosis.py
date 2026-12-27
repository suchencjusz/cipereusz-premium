import io
import os
import random
import tempfile
import unittest
from unittest import mock

try:
    from PIL import Image

    from cipereusz_premium import symbiosis
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import ToolContext, _tool_context
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, FakeChannel

DAY = 86400
PUBLIC, PRIVATE = 5, 66
FILLER = "krzeslo okno zupa rower deszcz ksiazka mleko drzewo most lampa kolano sufit".split()


def message(number: int, at: float, author: int, content: str, channel: int = PUBLIC) -> ArchivedMessage:
    return ArchivedMessage(number, GUILD, channel, author, f"osoba{author}", at, content)


def word_history(days: int = 40, channel: int = PUBLIC, first: int = 1) -> list[ArchivedMessage]:
    """Codziennie szlifierka osoby 1, a zaraz po niej garaz; reszta dnia to osoby 2 i 3 o czym innym."""
    rng = random.Random(1)
    messages = []
    for day in range(days):
        lines = [(0, 1, "moja szlifierka dziala"), (60, 2, "jest w garazu")]
        lines += [
            (3600 * (2 + n), 1 + n % 3, " ".join([*rng.sample(FILLER, 5), "kebab" if n % 2 else "rosol"])) for n in range(12)
        ]
        messages += [message(first + len(messages) + n, day * DAY + at, who, text, channel) for n, (at, who, text) in enumerate(lines)]
    return messages


def neighbourhood(messages: list[ArchivedMessage], base: str, size: int = 10**6) -> symbiosis.WordSymbiosis | None:
    counter = symbiosis.Neighbourhood(base)
    for start in range(0, len(messages), size):
        counter.add(messages[start:start + size])
    return counter.result()


class TestWords(unittest.TestCase):
    def test_neighbours_fans_and_avoiders(self) -> None:
        found = neighbourhood(word_history(), "szlifierka")
        self.assertEqual(found.messages, 40)
        self.assertEqual({bond.key for bond in found.together}, {"garazu", "dziala"})
        self.assertLessEqual({"kebab", "rosol"}, {bond.key for bond in found.apart})
        self.assertEqual([bond.key for bond in found.fans], [1])
        self.assertEqual({bond.key for bond in found.avoiders}, {2, 3})
        self.assertIsNone(neighbourhood(word_history(), "nieznane"))

    def test_same_result_in_pieces(self) -> None:
        self.assertEqual(neighbourhood(word_history(), "szlifierka"), neighbourhood(word_history(), "szlifierka", 7))

    def test_one_day_is_not_a_habit(self) -> None:
        messages = word_history()
        burst = [message(9000 + n, 39 * DAY + 80000 + n, 3, "szlifierka parowoz") for n in range(30)]
        self.assertNotIn("parowoz", {bond.key for bond in neighbourhood(messages + burst, "szlifierka").together})

    def test_time_after_last_use_does_not_count(self) -> None:
        later = [message(9000 + n, (50 + n) * DAY, 4, "calkiem nowa osoba pisze duzo") for n in range(300)]
        self.assertEqual(neighbourhood(word_history() + later, "szlifierka"), neighbourhood(word_history(), "szlifierka"))


class TestPeople(unittest.TestCase):
    def conversations(self, seed: int, linked: bool) -> list[tuple[float, frozenset[int]]]:
        rng = random.Random(seed)
        found = []
        for number in range(900):
            # osoba 1 jest prawie wszedzie, wiec sama obecnosc obok niej nic nie znaczy
            group = {1} if rng.random() < 0.8 else set()
            group |= {person for person in range(2, 9) if rng.random() < 0.3}
            if linked:
                group = group | {3} if 2 in group and rng.random() < 0.7 else group
                group -= {5} if 4 in group else set()
            if len(group) > 1:
                found.append((number * DAY / 3, frozenset(group)))
        return found

    def test_friends_and_strangers(self) -> None:
        found = symbiosis.people_symbiosis(self.conversations(1, linked=True))
        self.assertEqual(found.together[0].key, (2, 3))
        self.assertEqual((found.apart[-1].key, found.apart[-1].observed), ((4, 5), 0))

    def test_random_crowd_has_no_pairs(self) -> None:
        for seed in range(3):
            found = symbiosis.people_symbiosis(self.conversations(seed, linked=False))
            self.assertEqual((found.together, found.apart), ([], []))

    def test_chance_is_exact_when_everyone_talks_equally(self) -> None:
        # szesc par z czterech osob, kazda raz: szansa pary to dokladnie 1/6
        groups = [frozenset(pair) for pair in ((1, 2), (1, 3), (1, 4), (2, 3), (2, 4), (3, 4))]
        self.assertAlmostEqual(symbiosis._chances(groups, [(1, 2)])[2][0], 1 / 6)
        # ktos obecny zawsze i rozmowa wszystkich naraz nie psuja liczenia
        chances = symbiosis._chances([frozenset((1, 2)), frozenset((1, 3)), frozenset((1, 2, 3))], [(1, 2), (1, 9)])
        self.assertAlmostEqual(chances[3][0], 1)
        self.assertAlmostEqual(chances[2][0], 0.5, delta=0.02)
        self.assertEqual(chances[2][1], 0)

    def test_quarter_of_silence_splits_conversations(self) -> None:
        counter = symbiosis.Conversations()
        counter.add([message(1, 0, 1, "a"), message(2, 800, 2, "b"), message(3, 850, 3, "c", PRIVATE)])
        counter.add([message(4, 2000, 3, "d"), message(5, 2100, 1, "e"), message(6, 9000, 2, "sam")])
        with mock.patch.object(symbiosis, "people_symbiosis", side_effect=lambda done: done):
            self.assertEqual(counter.result(), [(0, {1, 2}), (2000, {1, 3})])


class TestChart(unittest.TestCase):
    def test_strength(self) -> None:
        for observed, expected, answer in (
            (12, 2.0, "6× częściej (12, z przypadku 2,0)"), (3, 7.5, "2,5× rzadziej (3, z przypadku 7,5)"),
            (0, 12.4, "ani razu (z przypadku 12)"),
        ):
            self.assertEqual(symbiosis.strength(symbiosis.Bond("x", observed, expected, 9)), answer)

    def test_chart_draws_any_mix(self) -> None:
        def bond(observed: int, expected: float) -> symbiosis.Bond:
            return symbiosis.Bond("🐢" * 9 + "dlugie" * 20, observed, expected, 9)

        for bonds in ([bond(0, 9)], [bond(500, 0.1), bond(0, 9)], [bond(8, 4)], [bond(1, 80)]):
            data = symbiosis.render("symbioza" * 20, [("a", bonds), ("b", bonds)], lambda item: item.key)
            self.assertEqual(Image.open(io.BytesIO(data)).width, 1100)


class TestBotSymbiosis(unittest.IsolatedAsyncioTestCase):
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
        self.channel = FakeChannel(PUBLIC)
        patcher = mock.patch.object(self.bot, "_can_show_from", side_effect=lambda source, _channel: source != PRIVATE)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def call_tool(self, arguments: dict[str, str]) -> tuple[str, ToolContext]:
        context = ToolContext(GUILD, PUBLIC, 1, channel=self.channel)
        token = _tool_context.set(context)
        try:
            return await self.bot.tools.call("symbioza", arguments), context
        finally:
            _tool_context.reset(token)

    async def test_word_reply_skips_private_channels(self) -> None:
        await self.bot.archive.add(word_history())
        await self.bot.archive.add(word_history(channel=PRIVATE, first=5000))
        reply = await self.bot._symbiosis_reply(GUILD, self.channel, "Szlifierka")
        fields = {item.name: item.value for item in reply["embed"].fields}
        self.assertIn("garazu", fields["pada razem z"])
        self.assertIn("**osoba1**", fields["używają ponad normę"])
        self.assertIn("osoba2", fields["prawie nie używają"])
        self.assertIn("wiadomości z tym słowem: 40.", reply["embed"].footer.text)
        self.assertEqual(reply["file"].filename, "symbioza.png")

    async def test_tool_shows_pairs_without_word(self) -> None:
        messages = []
        for number, (_start, group) in enumerate(TestPeople().conversations(1, linked=True)):
            messages += [message(len(messages) + n, number * DAY / 3 + n, who, "hej") for n, who in enumerate(sorted(group), 1)]
        await self.bot.archive.add(messages)
        facts, context = await self.call_tool({})
        self.assertIn("trzymają się razem: osoba2 + osoba3", facts)
        self.assertIn("osoba4 + osoba5 ani razu", facts)
        self.assertEqual(context.meme[1], "symbioza.png")

    async def test_help_fits_in_discord_fields(self) -> None:
        ctx = mock.Mock(respond=mock.AsyncMock())
        await self.bot.get_command("pomoc").callback(ctx)
        embed = ctx.respond.await_args.kwargs["embed"]
        fields = {item.name: item.value for item in embed.fields}
        self.assertIn("bot", embed.description)
        # discord odrzuca embed dluzszy niz 6000 znakow
        self.assertLessEqual(len(embed), 6000)
        self.assertIn("**/symbioza** co trzyma", fields["słowa i osoby"])
        # bot ucina pole na 1024 znakach, wiec pelne pole to juz urwana lista
        self.assertEqual([name for name, value in fields.items() if len(value) >= 1024], [])

    async def test_nothing_to_show(self) -> None:
        for word, answer in (("", "za mało"), ("dwa slowa", "jedno słowo"), ("123", "jedno słowo"), ("nieznane", "nikt")):
            self.assertIn(answer, (await self.bot._symbiosis_reply(GUILD, self.channel, word))["content"])
            facts, context = await self.call_tool({"slowo": word})
            self.assertIn(answer, facts)
            self.assertIsNone(context.meme)


if __name__ == "__main__":
    unittest.main()
