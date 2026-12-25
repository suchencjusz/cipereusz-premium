import io
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

try:
    from PIL import Image

    from cipereusz_premium import epidemic
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import ToolContext, _tool_context
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, FakeChannel

WARSAW = ZoneInfo("Europe/Warsaw")
DAY = 86400
PUBLIC, MEMES, PRIVATE = 5, 6, 66


def message(number: int, at: float, author: int, channel: int = PUBLIC, content: str = "ale sztos") -> ArchivedMessage:
    return ArchivedMessage(number, GUILD, channel, author, f"osoba{author}", at, content)


class TestEpidemic(unittest.TestCase):
    def test_finds_word_with_inflection_but_not_similar_short_word(self) -> None:
        texts = ["ŻUREK!", "dwa żurki", "żurkiem", "kotlet", "nic"]
        messages = [message(i, i, 1, content=text) for i, text in enumerate(texts)]
        self.assertEqual([m.id for m in epidemic.containing(messages, "zurek")], [0])
        self.assertEqual([m.id for m in epidemic.containing(messages, "zurki")], [1, 2])
        self.assertEqual(epidemic.containing(messages, "kot"), [])

    def test_order_contacts_and_carriers(self) -> None:
        found = epidemic.trace([
            message(1, 0, 1), message(2, 300, 2), message(3, 400, 1), message(4, 3 * DAY, 3),
            message(5, 4 * DAY, 2, MEMES), message(6, 4 * DAY + 60, 4, MEMES),
        ])
        self.assertEqual([case.first.author_id for case in found.people], [1, 2, 3, 4])
        # trzecia osoba przyszla po trzech dniach ciszy, wiec nie ma po kim
        self.assertEqual([case.after and case.after.author_id for case in found.people], [None, 1, None, 2])
        self.assertEqual([(case.first.channel_id, case.first.author_id) for case in found.channels], [(PUBLIC, 1), (MEMES, 2)])
        self.assertIsNone(found.channels[0].source)
        self.assertEqual(found.channels[1].source.id, 2)
        self.assertEqual((found.messages, found.last.id, found.half_seconds), (6, 6, 300))
        self.assertIsNone(epidemic.trace([]))

    def test_chart_draws_any_size(self) -> None:
        crowd = [message(i, i * DAY, i, i) for i in range(1, 40)]
        for messages in ([message(1, 100, 1)], crowd):
            found = epidemic.trace(messages)
            names = {i: "🐢" if i == 1 else "xX_" + "Bardzo" * 10 for i in range(1, 40)}
            data = epidemic.render(found, "sztos" * 40, names, names, messages[-1].at, WARSAW)
            self.assertEqual(Image.open(io.BytesIO(data)).width, 1100)


class TestBotEpidemic(unittest.IsolatedAsyncioTestCase):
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
        memes = SimpleNamespace(id=MEMES, name="memy")
        self.channel.guild.get_channel_or_thread = {MEMES: memes}.get
        patcher = mock.patch.object(self.bot, "_can_show_from", side_effect=lambda source, _channel: source != PRIVATE)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = time.time()

    async def history(self) -> None:
        start = self.now - 100 * DAY
        await self.bot.archive.add([
            message(1, start, 9, content="hej"),
            message(2, start + 10 * DAY, 8, PRIVATE),
            message(3, start + 20 * DAY, 1, content="ale *sztos*"),
            message(4, start + 20 * DAY + 300, 2),
            message(5, start + 30 * DAY, 2, MEMES),
            message(6, start + 99 * DAY, 1),
        ])

    async def test_pages_read_everything_once(self) -> None:
        # ta sama chwila na granicy kawalka
        await self.bot.archive.add([message(i, 100 + i // 3, 1, PRIVATE if i == 4 else PUBLIC) for i in range(1, 12)])
        pages = [[m.id for m in page] async for page in self.bot.archive.pages(GUILD, {PUBLIC}, size=2)]
        self.assertEqual(sum(pages, []), [1, 2, 3, 5, 6, 7, 8, 9, 10, 11])
        self.assertEqual([page async for page in self.bot.archive.pages(GUILD, set())], [])

    async def test_reply_skips_private_channels(self) -> None:
        await self.history()
        reply = await self.bot._epidemic_reply(GUILD, self.channel, "Sztos")
        fields = {item.name: item.value for item in reply["embed"].fields}
        self.assertIn(f"**osoba1** na <#{PUBLIC}>", fields["pacjent zero"])
        self.assertIn(f"/{GUILD}/{PUBLIC}/3)", fields["pacjent zero"])
        self.assertIn("ale \\*sztos\\*", fields["pacjent zero"])
        self.assertNotIn("początek archiwum", fields["pacjent zero"])
        self.assertIn("osoby: 2 z 3, kanały: 2, wiadomości z tym słowem: 4", fields["zasięg"])
        self.assertIn("trwa", fields["stan"])
        self.assertNotIn("osoba8", str(reply["embed"].to_dict()))
        self.assertEqual(reply["file"].filename, "epidemia.png")

    async def test_old_word_from_the_edge_of_archive(self) -> None:
        await self.history()
        fields = {item.name: item.value for item in (await self.bot._epidemic_reply(GUILD, self.channel, "hej"))["embed"].fields}
        self.assertIn("początek archiwum", fields["pacjent zero"])
        self.assertIn("wygasła", fields["stan"])

    async def test_nothing_to_show(self) -> None:
        self.assertIn("nikt", (await self.bot._epidemic_reply(GUILD, self.channel, "sztos"))["content"])
        await self.history()
        for word, answer in (("dwa slowa", "jedno słowo"), ("123", "jedno słowo"), ("nieznane", "nikt")):
            self.assertIn(answer, (await self.bot._epidemic_reply(GUILD, self.channel, word))["content"])

    async def test_tool_gives_facts_and_attaches_chart(self) -> None:
        await self.history()
        context = ToolContext(GUILD, PUBLIC, 1, channel=self.channel)
        token = _tool_context.set(context)
        try:
            facts = await self.bot.tools.call("epidemia", {"slowo": "sztos"})
        finally:
            _tool_context.reset(token)
        self.assertIn("„sztos” pierwszy raz: osoba1", facts)
        self.assertIn("następni: osoba2", facts)
        self.assertIn("kolejne kanały i kto pierwszy użył na nich słowa: #memy (osoba2)", facts)
        self.assertEqual(context.meme[1], "epidemia.png")


if __name__ == "__main__":
    unittest.main()
