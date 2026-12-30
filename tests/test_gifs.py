import io
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

try:
    import discord
    from PIL import Image

    from cipereusz_premium import gifs
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.gifs import Gif
    from cipereusz_premium.llm import NoModelError
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import BOT, GUILD, KLAKSON, ZENOBI, FakeChannel, make_message

PUBLIC, PRIVATE = 5, 66
ANIA = SimpleNamespace(id=40, display_name="Ania", bot=False)
TENOR = "https://tenor.com/view/kot-tanczy-gif-123456"


def gif(number: int, user: int, at: float, fans: tuple[int, ...] = (), channel: int = PUBLIC) -> Gif:
    return Gif(number, channel, user, f"osoba{user}", at, "", set(fans))


def animation(count: int = 5) -> bytes:
    buffer = io.BytesIO()
    pictures = [Image.new("RGB", (40, 30), (index * 50, 0, 0)) for index in range(count)]
    pictures[0].save(buffer, "GIF", save_all=True, append_images=pictures[1:])
    return buffer.getvalue()


class TestGifs(unittest.TestCase):
    def test_recognizes_gifs(self) -> None:
        for text, about in (
            (TENOR, "kot tanczy"), ("patrz https://media1.tenor.com/m/x1Yz/smieszny_pies.gif!", "smieszny pies"),
            ("https://giphy.com/gifs/cat-lol-3o7abc", "cat lol"), ("https://klipy.com/gifs/kebab-1", "kebab"),
            ("https://kranus.pro/fotki/46.GIF?x=1", ""),
        ):
            self.assertEqual(gifs.find(text), about, text)
        self.assertEqual(gifs.find("", [("kot.gif", "")]), "kot")
        self.assertEqual(gifs.find("", [("plik", "image/gif")]), "plik")
        for text in ("gif", "https://tenor.com/", "https://example.com/gif", "https://nietenor.com/view/a", "https://[zepsuty"):
            self.assertIsNone(gifs.find(text, [("kot.png", "image/png")]), text)

    def test_rounds_split_by_channel_and_break(self) -> None:
        series = gifs.rounds([
            gif(1, 1, 0), gif(2, 2, 300), gif(3, 1, 601), gif(4, 1, 100, channel=PRIVATE),
        ])
        self.assertEqual([[item.message_id for item in one] for one in series], [[1, 2], [3], [4]])

    def test_duel_needs_two_gifs_from_two_people(self) -> None:
        self.assertEqual(gifs.duelists([gif(1, 1, 0), gif(2, 1, 1), gif(3, 1, 2), gif(4, 2, 3)]), {})
        people = gifs.duelists([gif(1, 1, 0), gif(2, 2, 1), gif(3, 1, 2), gif(4, 2, 3), gif(5, 3, 4)])
        self.assertEqual(sorted(people), [1, 2])

    def test_judge_sees_the_same_number_from_everyone(self) -> None:
        people = {1: [gif(i, 1, i, (9,) if i == 7 else ()) for i in range(8)], 2: [gif(20, 2, 20), gif(21, 2, 21)]}
        chosen = gifs.to_judge(people)
        self.assertEqual([item.user_id for item in chosen], [1, 1, 2, 2])
        self.assertIn(7, [item.message_id for item in chosen])

    def test_results(self) -> None:
        people = {1: [gif(1, 1, 0, (2, 3)), gif(2, 1, 1)], 2: [gif(3, 2, 2), gif(4, 2, 3)]}
        first, second = gifs.results(people, {1: 5, 2: 6, 3: 7, 4: 7})
        # 5,5 + 2 za jedna reakcje na gif przeciw samym 7
        self.assertEqual((first.user_id, first.score, first.won, second.score), (1, 7.5, True, 7))
        # drugiej osoby model nie ocenil, wiec oceny nie licza sie nikomu
        first, second = gifs.results(people, {1: 5})
        self.assertEqual((first.rating, first.score, second.score), (None, 2, 0))
        self.assertFalse(any(result.won for result in gifs.results({1: people[1], 2: people[1]}, {})))

    def test_verdict(self) -> None:
        scores, comment = gifs.parse_verdict("1: 7\n**2**: 3,5/10\ngif 3 - 99\n9: 4\nKomentarz: „kot 2: lepszy od was”", 3)
        self.assertEqual((scores, comment), ({1: 7, 2: 3.5, 3: 10}, "kot 2: lepszy od was"))
        self.assertEqual(gifs.parse_verdict("nie chce mi sie", 3), ({}, ""))

    def test_standings(self) -> None:
        table = gifs.standings(
            [gif(1, 1, 0, (2, 3)), gif(2, 2, 1, (1,)), gif(3, 3, 2)], [(1, False), (2, True), (77, True)]
        )
        self.assertEqual([(person.user_id, person.points, person.wins, person.duels) for person in table], [(2, 4, 1, 1), (1, 2, 0, 1)])

    def test_sheet_has_a_row_for_each_gif(self) -> None:
        still = io.BytesIO()
        Image.new("RGBA", (900, 100)).save(still, "PNG")
        rows = [gifs.frames(animation()), gifs.frames(still.getvalue())]
        self.assertEqual([len(row) for row in rows], [3, 1])
        self.assertEqual(gifs.sheet(rows).size, (56 + 3 * 256, 2 * 192))


class GifChannel(FakeChannel):
    def permissions_for(self, _member: object) -> SimpleNamespace:
        return SimpleNamespace(send_messages=True, embed_links=True, read_message_history=True)

    async def fetch_message(self, message_id: int):
        for message in self.past:
            if message.id == message_id:
                return message
        raise discord.NotFound(SimpleNamespace(status=404, reason=""), "nie ma")

    async def send(self, content: str = "", embed: object = None, **_kwargs: object) -> None:
        self.embeds.append(embed)


class TestGifsBot(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "RANDOM_REPLY_CHANCE": "0", "IMAGE_REPLY_CHANCE": "0", "RANDOM_CHANNEL_ID": "0",
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        user = SimpleNamespace(**vars(BOT), mentioned_in=lambda m: False)
        self.judge = mock.AsyncMock(return_value="1: 9\n2: 2\n3: 8\n4: 3\nkomentarz: <@10> kot wygrał z godnością")
        for patcher in (
            mock.patch.object(CipekBot, "user", new=user),
            mock.patch.object(self.bot, "_can_show_from", lambda channel_id, _channel: channel_id != PRIVATE),
            mock.patch.object(self.bot, "_first_image_bytes", mock.AsyncMock(return_value=animation())),
            mock.patch.object(self.bot.llm, "analyze_image", self.judge),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        await self.bot.memory.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.channel = GifChannel(PUBLIC)
        self.guild = SimpleNamespace(id=GUILD, me=object(), get_channel_or_thread=lambda _id: self.channel)
        self.now = time.time()

    async def post(self, number: int, author, minutes_ago: float, content: str = TENOR) -> None:
        message = make_message(number, author, content, self.channel)
        self.channel.past.append(message)
        with mock.patch("cipereusz_premium.features.gifs.time.time", return_value=self.now - minutes_ago * 60):
            await self.bot.on_message(message)

    async def react(self, number: int, user: int, emoji: str = "😂", *, added: bool = True, bot: bool = False) -> None:
        payload = SimpleNamespace(
            message_id=number, user_id=user, emoji=emoji, guild_id=GUILD, channel_id=PUBLIC, member=SimpleNamespace(bot=bot),
        )
        await (self.bot.on_raw_reaction_add if added else self.bot.on_raw_reaction_remove)(payload)

    async def duel(self, minutes_ago: float = 11, first: int = 1) -> None:
        for offset, author in enumerate((ZENOBI, KLAKSON, ZENOBI, KLAKSON)):
            await self.post(first + offset, author, minutes_ago)

    async def test_duel_is_judged_once(self) -> None:
        await self.duel()
        await self.react(2, ZENOBI.id)
        await self.bot._gif_step(self.guild)
        await self.bot._gif_step(self.guild)
        self.assertEqual(len(self.channel.embeds), 1)
        text = self.channel.embeds[0].description
        self.assertIn("wygrywa **Zenobi**", text)
        self.assertIn("**Zenobi** 8,5 pkt\n-# ocena cipka 8,5, za reakcje 0,0, gifów: 2", text)
        self.assertIn("**Klakson** 3,5 pkt\n-# ocena cipka 2,5, za reakcje 1,0, gifów: 2", text)
        self.assertIn("> kot wygrał z godnością", text)
        self.judge.assert_awaited_once()
        prompt = self.judge.await_args.kwargs["user_prompt"]
        self.assertIn("1: kot tanczy", prompt)
        self.assertNotIn("Zenobi", prompt)

    async def test_waits_for_the_end_and_for_reactions(self) -> None:
        await self.duel(minutes_ago=9)
        await self.bot._gif_step(self.guild)
        self.assertEqual(self.channel.embeds, [])
        self.assertEqual(len(await self.bot.memory.gifs(GUILD, 0, unsettled=True)), 4)

    async def test_stays_quiet(self) -> None:
        with self.subTest("jedna osoba"):
            for number in range(1, 6):
                await self.post(number, ZENOBI, 20)
            await self.bot._gif_step(self.guild)
        with self.subTest("bot nie dzialal i seria jest stara"):
            await self.duel(minutes_ago=90, first=10)
            await self.bot._gif_step(self.guild)
        with self.subTest("skasowane gify"):
            await self.duel(first=20)
            self.channel.past = self.channel.past[:-1]
            await self.bot._gif_step(self.guild)
            self.assertNotIn(23, [item.message_id for item in await self.bot.memory.gifs(GUILD, 0)])
        with self.subTest("poprzedni pojedynek przed chwila"):
            await self.bot.memory.add_gif_duel(GUILD, PUBLIC, 1, self.now - 60, [(ZENOBI.id, True)])
            await self.duel(first=30)
            await self.bot._gif_step(self.guild)
        self.assertEqual(self.channel.embeds, [])
        self.judge.assert_not_awaited()
        self.assertEqual(await self.bot.memory.gifs(GUILD, 0, unsettled=True), [])

    async def test_without_model_only_reactions_count(self) -> None:
        self.judge.side_effect = NoModelError("limit")
        await self.duel()
        await self.bot._gif_step(self.guild)
        self.assertEqual(self.channel.embeds, [])
        await self.duel(first=10)
        await self.react(11, ANIA.id)
        await self.bot._gif_step(self.guild)
        embed = self.channel.embeds[0]
        self.assertIn("wygrywa **Klakson**", embed.description)
        self.assertNotIn("ocena cipka", embed.description)
        self.assertIn("nie dałem rady ocenić", embed.footer.text)

    async def test_which_reactions_count(self) -> None:
        await self.post(1, ZENOBI, 1)
        await self.post(2, ZENOBI, 1, "zwykły tekst")
        await self.react(1, KLAKSON.id)
        await self.react(1, KLAKSON.id, "🔥")
        await self.react(1, ANIA.id)
        await self.react(1, ANIA.id, added=False)
        await self.react(1, ZENOBI.id)
        await self.react(1, 50, "👎")
        await self.react(1, 51, bot=True)
        await self.react(2, KLAKSON.id)
        saved = await self.bot.memory.gifs(GUILD, 0)
        self.assertEqual([(item.message_id, item.fans) for item in saved], [(1, {KLAKSON.id})])

    async def test_ranking_hides_private_channels(self) -> None:
        self.assertIn("nikt jeszcze", (await self.bot._gifs_embed(GUILD, self.channel)).description)
        await self.post(1, ZENOBI, 1)
        await self.react(1, KLAKSON.id)
        await self.bot.memory.add_gif(GUILD, gif(2, 77, self.now, channel=PRIVATE))
        await self.react(2, ANIA.id)
        await self.bot.memory.add_gif_duel(GUILD, PUBLIC, 1, self.now, [(ZENOBI.id, True)])
        await self.bot.memory.add_gif_duel(GUILD, PRIVATE, 2, self.now, [(ZENOBI.id, True)])
        embed = await self.bot._gifs_embed(GUILD, self.channel)
        self.assertEqual(
            embed.description, "1. **Zenobi** 4 pkt\n-# reakcje: 1, wygrane pojedynki: 1 z 1, gify: 1"
        )
        self.assertIn(f"https://discord.com/channels/{GUILD}/{PUBLIC}/1", embed.fields[0].value)

    async def test_note_for_conversation(self) -> None:
        asked = "kto wrzuca najlepsze gify?"
        self.assertEqual(await self.bot._gif_note(GUILD, self.channel, asked), [])
        await self.post(1, ZENOBI, 1)
        await self.react(1, KLAKSON.id)
        self.assertIn("1. Zenobi: 1 pkt", (await self.bot._gif_note(GUILD, self.channel, asked))[0])
        with mock.patch("cipereusz_premium.features.gifs.random.random", return_value=0.5):
            self.assertEqual(await self.bot._gif_note(GUILD, self.channel, "co tam"), [])
        with mock.patch("cipereusz_premium.features.gifs.random.random", return_value=0.0):
            self.assertIn("wspomnij", (await self.bot._gif_note(GUILD, self.channel, "co tam"))[0])
            self.assertEqual(await self.bot._gif_note(0, self.channel, "co tam"), [])

    async def test_forget_and_switch_off(self) -> None:
        await self.duel()
        await self.react(1, KLAKSON.id)
        await self.react(2, ZENOBI.id)
        await self.react(2, ANIA.id)
        await self.bot.memory.add_gif_duel(GUILD, PUBLIC, 1, self.now, [(ZENOBI.id, True), (KLAKSON.id, False)])
        await self.bot.memory.forget_user(str(ZENOBI.id))
        self.assertEqual([(g.message_id, g.fans) for g in await self.bot.memory.gifs(GUILD, 0)], [(2, {ANIA.id}), (4, set())])
        self.assertEqual(await self.bot.memory.gif_duels(GUILD, 0), [(PUBLIC, KLAKSON.id, False)])
        left = await self.bot.memory._fetchall("SELECT message_id, user_id FROM gif_reactions")
        self.assertEqual([tuple(row) for row in left], [(2, ANIA.id)])
        self.bot.config.gif_duels_enabled = False
        await self.post(9, KLAKSON, 1)
        self.assertEqual(len(await self.bot.memory.gifs(GUILD, 0)), 2)

    async def test_help_still_fits(self) -> None:
        ctx = mock.Mock(respond=mock.AsyncMock())
        await self.bot.get_command("pomoc").callback(ctx)
        fields = {item.name: item.value for item in ctx.respond.await_args.kwargs["embed"].fields}
        self.assertIn("**/gify** ranking gifow", fields["obrazki"])
        self.assertEqual([name for name, value in fields.items() if len(value) >= 1024], [])


if __name__ == "__main__":
    unittest.main()
