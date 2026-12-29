import os
import tempfile
import unittest
from unittest import mock

try:
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, FakeChannel

HOUR = 3600
PUBLIC, PRIVATE = 5, 66


def message(number: int, hour: float, who: int, content: str = "hej", channel: int = PUBLIC) -> ArchivedMessage:
    return ArchivedMessage(number, GUILD, channel, who, f"osoba_{who}", 1_700_000_000 + hour * HOUR, content)


class TestSilence(unittest.IsolatedAsyncioTestCase):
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
        self.channel = FakeChannel(PUBLIC)
        patcher = mock.patch.object(self.bot, "_can_show_from", side_effect=lambda source, _channel: source != PRIVATE)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_longest_silences_and_breakers(self) -> None:
        await self.bot.archive.add([
            message(1, 0, 1), message(2, 7, 2, "żyjecie *tam*?"), message(3, 12, 1), message(4, 42, 2, ""),
            # prywatny kanal nie konczy ciszy i nie wychodzi na jaw
            message(5, 50, 3, "tajne", PRIVATE), message(6, 60, 1, "wracam"),
        ])
        embed = (await self.bot._silence_reply(GUILD, self.channel))["embed"]
        lines = embed.description.split("\n")
        self.assertIn("1. **1 d 6 h**", lines[0])
        self.assertIn(f"/{GUILD}/{PUBLIC}/4)", lines[0])
        self.assertEqual(lines[1], "osoba\\_2: wiadomość bez tekstu")
        self.assertIn("2. **18 h**", lines[2])
        self.assertEqual(lines[3], "osoba\\_1: „wracam”")
        self.assertIn("3. **7 h**", lines[4])
        self.assertEqual(lines[5], "osoba\\_2: „żyjecie \\*tam\\*?”")
        self.assertEqual(len(lines), 6)
        self.assertEqual(embed.fields[0].value.split("\n"), [
            "1. **osoba\\_2**: 2 (67%), a pisze 40% wiadomości",
            "2. **osoba\\_1**: 1 (33%), a pisze 60% wiadomości",
        ])

    async def test_limits_hold_for_long_texts(self) -> None:
        await self.bot.archive.add([
            ArchivedMessage(i, GUILD, PUBLIC, i, "_" * 32, 1_700_000_000 + i * 10 * HOUR, "*" * 2000) for i in range(1, 12)
        ])
        embed = (await self.bot._silence_reply(GUILD, self.channel))["embed"]
        self.assertLessEqual(len(embed.description), 4096)
        self.assertLessEqual(len(embed.fields[0].value), 1024)

    async def test_no_silence(self) -> None:
        self.assertIn("nie było", (await self.bot._silence_reply(GUILD, self.channel))["content"])
        await self.bot.archive.add([message(1, 0, 1), message(2, 5, 2)])
        self.assertIn("nie było", (await self.bot._silence_reply(GUILD, self.channel))["content"])


if __name__ == "__main__":
    unittest.main()
