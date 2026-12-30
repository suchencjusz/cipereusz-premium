import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

try:
    import numpy as np

    from cipereusz_premium import search
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import ToolContext, _tool_context
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, FakeChannel

NOW = 1_760_000_000.0
# udawany model: kazdy temat to osobny kierunek, a slowa z jednego tematu znacza to samo
TOPICS = (("pizz", "hawajsk", "ciesci"), ("policj", "zatrzymal", "prawko"), ("komputer", "ryzen"))


def row(number: int, content: str, at: float | None = None, channel: int = 5, author: int = 1) -> ArchivedMessage:
    return ArchivedMessage(
        number, GUILD, channel, author, f"osoba_{author}", NOW + number if at is None else at, content
    )


class FakeEmbedder:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def encode(self, texts: list[str]) -> np.ndarray:
        self.texts += texts
        return np.array([[0.1] + [float(any(w in text for w in words)) for words in TOPICS] for text in texts], "f4")

    async def question(self, text: str) -> np.ndarray:
        return (await self.encode([text]))[0]


class TestSplitter(unittest.TestCase):
    def split(self, rows: list[ArchivedMessage], now: float = NOW + 1e6) -> list[search.Fragment]:
        splitter = search.Splitter()
        return splitter.feed(rows) + splitter.finish(now)

    def test_gap_channel_and_length_start_a_new_fragment(self) -> None:
        text = "calkiem zwykla wiadomosc"
        found = self.split([row(1, text), row(2, text, channel=6), row(3, text), row(4, text, at=NOW + 5000)])
        self.assertEqual(sorted((f.channel_id, f.first_id, f.last_id) for f in found), [(5, 1, 3), (5, 4, 4), (6, 2, 2)])
        self.assertEqual(len(self.split([row(n, text) for n in range(1, 14)])), 3)
        self.assertEqual(len(self.split([row(1, "slowo " * 70), row(2, "slowo " * 70)])), 2)

    def test_skips_noise_and_talk_that_still_goes_on(self) -> None:
        self.assertEqual(self.split([row(1, "xd"), row(2, "https://example.com/kot")]), [])
        self.assertEqual(self.split([row(1, "calkiem zwykla wiadomosc")], now=NOW + 60), [])

    def test_digest_changes_with_text(self) -> None:
        first, second = (self.split([row(1, text)])[0] for text in ("calkiem zwykla wiadomosc", "calkiem inna wiadomosc"))
        self.assertNotEqual(first.digest, second.digest)


class TestRanking(unittest.TestCase):
    def test_packing_keeps_order_and_mean_is_removed(self) -> None:
        rng = np.random.default_rng(1)
        # wszystkie wektory maja duza wspolna czesc, jak w prawdziwym modelu
        vectors = rng.normal(size=(20_000, 32)).astype("f4") + 3
        scores = search.similarity(vectors[12_345] + rng.normal(size=32) * 0.1, search.pack(vectors))
        self.assertEqual((len(scores), int(scores.argmax())), (20_000, 12_345))
        self.assertLess(abs(float(scores.mean())), 0.1)

    def test_shared_word_counts_more_when_it_is_rare(self) -> None:
        texts = [" kebab ostry", " grzaniec", " kebab", " kebab"] + [" cisza"] * 20
        bonus = search.word_bonus("kto pil grzańca i jadl kebaba?", texts)
        self.assertGreater(bonus[1], bonus[0])
        self.assertGreater(bonus[0], bonus[4])
        self.assertEqual(set(search.word_bonus("kiedy?", texts)), {0.0})

    def test_one_result_per_talk(self) -> None:
        hits = [search.Hit(n, n, channel, at, score) for n, channel, at, score in (
            (1, 5, 0, 0.5), (2, 5, 60, 0.9), (3, 6, 60, 0.4), (4, 5, 90_000, 0.3), (5, 7, 0, 0.1),
        )]
        self.assertEqual([hit.first_id for hit in search.best(hits, 3)], [2, 3, 4])


class TestDownload(unittest.TestCase):
    def test_wrong_file_is_rejected(self) -> None:
        response = mock.MagicMock()
        response.__enter__.return_value.iter_content.return_value = [b"podmieniony"]
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(search.requests, "get", return_value=response):
            with self.assertRaises(RuntimeError):
                search.Embedder(directory)._download()
            self.assertEqual(os.listdir(directory), [])


class TestBotSearch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3", "TZ": "Europe/Warsaw"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bot = CipekBot(load_config())
        self.bot.embedder = self.model = FakeEmbedder()
        for store in (self.bot.archive, self.bot.search_index):
            await store.open()
            self.addAsyncCleanup(store.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.channel = FakeChannel(5)
        # kanal 66 jest prywatny, wiec nie widac go z kanalu 5
        self.channel.guild.get_channel_or_thread = lambda _id: None
        await self.bot.archive.add([
            row(1, "hawajska to zbrodnia przeciw ludzkosci"),
            row(2, "slodkie na ciescie jest dobre", author=2),
            row(3, "zatrzymali mnie wczoraj i prawko stracone", at=NOW + 50_000),
            row(4, "tajna hawajska dla wybranych", channel=66),
        ])
        await self.bot._update_search(GUILD)

    async def text(self, question: str) -> str:
        reply = await self.bot._search_reply(GUILD, self.channel, question)
        return reply["embed"].description if "embed" in reply else reply["content"]

    async def test_finds_talk_without_the_same_word(self) -> None:
        text = await self.text("kiedy klotnia o pizze?")
        self.assertTrue(text.startswith(f"[<t:{int(NOW) + 1}:f>](https://discord.com/channels/{GUILD}/5/1)"), text)
        self.assertIn("**osoba\\_2**: slodkie na ciescie", text)

    async def test_private_channel_does_not_leak(self) -> None:
        self.assertNotIn("tajna", await self.text("pizza"))
        self.assertNotIn("/66/", await self.text("pizza"))

    async def test_deleted_message_disappears_at_once_and_from_index(self) -> None:
        await self.bot.archive.delete([1, 2])
        self.assertNotIn("hawajska", await self.text("pizza"))
        self.assertIn(1, await self.bot.search_index.digests(GUILD))
        await self.bot._update_search(GUILD)
        self.assertEqual(set(await self.bot.search_index.digests(GUILD)), {3, 4})

    async def test_only_changes_are_counted_again(self) -> None:
        self.model.texts.clear()
        await self.bot._update_search(GUILD)
        self.assertEqual(self.model.texts, [])
        await self.bot.archive.edit(3, "kupilem nowy komputer z ryzenem")
        await self.bot._update_search(GUILD)
        self.assertEqual(self.model.texts, ["kupilem nowy komputer z ryzenem"])
        self.assertIn("ryzenem", (await self.text("komputer")).split("\n\n")[0])

    async def test_forgotten_person_leaves_the_index(self) -> None:
        await self.bot.archive.forget_user(1)
        await self.bot._update_search(GUILD)
        self.assertEqual(set(await self.bot.search_index.digests(GUILD)), {2})

    async def test_tool_gives_text_and_code_adds_links(self) -> None:
        context = ToolContext(GUILD, 5, 1, channel=self.channel)
        token = _tool_context.set(context)
        try:
            result = await self.bot.tools.call("szukaj_rozmowy", {"pytanie": "pizza"})
        finally:
            _tool_context.reset(token)
        self.assertIn("osoba_1: hawajska to zbrodnia", result)
        self.assertNotIn("https://", result)
        self.assertNotIn("tajna", result)
        self.assertIn(f"https://discord.com/channels/{GUILD}/5/1)", context.found_line)

    async def test_explains_when_there_is_nothing(self) -> None:
        self.assertIn("napisz", await self.text("  "))
        self.bot._search_left[77] = 5
        self.assertIn("jeszcze czytam", (await self.bot._search_reply(77, self.channel, "pizza"))["content"])
        self.bot.embedder = SimpleNamespace(question=mock.AsyncMock(side_effect=OSError("brak sieci")))
        self.assertIn("nie udało się", await self.text("pizza"))
        await self.bot.search_index.close()
        self.assertIn("wyłączone", await self.text("pizza"))


if __name__ == "__main__":
    unittest.main()
