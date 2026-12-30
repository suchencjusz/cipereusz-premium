import io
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

    from cipereusz_premium import life
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from tests.test_bot import GUILD, KLAKSON, ZENOBI, make_message
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

TALK = "no i co tam panie w polityce, chyba nic nowego dzisiaj nie bylo".split()


def new_world(norm: float = 2000) -> life.World:
    return life.World(1, 1, 0, 0, norm)


def live(world: life.World, days: int, messages: int, seed: int = 1) -> list[int]:
    """Zwraca populacje po kazdej turze; messages to wiadomosci na ture."""
    rng, sizes = random.Random(seed), []
    for _ in range(days * life.TICKS_PER_DAY):
        now = world.ticked + life.TICK
        for _ in range(messages):
            world.feed(1, 1, " ".join(rng.choices(TALK, k=6)), now)
        world.tick(now, rng)
        sizes.append(len(world.organisms))
    return sizes


class TestLife(unittest.TestCase):
    def test_chat_feeds_and_silence_starves(self) -> None:
        world = new_world(norm=2 * 20 * life.TICKS_PER_DAY)
        fed = live(world, 6, 2)
        self.assertGreater(min(fed), 0)
        self.assertLessEqual(max(fed), life.MAX_POPULATION)
        before = len(world.organisms)
        silent = live(world, 1, 0)
        self.assertLess(silent[-1], before)
        self.assertEqual(live(world, 4, 0)[-1], 0)
        self.assertIn("wymarło", world.describe(False))
        # pusty swiat czeka na wiadomosc
        live(world, 1, 2)
        self.assertGreater(len(world.organisms), 0)
        self.assertTrue(any("nowe życie" in text for _, text in world.events))

    def test_evolution_learns_the_language_of_the_chat(self) -> None:
        world = new_world(norm=2 * 20 * life.TICKS_PER_DAY)
        spoken = {word[i:i + 2] for word in life.tokens(" ".join(TALK)) for i in range(len(word) - 1)}

        def edible() -> float:
            pairs = [pair for organism in world.organisms for pair in organism.genome.mouths]
            return sum(pair in spoken for pair in pairs) / len(pairs)

        world.tick(1, random.Random(1))
        start = edible()
        live(world, 10, 2)
        self.assertGreater(edible(), start + 0.2)

    def test_fight_needs_two_angry_people_and_feeds_three_times_better(self) -> None:
        def fed(authors: tuple[int, ...], text: str, gap: float = 10) -> tuple[bool, int]:
            world = new_world()
            for index in range(8):
                world.feed(1, authors[index % len(authors)], text, index * gap)
            return world.fight, sum(world._fresh.values())

        calm = fed((1, 2), "spadaj stad")
        self.assertFalse(calm[0])
        self.assertFalse(fed((1,), "SPADAJ STAD")[0])
        self.assertFalse(fed((1, 2), "SPADAJ STAD", gap=200)[0])
        fight = fed((1, 2), "SPADAJ STAD")
        self.assertTrue(fight[0])
        self.assertEqual(fight[1], calm[1] // 8 * (3 + 5 * 3))

    def test_angry(self) -> None:
        for text in ("ty debilu", "ZAMKNIJ SIE JUZ", "co ty robisz!!"):
            self.assertTrue(life.is_angry(text), text)
        for text in ("no siema", "XD", "super!", "https://x.pl/KURWA"):
            self.assertFalse(life.is_angry(text), text)

    def test_predator_eats_the_other_one(self) -> None:
        world = new_world()
        plant, hunter = life.Genome(["ku", "xd", "ni", "ie"], 3, 0, 5, 5), life.Genome(["za", "xd", "ni", "ie"], 5, 9, 5, 5)
        for genome in [hunter] + [plant] * 60:
            name = str(genome)
            world.species.setdefault(name, life.Species(genome.mouths, 0.5))
            world._add(name, genome, 20, 0.5, 0.5)
        with mock.patch.object(random.Random, "random", return_value=0.01):
            world._hunt(0, random.Random())
        self.assertEqual(len(world.organisms), 60)
        self.assertGreater(world.organisms[0].energy, 20)

    def test_survives_saving(self) -> None:
        world = new_world()
        live(world, 2, 2)
        text = world.dump()
        self.assertEqual(life.World.load(text).dump(), text)
        # w bazie zostaja tylko pary liter, bez tresci i autorow
        self.assertNotIn("polityce", text)

    def test_render_every_state(self) -> None:
        world = new_world()
        for days in (0, 1, 3):
            live(world, days, 1)
            self.assertEqual(Image.open(io.BytesIO(life.render(world))).size, (1000, 640))
        world.organisms = []
        life.render(world)


class FakeLifeChannel:
    def __init__(self, channel_id: int) -> None:
        self.id = channel_id
        self.allowed = True
        self.messages: dict[int, SimpleNamespace] = {}
        self.sent = 0

    def permissions_for(self, _member: object) -> SimpleNamespace:
        return SimpleNamespace(
            view_channel=True, send_messages=True, embed_links=True, attach_files=self.allowed, read_message_history=True,
        )

    async def send(self, **kwargs: object) -> SimpleNamespace:
        self.sent += 1
        message_id = self.id * 100 + self.sent

        async def delete() -> None:
            del self.messages[message_id]

        self.messages[message_id] = SimpleNamespace(id=message_id, edit=mock.AsyncMock(), delete=delete, kwargs=kwargs)
        return self.messages[message_id]

    async def fetch_message(self, message_id: int) -> SimpleNamespace:
        if message_id not in self.messages:
            raise not_found()
        return self.messages[message_id]


def not_found() -> discord.NotFound:
    return discord.NotFound(SimpleNamespace(status=404, reason="x"), "nie ma")


class TestBotLife(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "RANDOM_CHANNEL_ID": "0", "RANDOM_REPLY_CHANCE": "0", "ADMIN_USER_ID": str(ZENOBI.id),
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.memory.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.first, self.second = FakeLifeChannel(5), FakeLifeChannel(6)
        self.channels = {5: self.first, 6: self.second}
        self.guild = SimpleNamespace(id=GUILD, me=object(), get_channel=self.channels.get)
        patcher = mock.patch.object(self.bot, "fetch_channel", side_effect=not_found())
        patcher.start()
        self.addCleanup(patcher.stop)

    async def next_turn(self) -> None:
        self.bot._worlds[GUILD].ticked -= life.TICK
        await self.bot._life_step(self.guild)

    async def test_one_message_is_edited_moved_and_removed(self) -> None:
        self.assertIn("wyłączone", await self.bot._set_life(self.guild))
        self.assertIn("gotowe", await self.bot._set_life(self.guild, self.first))
        message = next(iter(self.first.messages.values()))
        self.assertEqual(message.kwargs["file"].filename, "zycie.png")
        self.assertEqual(message.kwargs["embed"].image.url, "attachment://zycie.png")
        # zaraz po restarcie tura sie nie powtarza
        await self.bot._life_step(self.guild)
        message.edit.assert_not_awaited()
        for _ in range(3):
            await self.next_turn()
        self.assertEqual((self.first.sent, message.edit.await_count), (1, 3))
        self.assertEqual(message.edit.await_args.kwargs["attachments"], [])

        self.assertIn("<#5>", await self.bot._set_life(self.guild))
        await self.bot._set_life(self.guild, self.second)
        self.assertEqual((self.first.messages, len(self.second.messages)), ({}, 1))
        # po restarcie swiat wraca z bazy
        ticks = self.bot._worlds[GUILD].ticks
        self.bot._worlds.clear()
        await self.bot._life_step(self.guild)
        self.assertEqual((self.bot._worlds[GUILD].ticks, self.bot._worlds[GUILD].channel_id), (ticks, 6))

        self.assertIn("wyłączone", await self.bot._set_life(self.guild, off=True))
        self.assertEqual((self.second.messages, self.bot._worlds), ({}, {}))
        await self.bot._life_step(self.guild)
        self.assertEqual(self.second.sent, 1)
        await self.bot._set_life(self.guild, self.first)
        self.assertEqual(self.bot._worlds[GUILD].ticks, ticks)

    async def test_deleted_message_returns_and_deleted_channel_stops(self) -> None:
        await self.bot._set_life(self.guild, self.first)
        self.first.messages.clear()
        await self.next_turn()
        self.assertEqual((self.first.sent, len(self.first.messages)), (2, 1))
        del self.channels[5]
        await self.next_turn()
        self.assertEqual(self.bot._worlds, {})

    async def test_missing_permission_changes_nothing(self) -> None:
        self.first.allowed = False
        self.assertIn("załączanie plików", await self.bot._set_life(self.guild, self.first))
        self.assertEqual((self.first.sent, self.bot._worlds), (0, {}))

    async def test_messages_feed_but_commands_do_not(self) -> None:
        await self.bot._set_life(self.guild, self.first)
        channel = mock.Mock(id=5, guild=self.guild)
        self.bot._feed_life(make_message(1, KLAKSON, "!status", channel))
        self.assertEqual(self.bot._worlds[GUILD]._fresh_pairs, 0)
        self.bot._feed_life(make_message(2, KLAKSON, "siema", channel))
        self.assertEqual(self.bot._worlds[GUILD]._fresh_pairs, 4)

    async def test_command_is_only_for_admin(self) -> None:
        command = self.bot.get_command("admin zycie").callback
        for author, answer in ((KLAKSON, "nie dla ciebie"), (ZENOBI, "gotowe")):
            ctx = mock.Mock(author=author, guild=self.guild, respond=mock.AsyncMock(), defer=mock.AsyncMock())
            await command(ctx, self.first)
            self.assertIn(answer, ctx.respond.await_args.args[0])
        self.assertEqual(self.first.sent, 1)


if __name__ == "__main__":
    unittest.main()
