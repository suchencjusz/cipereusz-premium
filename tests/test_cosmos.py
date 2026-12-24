import io
import math
import os
import random
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

try:
    import discord
    from PIL import Image

    from cipereusz_premium import cosmos
    from cipereusz_premium.archive import ArchivedMessage, Traffic
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.memes import MEME_MAX_BYTES
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD

DAY = 86400


def random_sky(seed: int, channels: int = 7) -> cosmos.Sky:
    """Serwer z losowym ruchem: kazdy ma ulubiony kanal, a w drugiej polowie okresu pisze wiecej, mniej albo tyle samo."""
    rng = random.Random(seed)
    names = {index: f"kanał-{index}" for index in range(channels)}
    rows = []
    for person in range(30):
        home, count, change = rng.randrange(channels), rng.randint(20, 900), rng.choice((0.05, 0.8, 1, 1.2, 8))
        for channel in {home, rng.randrange(channels)}:
            size = count if channel == home else count // 5
            rows.append(Traffic(channel, person, f"Osoba {person}", size, round(size * change)))
    sky = cosmos.build(rows, names)
    assert sky is not None
    return sky


class TestCosmos(unittest.TestCase):
    def test_heaviest_channel_is_first_and_people_live_where_they_write_most(self) -> None:
        sky = cosmos.build(
            [Traffic(1, 10, "Zenobi", 20, 20), Traffic(2, 10, "Zenobi", 50, 60), Traffic(2, 20, "Klakson", 30, 30)],
            {1: "memy", 2: "ogólny"},
        )
        self.assertEqual([(channel.name, channel.messages) for channel in sky.channels], [("ogólny", 170), ("memy", 40)])
        self.assertEqual([(person.name, person.home) for person in sky.people], [("Zenobi", 0), ("Klakson", 0)])

    def test_fate_follows_the_change_in_activity(self) -> None:
        cases = {(100, 0): "odlatuje", (90, 30): "odlatuje", (90, 60): "krąży", (60, 90): "krąży",
                 (30, 90): "wpada", (0, 100): "wpada"}
        for (older, recent), fate in cases.items():
            sky = cosmos.build([Traffic(1, 10, "Zenobi", older, recent)], {1: "x"})
            self.assertEqual(sky.people[0].fate, fate, (older, recent))

    def test_unknown_channels_and_single_messages_are_left_out(self) -> None:
        self.assertIsNone(cosmos.build([Traffic(9, 10, "Zenobi", 50, 50)], {1: "x"}))
        self.assertIsNone(cosmos.build([Traffic(1, 10, "Zenobi", 1, 1)], {1: "x"}))
        self.assertIsNone(cosmos.build([], {}))

    def test_names_lose_what_the_font_cannot_draw(self) -> None:
        sky = cosmos.build([Traffic(1, 10, "🔥𝓩enobi🔥", 50, 50), Traffic(1, 20, "🔥", 50, 50)], {1: "💬┃ogólny"})
        self.assertEqual(sky.channels[0].name, "ogólny")
        self.assertEqual([person.name for person in sky.people], ["Zenobi", "ktoś"])

    def test_gravity_ends_as_the_data_says(self) -> None:
        for seed in range(12):
            sky = random_sky(seed, channels=1 + seed % 7)
            film = cosmos.simulate(sky)
            holes, last = film.holes[-1], film.people[-1]
            for index, person in enumerate(sky.people):
                end = last[index]
                with self.subTest(seed=seed, person=person.name, fate=person.fate):
                    if person.fate == "wpada":
                        self.assertIsNone(end)
                    elif person.fate == "odlatuje":
                        self.assertFalse(0 <= end[0] <= cosmos.SIZE and 0 <= end[1] <= cosmos.SIZE, end)
                    else:
                        near = min(range(len(holes)), key=lambda hole: math.dist(holes[hole], end))
                        self.assertEqual(near, person.home)

    def test_single_orbit_is_keplerian(self) -> None:
        # jeden kanal i stala aktywnosc: promien orbity sie nie zmienia
        sky = cosmos.build([Traffic(1, 10, "Zenobi", 50, 50)], {1: "x"})
        film = cosmos.simulate(sky)
        radii = [math.dist(holes[0], people[0]) for holes, people in zip(film.holes, film.people)]
        self.assertLess(max(radii) - min(radii), 0.05 * radii[0])

    def test_gif_is_animated_and_fits_discord(self) -> None:
        data = cosmos.render(random_sky(1))
        image = Image.open(io.BytesIO(data))
        self.assertEqual(image.format, "GIF")
        self.assertGreater(image.n_frames, 60)
        self.assertLess(len(data), MEME_MAX_BYTES)


class FakePlace:
    """Kanal, ktory widza tylko podane role."""

    type = discord.ChannelType.text

    def __init__(self, channel_id: int, name: str, viewers: set[str], guild: SimpleNamespace) -> None:
        self.id, self.name, self.viewers, self.guild = channel_id, name, viewers, guild

    def permissions_for(self, role: str) -> SimpleNamespace:
        return SimpleNamespace(view_channel=role in self.viewers)


class TestBotCosmos(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3"}
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        places: dict[int, FakePlace] = {}
        guild = SimpleNamespace(id=GUILD, roles=["wszyscy", "admin"], get_channel_or_thread=places.get)
        self.public = places[5] = FakePlace(5, "ogólny", {"wszyscy", "admin"}, guild)
        self.secret = places[6] = FakePlace(6, "tajny", {"admin"}, guild)
        self.next_id = 1

    async def write(self, author: int, name: str, channel: int, days_ago: float, count: int) -> None:
        at = time.time() - days_ago * DAY
        await self.bot.archive.add([
            ArchivedMessage(self.next_id + i, GUILD, channel, author, name, at + i, "x") for i in range(count)
        ])
        self.next_id += count

    async def test_traffic_splits_the_period_and_uses_the_latest_nick(self) -> None:
        await self.write(10, "Stary", 5, 25, 3)
        await self.write(10, "Nowy", 5, 5, 4)
        await self.write(10, "Dawny", 5, 50, 9)
        now = time.time()
        rows = await self.bot.archive.traffic(GUILD, now - 30 * DAY, now - 15 * DAY)
        self.assertEqual(rows, [Traffic(5, 10, "Nowy", 3, 4)])

    async def test_reply_has_gif_and_names_who_leaves_and_falls(self) -> None:
        await self.write(1, "Zenobi", 5, 40, 1)
        await self.write(10, "Zenobi", 5, 25, 60)
        await self.write(20, "Klak_son", 5, 5, 60)
        reply = await self.bot._cosmos_reply(self.public)
        fields = {field.name: field.value for field in reply["embed"].fields}
        self.assertIn("Zenobi", fields["🔴 odlatują"])
        self.assertIn("Klak\\_son", fields["🟢 wpadają"])
        self.assertIn("<#5>", fields["🟢 wpadają"])
        self.assertEqual(reply["file"].filename, "kosmos.gif")

    async def test_private_channel_shows_up_only_where_everyone_sees_it(self) -> None:
        await self.write(1, "Zenobi", 5, 40, 1)
        await self.write(10, "Zenobi", 5, 25, 60)
        await self.write(20, "Klakson", 6, 5, 60)
        self.assertEqual([c.name for c in (await self.bot._cosmos_sky(self.public))[0].channels], ["ogólny"])
        self.assertEqual({c.name for c in (await self.bot._cosmos_sky(self.secret))[0].channels}, {"ogólny", "tajny"})

    async def test_young_archive_shortens_the_period(self) -> None:
        # przy sztywnych 30 dniach pierwsza polowa bylaby pusta i kazdy by "wpadal"
        await self.write(10, "Zenobi", 5, 10, 30)
        await self.write(10, "Zenobi", 5, 2, 30)
        sky, days = await self.bot._cosmos_sky(self.public)
        self.assertEqual((sky.people[0].fate, days), ("krąży", 10))

    async def test_too_little_history(self) -> None:
        self.assertIn("za mało historii", (await self.bot._cosmos_reply(self.public))["content"])
        await self.write(10, "Zenobi", 5, 2, 60)
        self.assertIn("za mało historii", (await self.bot._cosmos_reply(self.public))["content"])


if __name__ == "__main__":
    unittest.main()
