import json
import os
import random
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import discord
    from PIL import Image

    from cipereusz_premium import evolution
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.evolution import Creature, Ranked
    from cipereusz_premium.features import evolution as feature
    from cipereusz_premium.features.common import ToolContext, _tool_context
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_anomaly import png
from tests.test_bot import GUILD, KLAKSON, ZENOBI, FakeChannel

DAY = 86400


class TestEvolution(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.creatures = []
        for number in range(1, 7):
            source = self.directory / "zrodlo.png"
            source.write_bytes(png((40 * number, 255 - 40 * number, 90), (300, 100 * number)))
            self.creatures.append(evolution.adopt(self.directory, 1, number, number, source))

    def ranked(self, *votes: int) -> list[Ranked]:
        return evolution.rank(
            [Ranked(creature, number, count) for number, (creature, count) in enumerate(zip(self.creatures, votes), 1)],
            random.Random(1),
        )

    def test_every_cross_and_mutation_keeps_the_size(self) -> None:
        rng = random.Random(3)
        for change in evolution._CROSSES:
            with self.subTest(change.__name__):
                # gradient, bo w jednolitym obrazku nie ma ani cieni, ani ksztaltow
                a = Image.linear_gradient("L").resize((evolution.SIZE,) * 2).convert("RGB")
                child = change(a, evolution._load(self.directory, self.creatures[5]), rng)
                self.assertEqual((child.mode, child.size), ("RGB", (evolution.SIZE,) * 2))
                self.assertFalse(child.tobytes() == a.tobytes(), "dziecko jest kopią rodzica")
        for name, change in evolution._MUTATIONS.items():
            with self.subTest(name):
                child = change(evolution._load(self.directory, self.creatures[0]), rng)
                self.assertEqual((child.mode, child.size), ("RGB", (evolution.SIZE,) * 2))

    def test_two_best_survive_unchanged_and_only_liked_ones_have_children(self) -> None:
        for seed in range(15):
            creatures = evolution.breed(self.directory, 2, self.ranked(0, 5, 0, 2, 3, 0), 6, random.Random(seed))
            self.assertEqual([creature.file for creature in creatures[:2]], ["1-2.jpg", "1-5.jpg"])
            self.assertEqual(len({creature.file for creature in creatures}), 6)
            for child in creatures[2:]:
                self.assertLessEqual(set(child.blood), {2, 4, 5})
                self.assertEqual(len(child.blood), 2)
                self.assertAlmostEqual(sum(child.blood.values()), 1)

    def test_single_liked_picture_is_a_parent_of_everyone(self) -> None:
        creatures = evolution.breed(self.directory, 2, self.ranked(0, 0, 1, 0, 0, 0), 6, random.Random(1))
        self.assertEqual([creature.about for creature in creatures].count("przeżył jako 3, głosy: 1"), 1)
        self.assertTrue(all(3 in creature.blood for creature in creatures))

    def test_drawings_fit_all_creatures(self) -> None:
        self.assertEqual(evolution.sheet(self.directory, self.creatures).size, (1576, 1054))
        champions = list(enumerate(self.creatures[:4], 1))
        self.assertEqual(evolution.podium(self.directory, self.creatures[4], champions).size, (1260, 1010))
        evolution.podium(self.directory, self.creatures[4], [])


class Message:
    def __init__(self, message_id: int) -> None:
        self.id = message_id
        self.reactions: list[SimpleNamespace] = []
        self.edited = ""

    async def add_reaction(self, emoji: str) -> None:
        self.reactions.append(SimpleNamespace(emoji=emoji, count=1, me=True))

    async def edit(self, content: str) -> None:
        self.edited = content

    def vote(self, *votes: int) -> None:
        for reaction, count in zip(self.reactions, votes):
            reaction.count = 1 + count


class Channel(FakeChannel):
    def __init__(self, channel_id: int) -> None:
        super().__init__(channel_id)
        self.guild.get_channel_or_thread = {channel_id: self}.get
        self.messages: list[tuple[discord.Embed, discord.File]] = []
        self.blocked: set[str] = set()

    def permissions_for(self, _member: object) -> SimpleNamespace:
        names = {"send_messages", "view_channel", *feature._NEEDED}
        return SimpleNamespace(**{name: name not in self.blocked for name in names})

    async def send(self, embed: discord.Embed, file: discord.File) -> Message:
        self.messages.append((embed, file))
        message = Message(100 + len(self.messages))
        self.past.append(message)
        return message


class TestBotEvolution(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "IMAGES_DIR": f"{directory.name}/images",
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.memory.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        await self.bot.gallery.open()
        self.channel = Channel(5)
        self.guild = self.channel.guild
        patcher = mock.patch.object(CipekBot, "guilds", new=[self.guild])
        patcher.start()
        self.addCleanup(patcher.stop)

    async def add(self, count: int, *, channel: int = 5, author=KLAKSON, start: int = 0) -> None:
        for i in range(start, start + count):
            self.assertTrue(await self.bot.gallery.add(
                png((20 * i, 200 - 10 * i, 60)), guild_id=GUILD, channel_id=channel,
                user_id=author.id, username=author.display_name,
            ))

    async def game(self) -> feature._Game | None:
        return await self.bot._evolution_game(GUILD)

    async def later(self, days: float) -> None:
        """Cofa czas wystawienia i puszcza krok, jak petla po tylu dniach."""
        game = await self.game()
        game.posted = time.time() - days * DAY
        await self.bot.memory.set_setting(f"ewolucja:{GUILD}", json.dumps(feature.asdict(game)))
        await self.bot._evolution_step(self.guild)

    def files(self) -> list[Path]:
        return list(self.bot._evolution_dir(GUILD).glob("*"))

    async def test_whole_game_from_start_to_winner(self) -> None:
        await self.add(8)
        await self.add(4, author=ZENOBI, start=8)
        self.assertIn("poszło", await self.bot._start_evolution(self.channel))
        # kazdy mial obrazki, wiec w pierwszym pokoleniu sa obie osoby
        self.assertIn("Zenobi", self.channel.messages[0][0].fields[0].value)
        self.assertIn("Klakson", self.channel.messages[0][0].fields[0].value)
        for generation in range(1, evolution.GENERATIONS + 1):
            self.assertEqual((await self.game()).generation, generation)
            message = self.channel.past[-1]
            self.assertEqual([r.emoji for r in message.reactions], list(feature._NUMBERS))
            message.vote(0, 1, 3)
            fresh = [creature for creature in (await self.game()).creatures if creature.about == "nowy z archiwum"]
            self.assertEqual(len(fresh), {1: 6, evolution.GENERATIONS: 0}.get(generation, 1))
            await self.later(1.01)
        self.assertEqual(len(self.channel.messages), evolution.GENERATIONS + 1)
        embed, file = self.channel.messages[-1]
        self.assertIn("numer 3, głosy: 3", embed.description)
        self.assertEqual(embed.image.url, f"attachment://{file.filename}")
        Image.open(file.fp).load()
        self.assertIsNone(await self.game())
        self.assertEqual(self.files(), [])

    async def test_nothing_happens_before_a_day_or_without_votes_and_then_it_dies_out(self) -> None:
        await self.add(7)
        await self.bot._start_evolution(self.channel)
        self.channel.past[-1].vote(1)
        await self.later(0.9)
        self.assertEqual(len(self.channel.messages), 1)
        # reakcje samego bota to nie glosy
        self.channel.past[-1].vote(0)
        await self.later(2)
        self.assertEqual((await self.game()).generation, 1)
        await self.later(3.01)
        self.assertEqual(len(self.channel.messages), 1)
        self.assertIn("wymarł", self.channel.past[-1].edited)
        self.assertIsNone(await self.game())

    async def test_second_start_only_reports_the_running_one(self) -> None:
        await self.add(7)
        await self.bot._start_evolution(self.channel)
        self.assertIn("nikt jeszcze nie zagłosował", await self.bot._start_evolution(self.channel))
        self.channel.past[-1].vote(0, 4)
        self.assertIn("numer 2, głosy: 4, z obrazków: Klakson", await self.bot._start_evolution(self.channel))
        self.assertEqual(len(self.channel.messages), 1)

    async def test_hidden_pictures_are_not_used(self) -> None:
        await self.add(5)
        await self.add(5, channel=77, start=5)
        self.assertIn("mogę tu pokazać 5", await self.bot._start_evolution(self.channel))
        self.assertIsNone(await self.game())
        self.assertEqual(self.channel.messages, [])

    async def test_descendants_of_a_picture_hidden_meanwhile_die(self) -> None:
        await self.add(7)
        await self.bot._start_evolution(self.channel)
        hidden = next(iter((await self.game()).creatures[0].blood))
        await self.bot.memory._db.execute("UPDATE images SET channel_id = 77 WHERE id = ?", (hidden,))
        self.channel.past[-1].vote(9, 1)
        await self.later(1.1)
        game = await self.game()
        self.assertEqual(game.generation, 2)
        self.assertNotIn(hidden, game.sources())

    async def test_missing_permission_is_named(self) -> None:
        await self.add(7)
        self.channel.blocked = {"add_reactions"}
        self.assertIn("dodawanie reakcji", await self.bot._start_evolution(self.channel))
        self.assertEqual(self.channel.messages, [])

    async def test_deleted_message_ends_the_game(self) -> None:
        await self.add(7)
        await self.bot._start_evolution(self.channel)
        gone = discord.NotFound(SimpleNamespace(status=404, reason="x"), "nie ma")
        with mock.patch.object(self.channel, "fetch_message", side_effect=gone):
            await self.later(1.1)
        self.assertIsNone(await self.game())
        self.assertEqual(self.files(), [])

    async def test_forgetting_a_person_ends_the_game_with_their_pictures(self) -> None:
        await self.add(6)
        await self.add(1, author=ZENOBI, start=6)
        await self.bot._start_evolution(self.channel)
        await self.bot._forget_in_evolution()
        self.assertIsNotNone(await self.game())
        admin = SimpleNamespace(author=SimpleNamespace(id=self.bot.config.admin_user_id), respond=mock.AsyncMock())
        await self.bot.get_command("admin zapomnij").callback(admin, "wszystko", KLAKSON)
        self.assertIsNone(await self.game())
        self.assertEqual(self.files(), [])

    async def test_model_can_ask_about_it_but_not_see_a_hidden_channel(self) -> None:
        async def ask(channel: Channel) -> str:
            token = _tool_context.set(ToolContext(GUILD, channel.id, KLAKSON.id, channel=channel))
            try:
                return await self.bot.tools.call("ewolucja", {})
            finally:
                _tool_context.reset(token)

        self.assertIn("/ewolucja", await ask(self.channel))
        await self.add(7)
        await self.bot._start_evolution(self.channel)
        self.assertIn("pokolenie 1 z 5", await ask(self.channel))
        elsewhere = await ask(Channel(6))
        self.assertIn("nie widać", elsewhere)
        self.assertNotIn("discord.com", elsewhere)


if __name__ == "__main__":
    unittest.main()
