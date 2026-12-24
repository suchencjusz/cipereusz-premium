import os
import tempfile
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

try:
    from cipereusz_premium import seismo
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import ToolContext, _tool_context
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, FakeChannel

WARSAW = ZoneInfo("Europe/Warsaw")
NOW = datetime(2026, 12, 17, 18, 0, tzinfo=WARSAW)
PUBLIC, PRIVATE = 5, 66


class TestChatTools(unittest.IsolatedAsyncioTestCase):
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
        # kanalu PRIVATE nie widac z kanalu, na ktorym bot odpowiada
        self.channel.guild.get_channel_or_thread = lambda _id: None
        self.next_id = 1

    async def say(self, when: datetime | float, author: int, content: str, channel: int = PUBLIC, times: int = 1) -> None:
        at = when.timestamp() if isinstance(when, datetime) else when
        await self.bot.archive.add([
            ArchivedMessage(self.next_id + i, GUILD, channel, author, f"osoba{author}", at + i, content) for i in range(times)
        ])
        self.next_id += times

    async def tool(self, name: str, **args) -> str:
        token = _tool_context.set(ToolContext(GUILD, PUBLIC, 1, channel=self.channel))
        try:
            with mock.patch("cipereusz_premium.features.stats._now_local", return_value=NOW):
                return await self.bot.tools.call(name, args)
        finally:
            _tool_context.reset(token)

    async def test_who_writes_most(self) -> None:
        await self.say(datetime(2026, 11, 1, 12, tzinfo=WARSAW), 1, "hej", times=6)
        await self.say(datetime(2026, 12, 17, 12, tzinfo=WARSAW), 2, "hej", times=4)
        result = await self.tool("statystyki_czatu", co="ludzie")
        self.assertIn("od 01.11.2026", result)
        self.assertIn("wiadomości: 10, osób: 2", result)
        self.assertIn("1. osoba1: 6 (60%), 2. osoba2: 4 (40%)", result)
        today = await self.tool("statystyki_czatu", co="ludzie", dni=1)
        self.assertIn("osoba2: 4 (100%)", today)
        self.assertNotIn("osoba1", today)

    async def test_one_person_gets_place_and_alias_works(self) -> None:
        await self.say(datetime(2026, 12, 1, 12, tzinfo=WARSAW), 1, "hej", times=6)
        await self.say(datetime(2026, 12, 1, 13, tzinfo=WARSAW), 2, "hej", times=2)
        await self.bot.memory.save_profile("2", "osoba2", "trąbi", ["Klakson"])
        for name in ("osoba2", "@Osoba2", "klakson"):
            with self.subTest(name=name):
                self.assertIn("osoba2: 2 z 8 wiadomości (25%), miejsce 2 z 2", await self.tool("statystyki_czatu", co="ludzie", osoba=name))
        self.assertIn("nie ma", await self.tool("statystyki_czatu", co="ludzie", osoba="zenek"))

    async def test_inflected_nick_without_profile(self) -> None:
        when = datetime(2026, 12, 1, 12, tzinfo=WARSAW).timestamp()
        await self.bot.archive.add([ArchivedMessage(1, GUILD, PUBLIC, 7, "Kombajnista", when, "hej")])
        self.assertIn("Kombajnista: 1 z 1", await self.tool("statystyki_czatu", co="ludzie", osoba="kombajnisty"))

    async def test_word_says_when_only_part_of_archive_was_read(self) -> None:
        await self.say(datetime(2026, 12, 1, 12, tzinfo=WARSAW), 1, "pizza", times=5)
        self.assertNotIn("tylko", (await self.tool("statystyki_czatu", co="slowo", slowo="pizza")).split(".", 3)[-1])
        with mock.patch("cipereusz_premium.features.stats._WORD_LIMIT", 3):
            result = await self.tool("statystyki_czatu", co="slowo", slowo="pizza")
        self.assertIn("policzone tylko z 3 najnowszych wiadomości", result)

    async def test_hours_are_local_also_across_dst(self) -> None:
        # lato i zima maja inne przesuniecie wzgledem utc
        await self.say(datetime(2026, 7, 1, 21, 5, tzinfo=WARSAW), 1, "hej", times=5)
        await self.say(datetime(2026, 12, 1, 21, 5, tzinfo=WARSAW), 1, "hej", times=3)
        await self.say(datetime(2026, 12, 1, 9, 5, tzinfo=WARSAW), 2, "hej", times=2)
        self.assertIn("najwięcej: 21:00-22:00 (8, 80%), 9:00-10:00 (2, 20%)", await self.tool("statystyki_czatu", co="godziny"))
        only = await self.tool("statystyki_czatu", co="godziny", osoba="osoba2")
        self.assertIn("osoba2", only)
        self.assertNotIn("21:00", only)

    async def test_word_counts_uses_and_inflected_forms(self) -> None:
        noon = datetime(2026, 12, 1, 12, tzinfo=WARSAW)
        await self.say(noon, 1, "Żabka, żabka i jeszcze raz ŻABKA")
        await self.say(noon, 2, "w żabce byłem, idę do żabki https://zabka.pl/zabka")
        await self.say(noon, 2, "bilans żabakowy")
        result = await self.tool("statystyki_czatu", co="slowo", slowo="żabka")
        self.assertIn("„żabka” dokładnie w tej formie: 3 razy, z odmianą: 4", result)
        self.assertIn("zabki (1)", result)
        self.assertIn("osoba1 (3), osoba2 (1)", result)
        self.assertIn("ani razu", await self.tool("statystyki_czatu", co="slowo", slowo="kombajn"))
        self.assertIn("jedno słowo", await self.tool("statystyki_czatu", co="slowo", slowo="2137"))

    async def test_private_channel_is_not_counted(self) -> None:
        noon = datetime(2026, 12, 1, 12, tzinfo=WARSAW)
        await self.say(noon, 1, "hej")
        await self.say(noon, 3, "tajemnica", channel=PRIVATE, times=9)
        for args in ({"co": "ludzie"}, {"co": "godziny"}):
            result = await self.tool("statystyki_czatu", **args)
            self.assertNotIn("osoba3", result)
            self.assertIn("wiadomości: 1,", result)
        self.assertIn("ani razu", await self.tool("statystyki_czatu", co="slowo", slowo="tajemnica"))
        self.assertIn("nie ma", await self.tool("statystyki_czatu", co="ludzie", osoba="osoba3"))

    async def test_without_archive_says_so(self) -> None:
        self.assertIn("pusto", await self.tool("statystyki_czatu", co="ludzie"))
        await self.bot.archive.close()
        self.assertIn("wyłączone", await self.tool("statystyki_czatu", co="ludzie"))
        self.assertIn("wyłączone", await self.tool("sejsmograf"))

    async def test_seismograph_hides_private_channel_name(self) -> None:
        self.assertIn("za mało historii", await self.tool("sejsmograf"))
        end = int(time.time() // seismo.SLOT)
        for day in range(60, 1, -1):
            await self.say((end - day * seismo.SLOTS_PER_DAY) * seismo.SLOT, 1, "x", times=5 + day % 20)
        await self.say((end - 1) * seismo.SLOT, 1, "x", times=60)
        with mock.patch("cipereusz_premium.features.seismo._fetch_url", return_value="time,mag,place\n"):
            result = await self.tool("sejsmograf")
            self.assertIn("epicentrum #ogolny, wiadomości w 10 minut: 60", result)
            self.assertIn("trzęsień od 4,5: 0", result)
            self.assertNotIn("<", result)
            await self.say((end - 3) * seismo.SLOT, 1, "x", PRIVATE, times=300)
            result = await self.tool("sejsmograf")
        self.assertIn("epicentrum kanał prywatny", result)
        self.assertNotIn(str(PRIVATE), result)

    def test_tools_are_offered_for_natural_questions(self) -> None:
        cases = {
            "statystyki_czatu": (
                "kto najwięcej pisze", "kto tu najwięcej spamuje", "o której najwięcej piszemy", "ile wiadomości napisał Klakson",
                "jak często pada słowo kurwa", "ile razy Klakson napisał xd", "pokaż statystyki serwera", "kto jest najaktywniejszy",
                "ile razy padło słowo pizza",
            ),
            "sejsmograf": ("co tam na sejsmografie", "był dziś jakiś wstrząs?", "gdzie było epicentrum"),
        }
        for name, questions in cases.items():
            for text in (*questions, "co tam kotku", "jaka jest pogoda"):
                with self.subTest(text=text):
                    offered = {schema["function"]["name"] for schema in self.bot.tools.schemas_for(text)}
                    self.assertEqual(name in offered, text in questions)


if __name__ == "__main__":
    unittest.main()
