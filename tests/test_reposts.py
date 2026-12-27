import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

try:
    from cipereusz_premium import reposts
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import BOT, GUILD, KLAKSON, ZENOBI, FakeChannel, make_message

DAY = 86400
PUBLIC, MEMES, PRIVATE = 5, 6, 66
LINK = "https://example.com/artykul"


def row(number: int, at: float, author: int, content: str = LINK, channel: int = PUBLIC) -> ArchivedMessage:
    return ArchivedMessage(number, GUILD, channel, author, f"osoba{author}", at, content)


class TestReposts(unittest.TestCase):
    def test_same_place_gives_same_link(self) -> None:
        groups = [
            ["https://youtu.be/dQw4w9WgXcQ?si=abc", "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
             "https://m.youtube.com/shorts/dQw4w9WgXcQ", "https://music.youtube.com/watch?list=x&v=dQw4w9WgXcQ"],
            ["https://twitter.com/ktos/status/123?s=20", "https://fxtwitter.com/ktos/status/123/photo/1", "https://x.com/i/status/123"],
            ["https://www.instagram.com/reel/AbC/?igsh=x", "https://ddinstagram.com/ktos/reel/AbC"],
            ["https://www.reddit.com/r/Polska/comments/1ab/tytul/", "https://old.reddit.com/r/Polska/comments/1ab"],
            ["http://www.example.com/a/?b=2&a=1&utm_source=x#sekcja", "https://example.com/a?a=1&b=2"],
        ]
        for group in groups:
            with self.subTest(group[0]):
                keys = {reposts.normalize(url) for url in group}
                self.assertEqual(len(keys), 1)
                self.assertNotIn("", keys)

    def test_different_places_stay_different(self) -> None:
        urls = [
            "https://youtu.be/aaa", "https://youtu.be/AAA", "https://www.youtube.com/@kanal", "https://example.com/a?id=1",
            "https://example.com/a?id=2", "https://www.reddit.com/r/a/comments/1ab/tytul/kom1/",
            "https://www.reddit.com/r/a/comments/1ab/tytul/kom2/", "https://app.pl/#/a", "https://app.pl/#/b",
        ]
        self.assertEqual(len({reposts.normalize(url) for url in urls} - {""}), len(urls))

    def test_trifles_are_ignored(self) -> None:
        for url in (
            "https://tenor.com/view/kot-123", "https://media.giphy.com/media/x/giphy.mp4", "https://klipy.com/gifs/kot",
            "https://discord.com/channels/1/2/3", "https://cdn.discordapp.com/attachments/1/2/a.png", "https://google.com",
            "https://www.google.pl/search?q=kebab", "https://kranus.pro/fotki/46.GIF", "https://youtube.com/",
            "https://youtu.be", "http://localhost:80/a", "https://[zepsuty", "https://meet.google.com/abc",
        ):
            self.assertEqual(reposts.normalize(url), "", url)
        self.assertEqual(reposts.links("zwykle slowa bez linku, http i www.example.com/a"), [])

    def test_links_are_cut_out_of_text(self) -> None:
        self.assertEqual(
            reposts.links(
                f"patrz ({LINK}), <{LINK}> ||{LINK}|| [tu]({LINK}). https://pl.wikipedia.org/wiki/Kot_(zwierz)!"
            ),
            ["example.com/artykul", "pl.wikipedia.org/wiki/Kot_(zwierz)"],
        )

    def test_own_repeat_does_not_count(self) -> None:
        found = reposts.trace([row(1, 0, 1), row(2, 10, 1), row(3, 20, 2), row(4, 30, 3), row(5, 40, 1, LINK + "/2")])
        self.assertEqual([m.id for m in found["example.com/artykul"].repeats], [3, 4])
        self.assertEqual([link.key for link in reposts.ranking(found)], ["example.com/artykul"])

    def test_decay_is_median_of_first_returns_within_window(self) -> None:
        now, rows = 300 * DAY, []
        # powroty po 1, 2, 3, 4 i 20 dniach, jeden po okienku, jeden link bez powrotu
        for number, wait in enumerate((1, 2, 3, 4, 20, 91, None)):
            rows.append(row(number, number, 1, f"{LINK}/{number}"))
            if wait is not None:
                rows.append(row(100 + number, number + wait * DAY, 2, f"{LINK}/{number}"))
        # druga powtorka tego samego linku i swiezy link niczego nie zmieniaja
        rows += [row(200, 50 * DAY, 3, f"{LINK}/0"), row(201, 299 * DAY, 1, f"{LINK}/n"), row(202, 299 * DAY + 60, 2, f"{LINK}/n")]
        decay = reposts.decay(reposts.trace(sorted(rows, key=lambda m: m.at)), now)
        self.assertEqual((decay.returned, decay.links, decay.half_seconds), (5, 7, 3 * DAY))
        self.assertEqual(decay.after_two, 0.8)
        self.assertEqual(reposts.decay({}, now), reposts.Decay(0, 0, 0.0, None))


class TestRepostsBot(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "RANDOM_REPLY_CHANCE": "0", "IMAGE_REPLY_CHANCE": "0", "RANDOM_CHANNEL_ID": "0",
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        user = SimpleNamespace(**vars(BOT), mentioned_in=lambda m: any(u.id == BOT.id for u in m.mentions))
        for patcher in (
            mock.patch.object(CipekBot, "user", new=user),
            mock.patch.object(self.bot, "_can_show_from", lambda channel_id, _channel: channel_id != PRIVATE),
            mock.patch.object(self.bot, "_reply_to_mention", mock.AsyncMock()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.channel = FakeChannel(PUBLIC)
        self.replies: list[str] = []

    async def say(self, number: int, author, content: str, **extra) -> list[str]:
        """Wiadomosc na kanale; zwraca, co bot na nia odpowiedzial."""
        async def reply(text: str, **kwargs) -> None:
            self.assertFalse(kwargs["mention_author"])
            self.replies.append(text)

        self.replies = []
        await self.bot.on_message(make_message(number, author, content, self.channel, reply=reply, **extra))
        return self.replies

    async def test_reply_names_first_person_time_and_channel(self) -> None:
        await self.bot.archive.add([row(1, 1000, 10, f"stare {LINK}?utm_source=x", MEMES)])
        self.assertEqual(await self.say(50, KLAKSON, f"patrzcie {LINK}"), [
            "♻️ Było! Pierwszy raz: **osoba10**, <t:1000:D> (<t:1000:R>) na <#6>, [zobacz](https://discord.com/channels/1/6/1)"
        ])
        # ten sam link drugi raz tego dnia
        self.assertEqual(await self.say(51, KLAKSON, LINK), [])

    async def test_stays_quiet(self) -> None:
        await self.bot.archive.add([
            row(1, 1000, 10), row(2, 1000, 20, f"{LINK}/tajne", PRIVATE), row(3, 1000, 20, "https://tenor.com/view/kot-1"),
            row(4, 1000, 20, "co nie"),
        ])
        quoted = SimpleNamespace(message_id=1, resolved=None)
        self.channel.past = [make_message(1, ZENOBI, LINK, self.channel)]
        cases = {
            "nowy link": (KLAKSON, f"{LINK}/nowy", {}),
            "wlasny link": (ZENOBI, LINK, {}),
            "link z prywatnego kanalu": (ZENOBI, f"{LINK}/tajne", {}),
            "gif": (ZENOBI, "https://tenor.com/view/kot-1", {}),
            "zwykle slowa": (ZENOBI, "co nie", {}),
            "cytat": (KLAKSON, LINK, {"reference": quoted}),
            "wolanie bota": (KLAKSON, LINK, {"mentions": [BOT]}),
        }
        for number, (name, (author, content, extra)) in enumerate(cases.items(), 50):
            with self.subTest(name):
                self.assertEqual(await self.say(number, author, content, **extra), [])
        self.bot.config.reposts_enabled = False
        self.assertEqual(await self.say(90, KLAKSON, LINK), [])

    async def test_ranking_and_decay(self) -> None:
        embed = await self.bot._reposts_embed(GUILD, self.channel)
        self.assertIn("nikt", embed.description)
        start = time.time() - 200 * DAY
        await self.bot.archive.add(
            [row(i, start + i, 10, f"{LINK}/{i}") for i in range(1, 31)]
            + [row(100 + i, start + i + i * DAY, 20, f"{LINK}/{i}") for i in range(1, 21)]
            + [row(200, start + 40 * DAY, 30, f"{LINK}/7"), row(201, start, 10, f"{LINK}/tajne", PRIVATE)]
        )
        embed = await self.bot._reposts_embed(GUILD, self.channel)
        first = embed.description.splitlines()[1]
        self.assertIn("example.com/artykul/7](https://discord.com/channels/1/5/7) **×2**, pierwszy raz: osoba10", first)
        self.assertEqual(len(embed.description.splitlines()), 11)
        self.assertIn("**10 dni**", embed.fields[0].value)
        self.assertIn("wróciło 20 z 30", embed.fields[0].value)
        self.assertIn("100% powrotów", embed.fields[0].value)

    async def test_little_data_and_long_links_fit(self) -> None:
        rows = []
        for i in range(12):
            url = f"https://example.com/{'_[x]' * 100}{i}"
            rows += [row(2 * i + 1, 1000, 10, url), row(2 * i + 2, 1000 + DAY, 20, url)]
        await self.bot.archive.add(rows)
        embed = await self.bot._reposts_embed(GUILD, self.channel)
        self.assertIn("za mało danych: 12 z 20", embed.fields[0].value)
        self.assertLess(len(embed.description), 4096)


if __name__ == "__main__":
    unittest.main()
