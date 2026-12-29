import io
import os
import tempfile
import unittest
from unittest import mock

try:
    from PIL import Image

    from cipereusz_premium import chain
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import ToolContext, _tool_context
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, FakeChannel

DAY = 86400
PUBLIC, PRIVATE = 5, 66


def history(*texts: str, channel: int = PUBLIC, first: int = 1) -> list[ArchivedMessage]:
    """Jedna wiadomosc dziennie."""
    return [
        ArchivedMessage(first + n, GUILD, channel, 1, "osoba1", (first + n) * DAY, text) for n, text in enumerate(texts)
    ]


HABITS = (*["ide na kebab z baranina"] * 5, *["Kebab z kurczakiem?"] * 3, *["kebab. ale dobry"] * 4)


def count(messages: list[ArchivedMessage], word: str = "kebab", size: int = 10**6) -> chain.WordChain | None:
    counter = chain.Chains(word)
    for start in range(0, len(messages), size):
        counter.add(messages[start:start + size])
    return counter.result()


class TestChains(unittest.TestCase):
    def test_order_and_sentence_ends(self) -> None:
        found = count(history(*HABITS))
        self.assertEqual((found.root.count, found.endings), (12, 4))
        self.assertEqual([(link.word, link.count) for link in found.root.children], [("z", 8)])
        self.assertEqual(found.phrases(), [("kebab z baranina", 5), ("kebab z kurczakiem", 3)])
        self.assertIsNone(count(history(*HABITS), "nieznane"))

    def test_same_result_in_pieces(self) -> None:
        self.assertEqual(count(history(*HABITS)), count(history(*HABITS), size=5))

    def test_path_is_a_text_that_was_said(self) -> None:
        # "z" prowadzi do "zona", ale nigdy po kebabie
        found = count(history(*HABITS, *["ide z zona"] * 9))
        self.assertNotIn("zona", [link.word for link in found.root.children[0].children])

    def test_spam_and_one_day_do_not_count(self) -> None:
        self.assertEqual(count(history("kebab lol " * 50)).root.children, [])
        burst = [ArchivedMessage(n, GUILD, PUBLIC, 1, "osoba1", DAY + n, "kebab parowoz") for n in range(30)]
        self.assertEqual(count(burst).root.children, [])

    def test_new_line_and_link_break_nothing(self) -> None:
        self.assertEqual(
            chain.sentences("kebab\nale https://a.b.pl/kebab.html dobry, serio! no"),
            [["kebab"], ["ale", "dobry", "serio"], ["no"]],
        )

    def test_picture_grows_with_the_tree(self) -> None:
        wide = [f"kebab {'dlugieslowo' * 4}{a * 2} {b * 3} {c * 4} {d * 5} e" for a in "abcdefghi" for b in "klmn" for c in "op" for d in "rs"]
        for texts in (HABITS, wide * 3):
            found = count(history(*texts))
            picture = Image.open(io.BytesIO(chain.render(found)))
            self.assertGreaterEqual(picture.width, 700)
            self.assertLessEqual(found.root.leaves(), chain._MAX_LINKS)


class TestBotChain(unittest.IsolatedAsyncioTestCase):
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

    async def call_tool(self, word: str) -> tuple[str, ToolContext]:
        context = ToolContext(GUILD, PUBLIC, 1, channel=self.channel)
        token = _tool_context.set(context)
        try:
            return await self.bot.tools.call("wzor", {"slowo": word}), context
        finally:
            _tool_context.reset(token)

    async def test_reply_and_tool_skip_private_channels(self) -> None:
        await self.bot.archive.add(history(*HABITS))
        await self.bot.archive.add(history(*["kebab tajny sos"] * 9, channel=PRIVATE, first=500))
        reply = await self.bot._chain_reply(GUILD, self.channel, "Kebab")
        fields = {item.name: item.value for item in reply["embed"].fields}
        self.assertEqual(fields["zaraz po nim"], "**z**: 67%\nnic, koniec zdania: 33%")
        self.assertIn("**kebab z baranina** (5)", fields["wasze teksty"])
        self.assertEqual(reply["file"].filename, "wzor.png")
        facts, context = await self.call_tool("kebab")
        self.assertIn("kebab z baranina (5)", facts)
        self.assertNotIn("tajny", facts)
        self.assertEqual(context.meme[1], "wzor.png")

    async def test_nothing_to_show(self) -> None:
        await self.bot.archive.add(history("raz kozie smierc"))
        for word, answer in (("", "jedno słowo"), ("dwa slowa", "jedno słowo"), ("nieznane", "nikt"), ("kozie", "nic się nie powtarza")):
            self.assertIn(answer, (await self.bot._chain_reply(GUILD, self.channel, word))["content"])
            facts, context = await self.call_tool(word)
            self.assertIn(answer, facts)
            self.assertIsNone(context.meme)


if __name__ == "__main__":
    unittest.main()
