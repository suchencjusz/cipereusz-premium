import os
import random
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

try:
    from cipereusz_premium import seance
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import ToolContext, _tool_context
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, FakeChannel

WARSAW = ZoneInfo("Europe/Warsaw")
NOW = datetime(2026, 12, 17, 18, 0, tzinfo=WARSAW)
# tylu dni temu bylo tak jak dzis
TWIN = 40


class Chat:
    """Archiwum, w ktorym zwykle dni sa losowe, a TWIN dni temu bylo tak samo jak dzis."""

    def __init__(self, now: datetime = NOW, days: int = 70) -> None:
        self.now = now
        self.rows: list[ArchivedMessage] = []
        rng = random.Random(4)
        for ago in range(days, 0, -1):
            if ago == TWIN:
                self.special(ago)
                continue
            for _ in range(20):
                self.say(ago, -rng.uniform(0.1, 8), rng.randrange(5), rng.choice(("pizza stygnie", "bilard wieczorem", "autobus uciekl")))
            for _ in range(12):
                self.say(ago, rng.uniform(0.1, 9), rng.randrange(5), "dobranoc wszystkim kolegom")
        self.special(0)

    def say(self, ago: int, hours: float, author: int, content: str, channel: int = 5) -> None:
        moment = self.now.replace(tzinfo=None) - timedelta(days=ago) + timedelta(hours=hours)
        at = moment.replace(tzinfo=WARSAW).timestamp()
        self.rows.append(ArchivedMessage(len(self.rows) + 1, GUILD, channel, author, f"osoba_{author}", at, content))

    def special(self, ago: int) -> None:
        for index in range(30):
            self.say(ago, -1.5 + index / 30, 7 + index % 2, "kombajn utknal w szambie")
        if ago:
            for index in range(40):
                self.say(ago, 3.1 + index / 60, 9, "traktorzysta wyciaga traktorem sasiada")

    def sorted(self) -> list[ArchivedMessage]:
        return sorted(self.rows, key=lambda message: message.at)


class TestSeance(unittest.TestCase):
    def test_finds_the_twin_day_and_what_followed(self) -> None:
        found = seance.hold(Chat().sorted(), NOW)
        self.assertEqual(datetime.fromtimestamp(found.match.cut, WARSAW), NOW - timedelta(days=TWIN))
        self.assertEqual((found.shared_people, len(found.match.before), len(found.match.after)), (2, 30, 40))
        self.assertIn("kombajn", found.shared_words)
        self.assertIn("traktorzysta", found.later_words)
        self.assertEqual((found.burst, found.match.later[3]), (3, 40))
        self.assertEqual((found.nearest_bursts, found.all_bursts), (1, 1))

    def test_after_midnight_it_is_still_the_same_day(self) -> None:
        now = datetime(2026, 12, 18, 2, 0, tzinfo=WARSAW)
        found = seance.hold(Chat(now).sorted(), now)
        self.assertEqual(datetime.fromtimestamp(found.match.cut, WARSAW), now - timedelta(days=TWIN))
        self.assertEqual(found.today.people[7] + found.today.people[8], 30)

    def test_what_followed_never_reaches_into_today(self) -> None:
        # wczoraj identyczne jak dzis, ale 12 h po 18:00 konczy sie juz dzis o 6:00
        chat = Chat()
        chat.rows = [message for message in chat.rows if not message.at > (NOW - timedelta(hours=34)).timestamp()]
        chat.special(1)
        chat.special(0)
        found = seance.hold(chat.sorted(), NOW)
        self.assertEqual(datetime.fromtimestamp(found.match.cut, WARSAW), NOW - timedelta(days=TWIN))

    def test_same_clock_time_across_dst_change(self) -> None:
        now = datetime(2026, 11, 20, 18, 0, tzinfo=WARSAW)
        found = seance.hold(Chat(now).sorted(), now)
        self.assertEqual(datetime.fromtimestamp(found.match.cut, WARSAW).hour, 18)
        self.assertEqual(len(found.match.before), 30)

    def test_too_little_data_gives_nothing(self) -> None:
        self.assertIsNone(seance.hold([], NOW))
        self.assertIsNone(seance.hold(Chat(days=9).sorted(), NOW))
        quiet = [message for message in Chat().sorted() if message.at < (NOW - timedelta(hours=20)).timestamp()]
        self.assertIsNone(seance.hold(quiet, NOW))


class TestBotSeance(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3", "TZ": "Europe/Warsaw"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bot = CipekBot(load_config())
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.channel = FakeChannel(5)
        # kanal 66 jest prywatny, wiec nie widac go z kanalu 5
        self.channel.guild.get_channel_or_thread = lambda _id: None
        clock = mock.patch("cipereusz_premium.features.seance._now_local", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    async def reply(self, chat: Chat) -> dict:
        await self.bot.archive.add(chat.rows)
        return await self.bot._seance_reply(GUILD, self.channel)

    async def test_embed_tells_what_happened(self) -> None:
        embed = (await self.reply(Chat()))["embed"]
        self.assertIn("07.11.2026", embed.description)
        fields = [field.value for field in embed.fields]
        self.assertIn("dziś 30, wtedy 30", fields[0])
        self.assertIn("**wybuch**", fields[1])
        self.assertIn("40 wiadomości w godzinę", fields[1])
        self.assertIn("osoba\\_9 (40)", fields[1])
        self.assertIn("traktorzysta wyciaga traktorem", fields[2])
        self.assertIn(f"https://discord.com/channels/{GUILD}/5/", fields[2])
        self.assertIn("po 1 z 5", fields[3])

    async def test_private_channel_does_not_leak(self) -> None:
        chat = Chat()
        for index in range(60):
            chat.say(TWIN, 3.5 + index / 200, 66, "tajemnica panstwowa zdradzona", channel=66)
        embed = (await self.reply(chat))["embed"]
        text = embed.description + "".join(field.value for field in embed.fields)
        self.assertNotIn("tajemnica", text)
        self.assertNotIn("osoba\\_66", text)

    async def ask(self) -> str:
        token = _tool_context.set(ToolContext(GUILD, 5, 1, channel=self.channel))
        try:
            return await self.bot.tools.call("duch", {})
        finally:
            _tool_context.reset(token)

    async def test_tool_tells_the_model_in_plain_text(self) -> None:
        self.assertIn("duchy milczą", await self.ask())
        chat = Chat()
        for index in range(60):
            chat.say(TWIN, 3.5 + index / 200, 66, "tajemnica panstwowa zdradzona", channel=66)
        await self.bot.archive.add(chat.rows)
        result = await self.ask()
        self.assertIn("07.11.2026", result)
        self.assertIn("wybuch o 21:00: 40 wiadomości w godzinę", result)
        self.assertIn("osoba_9 (40)", result)
        self.assertIn("osoba_9 napisał(a): traktorzysta wyciaga traktorem sasiada", result)
        # znaczniki czasu i linki discorda model by przekrecil
        self.assertNotIn("<t:", result)
        self.assertNotIn("https://", result)
        self.assertNotIn("tajemnica", result)
        self.assertNotIn("osoba_66", result)

    async def test_tool_tells_about_silence(self) -> None:
        chat = Chat()
        cut = (NOW - timedelta(days=TWIN)).timestamp()
        await self.bot.archive.add([m for m in chat.rows if not cut <= m.at < cut + 12 * 3600])
        self.assertIn("nikt już nic nie napisał", await self.ask())

    def test_tool_is_offered_only_for_the_ghost(self) -> None:
        for text, expected in {"wywołaj ducha": True, "co mówi duch czatu": True, "był kiedyś podobny dzień?": True,
                               "dmuchawa": False, "co tam": False}.items():
            with self.subTest(text=text):
                names = {schema["function"]["name"] for schema in self.bot.tools.schemas_for(text)}
                self.assertEqual("duch" in names, expected)

    async def test_silence_after_and_missing_history(self) -> None:
        self.assertIn("duchy milczą", (await self.bot._seance_reply(GUILD, self.channel))["content"])
        chat = Chat()
        cut = (NOW - timedelta(days=TWIN)).timestamp()
        chat.rows = [m for m in chat.rows if not cut <= m.at < cut + 12 * 3600]
        embed = (await self.reply(chat))["embed"]
        self.assertIn("nikt już nic nie napisał", embed.fields[1].value)
        self.assertEqual(len(embed.fields), 3)


if __name__ == "__main__":
    unittest.main()
