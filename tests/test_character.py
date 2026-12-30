import json
import random
import unittest
from types import SimpleNamespace
from unittest import mock

from cipereusz_premium import character
from cipereusz_premium.character import WEEK, Population

try:
    from cipereusz_premium.features import character as feature

    # modul, a nie klasa: importowana klasa TestBot uruchomilaby tu wszystkie swoje testy drugi raz
    from tests import test_bot
except (ImportError, unittest.SkipTest):
    test_bot = None
else:
    from tests.test_bot import BOT, GUILD, OTHER_BOT, ZENOBI, FakeChannel, make_message

# wersja 1 ma odzew zawsze, 2 czesto, 3 rzadko, 4 nigdy
CLEAR = [(number, 4, answered) for number, answered in ((1, 4), (2, 3), (3, 1), (4, 0)) for _ in range(12)]
EVEN = [(number, 4, index % 5) for number in range(1, 5) for index in range(12)]


class TestCharacter(unittest.TestCase):
    def setUp(self) -> None:
        self.rng = random.Random(3)
        self.population = character.start(0, self.rng)

    def numbers(self, population: Population) -> list[int]:
        return [specimen.number for specimen in population.specimens]

    def test_clear_difference_kills_two_and_children_inherit(self) -> None:
        parents = {s.number: s for s in self.population.specimens}
        after = character.step(self.population, CLEAR, WEEK, self.rng)
        self.assertEqual((after.generation, self.numbers(after), after.history[0].clear), (2, [1, 2, 5, 6], True))
        for child in after.specimens[2:]:
            self.assertEqual(child.parents, [1, 2])
            inherited = [g for g in character.GENES if child.genes[g] in (parents[1].genes[g], parents[2].genes[g])]
            self.assertGreaterEqual(len(inherited), 3)
        self.assertEqual(len({tuple(s.genes.values()) for s in after.specimens}), 4)

    def test_chance_waits_three_weeks_and_kills_only_the_last(self) -> None:
        talks = EVEN[:-1] + [(4, 4, 0)]
        for week in (1, 2):
            self.assertEqual(character.step(self.population, talks, week * WEEK, self.rng).generation, 1)
        after = character.step(self.population, talks, 3 * WEEK, self.rng)
        self.assertEqual((after.generation, len(after.specimens), after.history[0].clear), (2, 4, False))
        self.assertNotIn(4, self.numbers(after))

    def test_silent_server_never_changes(self) -> None:
        self.assertEqual(character.step(self.population, [(1, 2, 1)], 9 * WEEK, self.rng).generation, 1)
        self.assertGreater(self.population.next_check, 9 * WEEK)

    def test_few_talks_are_never_clear(self) -> None:
        self.assertFalse(character.is_clear(self.population, [talk for talk in CLEAR[::4]]))
        # jedna dluga rozmowa na wersje to jeden dowod, a nie sto
        self.assertGreater(character.chance([(1, 100, 90), (2, 100, 10), (3, 100, 50), (4, 100, 50)]), 0.5)

    def test_chance(self) -> None:
        self.assertLess(character.chance(CLEAR), 0.01)
        self.assertEqual(character.chance(EVEN), 1.0)
        self.assertEqual(character.chance([]), 1.0)

    def test_saved_and_loaded(self) -> None:
        after = character.step(self.population, CLEAR, WEEK, self.rng)
        self.assertEqual(Population.load(after.dump()), after)

    def test_note_is_short(self) -> None:
        longest = sum(max(map(len, kinds.values())) for kinds in character.GENES.values())
        self.assertLess(longest, 260)


@unittest.skipIf(test_bot is None, "brak zaleznosci")
class TestCharacterInChat(unittest.IsolatedAsyncioTestCase):
    if test_bot is not None:
        asyncSetUp = test_bot.TestBot.asyncSetUp
        _create = test_bot.TestBot._create

    async def talk(self, message_id: int, channel: FakeChannel, reply_id: int, **extra: object) -> None:
        async def reply(_text: str, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(id=reply_id)

        self.answers = ["riposta"]
        await self.bot.on_message(
            make_message(message_id, ZENOBI, "siema", channel, reply=reply, **{"mentions": [BOT], **extra})
        )

    async def rows(self) -> list[tuple[int, int, int]]:
        return await self.bot.memory.character_talks(GUILD)

    def reaction(self, message_id: int, user: SimpleNamespace) -> SimpleNamespace:
        return SimpleNamespace(message_id=message_id, user_id=user.id, member=user, emoji="😂", guild_id=GUILD, channel_id=5)

    async def test_one_talk_keeps_one_character_and_counts_answers(self) -> None:
        channel = FakeChannel(5)
        await self.talk(1, channel, 101)
        await self.talk(2, channel, 102, reference=SimpleNamespace(message_id=101, resolved=None))
        await self.talk(3, channel, 103)
        prompts = [request["messages"][0]["content"] for request in self.requests]
        notes = {prompt.split("TWOJE CECHY")[1].split("\n\n")[0] for prompt in prompts}
        self.assertEqual(len(notes), 1)
        ((_, sent, answered),) = await self.rows()
        # 101 przez "odpowiedz", 102 przez oznaczenie zaraz potem
        self.assertEqual((sent, answered), (3, 2))

        await self.bot.on_raw_reaction_add(self.reaction(103, BOT))
        await self.bot.on_raw_reaction_add(self.reaction(103, OTHER_BOT))
        self.assertEqual((await self.rows())[0][2], 2)
        await self.bot.on_raw_reaction_add(self.reaction(103, ZENOBI))
        self.assertEqual((await self.rows())[0][2], 3)

    async def test_late_mention_is_not_an_answer(self) -> None:
        channel = FakeChannel(5)
        await self.talk(1, channel, 101)
        self.bot._talks[5].at -= 600
        await self.talk(2, channel, 102)
        self.assertEqual([row[1:] for row in await self.rows()], [(2, 0)])

    async def test_new_talks_are_shared_evenly(self) -> None:
        for index in range(8):
            await self.talk(index + 1, FakeChannel(50 + index), 100 + index)
        numbers = sorted(row[0] for row in await self.rows())
        self.assertEqual(numbers, [1, 1, 2, 2, 3, 3, 4, 4])

    async def test_santa_does_not_play(self) -> None:
        with mock.patch.object(feature, "get_persona_status", return_value=("santa", None)):
            await self.talk(1, FakeChannel(5), 101)
        self.assertNotIn("TWOJE CECHY", self.requests[0]["messages"][0]["content"])
        self.assertEqual(await self.rows(), [])

    async def test_next_generation_starts_from_zero_and_command_shows_it(self) -> None:
        sent: list = []

        async def respond(*_args: object, **kwargs: object) -> None:
            sent.append(kwargs["embed"])

        ctx = SimpleNamespace(guild=SimpleNamespace(id=GUILD), defer=mock.AsyncMock(), respond=respond)
        command = self.bot.get_command("charakter").callback
        await command(ctx)
        self.assertIn("za mało danych", str(sent[0].to_dict()))

        message_id = 0
        for talk, (number, count, answered) in enumerate(CLEAR):
            for index in range(count):
                message_id += 1
                await self.bot.memory.add_character_reply(message_id, GUILD, number, str(talk))
                if index < answered:
                    await self.bot.memory.mark_character_answered(message_id)
        await command(ctx)
        self.assertIn("większe, niż dałby sam przypadek", str(sent[1].to_dict()))
        self.assertIn("**100%** (48 z 48", sent[1].fields[0].value)

        saved = json.loads(await self.bot.memory.get_setting(f"charakter:{GUILD}"))
        await self.bot.memory.set_setting(f"charakter:{GUILD}", json.dumps({**saved, "born": saved["born"] - WEEK}))
        await command(ctx)
        self.assertIn("pokolenie 2", sent[2].title)
        self.assertIn("dziecko nr 1 i 2", str(sent[2].to_dict()))
        self.assertEqual(await self.rows(), [])


if __name__ == "__main__":
    unittest.main()
