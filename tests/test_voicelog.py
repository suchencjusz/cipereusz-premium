import csv
import io
import os
import tempfile
import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

try:
    import discord

    from cipereusz_premium import voicelog, voicelog_html
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import ToolContext, _tool_context
    from cipereusz_premium.voicelog import Presence, Visit, VoiceLog
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

GUILD, MAIN, SECRET, AFK = 1, 7, 8, 9
WARSAW = ZoneInfo("Europe/Warsaw")
# piatek, 20:00
START = datetime(2026, 12, 18, 20, tzinfo=WARSAW).timestamp()
HOUR = 3600


def visit(user: int, start: float, end: float, channel: int = MAIN, **extra) -> Visit:
    """Godziny liczone od START."""
    values = {"afk": False, "public": True, "active": False, "name": f"osoba{user}", **extra}
    return Visit(0, GUILD, user, values.pop("name"), channel, f"kanal{channel}", START + start * HOUR, START + end * HOUR, **values)


class TestStore(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = VoiceLog(f"{directory.name}/glosowy.sqlite3")
        await self.log.open()
        self.addAsyncCleanup(self.log.close)

    async def sync(self, at: float, *people: int, channel: int = MAIN) -> None:
        await self.log.sync(GUILD, [Presence(user, f"osoba{user}", channel, "k") for user in people], START + at)

    async def spans(self) -> list[tuple[int, int, float, float, bool]]:
        return [(v.user_id, v.channel_id, v.start - START, v.end - START, v.active) for v in await self.log.visits(GUILD)]

    async def test_enter_move_and_leave(self) -> None:
        await self.sync(0, 1)
        await self.sync(60, 1, 2)
        await self.sync(90, 2, channel=SECRET)
        await self.sync(150)
        self.assertEqual(await self.spans(), [(1, MAIN, 0, 90, False), (2, MAIN, 60, 90, False), (2, SECRET, 90, 150, False)])

    async def test_short_restart_continues_visit(self) -> None:
        await self.sync(0, 1, 2)
        await self.log.close()
        await self.log.open()
        await self.sync(300, 1)
        # osoba 2 wyszla nie wiadomo kiedy, wiec liczy sie ostatnia pewna chwila
        self.assertEqual(await self.spans(), [(1, MAIN, 0, 300, True), (2, MAIN, 0, 0, False)])

    async def test_long_outage_is_not_counted(self) -> None:
        await self.sync(0, 1)
        await self.sync(60, 1)
        await self.sync(8 * HOUR, 1)
        self.assertEqual(await self.spans(), [(1, MAIN, 0, 60, False), (1, MAIN, 8 * HOUR, 8 * HOUR, True)])

    async def test_forget_user_and_since(self) -> None:
        await self.sync(0, 1, 2)
        await self.sync(60, 2)
        self.assertEqual([v.user_id for v in await self.log.visits(GUILD, START + 59)], [1, 2])
        self.assertEqual(await self.log.forget_user(1), 1)
        self.assertEqual([v.user_id for v in await self.log.visits(GUILD)], [2])
        self.assertEqual(await self.log.visits(GUILD, START + 60), [])


class TestMeasure(unittest.TestCase):
    def test_people_pairs_and_alone(self) -> None:
        stats = voicelog.measure([visit(1, 0, 3), visit(2, 1, 2), visit(3, 1, 2, channel=SECRET)], WARSAW)
        self.assertEqual(stats.people, {1: 3 * HOUR, 2: HOUR, 3: HOUR})
        self.assertEqual(stats.pairs, {(1, 2): HOUR})
        self.assertEqual(stats.alone, {1: 2 * HOUR, 3: HOUR})
        self.assertEqual(stats.company(2), {1: HOUR})
        self.assertIsNone(stats.longest_gathering)

    def test_short_break_does_not_end_sitting_or_gathering(self) -> None:
        minute = 1 / 60
        stats = voicelog.measure(
            [visit(1, 0, 4), visit(2, 0, 4), visit(3, 0, 1), visit(3, 1 + 2 * minute, 2), visit(4, 1.5, 2), visit(3, 3, 4)], WARSAW
        )
        self.assertEqual([round(s.seconds / HOUR, 3) for s in stats.sittings if s.user_id == 3], [2, 1])
        self.assertEqual([(g.seconds / HOUR, g.peak, g.people) for g in stats.gatherings], [(2, 4, {1, 2, 3, 4}), (1, 3, {1, 2, 3})])
        self.assertAlmostEqual(stats.people[3], (3 - 2 * minute) * HOUR)

    def test_afk_does_not_count(self) -> None:
        self.assertEqual(voicelog.measure([visit(1, 0, 5, channel=AFK, afk=True)], WARSAW).people, {})

    def test_time_is_split_between_hours_and_days(self) -> None:
        stats = voicelog.measure([visit(1, 3.5, 4.5)], WARSAW)
        self.assertEqual(stats.week, {(4, 23): HOUR / 2, (5, 0): HOUR / 2})
        self.assertEqual(stats.days, {date(2026, 12, 18): HOUR / 2, date(2026, 12, 19): HOUR / 2})

    def test_clip(self) -> None:
        self.assertEqual([v.seconds for v in voicelog.clip([visit(1, 0, 1), visit(1, 1, 4)], START + 2 * HOUR)], [2 * HOUR])

    def test_csv_opens_in_excel_and_has_no_formulas(self) -> None:
        data = voicelog.to_csv([visit(1, 0, 1, name="=1+1"), visit(2, 0, 2, active=True)], WARSAW, {1: "=1+1", 2: "a;b"})
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig")), delimiter=";"))
        self.assertEqual([row["osoba"] for row in rows], ["'=1+1", "a;b"])
        self.assertEqual((rows[0]["wejscie"], rows[0]["wyjscie"]), ("2026-12-18 20:00:00", "2026-12-18 21:00:00"))
        self.assertEqual((rows[1]["sekundy"], rows[1]["nadal_siedzi"]), ("7200", "1"))

    def test_html_escapes_names_for_every_period_length(self) -> None:
        for days in (1, 100, 1000):
            visits = [visit(1, 0, 1, name='<script>"x'), visit(2, 0, 1), visit(1, days * 24, days * 24 + 1, name='<script>"x')]
            page = voicelog_html.render("S&S", voicelog.measure(visits, WARSAW), START, visits[-1].end, WARSAW).decode()
            self.assertNotIn('<script>"x', page)
            self.assertIn("&lt;script&gt;&quot;x + osoba2", page)
            self.assertIn("Głosowy: S&amp;S", page)


class TestVoiceLogInBot(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3", "TZ": "Europe/Warsaw"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bot = CipekBot(load_config())
        await self.bot.memory.open()
        await self.bot.voicelog.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.voicelog.close)
        self.addAsyncCleanup(self.bot.llm.client.close)

        self.now = START
        clock = mock.patch("cipereusz_premium.features.voicelog.time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

        # prawdziwe klasy py-corda, zeby sprawdzic tez uprawnienia i pamiec podreczna
        self.connection = self.bot._connection
        self.connection.user = SimpleNamespace(id=999)
        hidden = [{"id": str(GUILD), "type": 0, "allow": "0", "deny": str(discord.Permissions(view_channel=True).value)}]
        everyone = {
            "id": str(GUILD), "name": "@everyone", "permissions": str(discord.Permissions(view_channel=True).value), "position": 0,
            "color": 0, "colors": {"primary_color": 0, "secondary_color": None, "tertiary_color": None},
            "hoist": False, "managed": False, "mentionable": False, "flags": 0,
        }
        self.guild = discord.Guild(state=self.connection, data={
            "id": str(GUILD), "name": "g", "owner_id": "500", "roles": [everyone], "emojis": [], "features": [],
            "member_count": 4, "afk_channel_id": str(AFK), "members": [], "voice_states": [],
            "channels": [
                {"id": "5", "type": 0, "name": "ogolny", "position": 0, "permission_overwrites": []},
                *({
                    "id": str(id), "type": 2, "name": name, "position": 0, "bitrate": 1, "user_limit": 0,
                    "permission_overwrites": hidden if id == SECRET else [],
                } for id, name in ((MAIN, "glowny"), (SECRET, "tajny"), (AFK, "afk"))),
            ],
        })
        self.connection._add_guild(self.guild)
        self.channel = self.guild.get_channel(5)

    async def move(self, user: int, channel: int | None, bot: bool = False) -> None:
        events: list = []
        data = {
            "user_id": str(user), "channel_id": channel and str(channel), "guild_id": str(GUILD), "session_id": "s",
            "deaf": False, "mute": False, "self_deaf": False, "self_mute": False, "self_video": False, "suppress": False,
            "request_to_speak_timestamp": None,
            "member": {
                "user": {"id": str(user), "username": f"osoba{user}", "discriminator": "0", "avatar": None, "bot": bot},
                "roles": [], "joined_at": "2026-01-01T00:00:00+00:00", "deaf": False, "mute": False, "flags": 0,
            },
        }
        with mock.patch.object(self.connection, "dispatch", lambda _name, *args: events.append(args)):
            self.connection.parse_voice_state_update(data)
        await self.bot.on_voice_state_update(*events[0])

    async def wait(self, seconds: float) -> None:
        for _ in range(int(seconds // 60)):
            self.now += 60
            await self.bot._log_voice(self.guild)

    async def tool(self, **args) -> tuple[str, ToolContext]:
        context = ToolContext(GUILD, 5, 1, channel=self.channel)
        token = _tool_context.set(context)
        try:
            return await self.bot.tools.call("glosowy", args), context
        finally:
            _tool_context.reset(token)

    async def test_events_end_up_in_report_without_bots_and_secret_channels(self) -> None:
        await self.move(1, MAIN)
        await self.move(2, MAIN)
        await self.move(30, MAIN, bot=True)
        await self.move(3, SECRET)
        await self.wait(HOUR)
        await self.move(2, None)
        await self.wait(HOUR)

        text, context = await self.tool()
        self.assertIn("1. osoba1: 2 godz.; 2. osoba2: 1 godz.\n", text)
        self.assertIn("osoba1 + osoba2: 1 godz.", text)
        self.assertIn("teraz siedzą: glowny: osoba1", text)
        self.assertNotIn("osoba3", text)
        self.assertNotIn("osoba30", text)
        self.assertIsNone(context.meme)

        self.assertIn("samotnie: 50% czasu", (await self.tool(osoba="osoba1"))[0])
        self.assertIn("nie siedzi", (await self.tool(osoba="osoba3"))[0])
        text, context = await self.tool(plik="csv")
        self.assertIn("doklei się sam", text)
        self.assertNotIn(b"tajny", context.meme[0])

    async def test_command_sends_embed_and_file(self) -> None:
        await self.move(1, MAIN)
        await self.wait(HOUR)
        ctx = SimpleNamespace(guild=self.guild, channel=self.channel, defer=mock.AsyncMock(), respond=mock.AsyncMock())
        with mock.patch("cipereusz_premium.features.voicelog._now_local", return_value=datetime(2026, 12, 18, 22, tzinfo=WARSAW)):
            await self.bot.get_command("glosowy").callback(ctx, 30, None, "html")
        sent = ctx.respond.await_args.kwargs
        self.assertIn("osoba1: 1 godz.", sent["embed"].fields[0].value)
        self.assertEqual(sent["file"].filename, "glosowy-2026-12-18.html")

    async def test_deleted_channel_stays_only_if_it_was_public(self) -> None:
        await self.move(1, MAIN)
        await self.move(3, SECRET)
        await self.wait(HOUR)
        for channel in (MAIN, SECRET):
            self.guild._remove_channel(self.guild.get_channel(channel))
        text, _ = await self.tool()
        self.assertIn("osoba1: 1 godz.", text)
        self.assertNotIn("osoba3", text)

    async def test_lost_connection_does_not_add_time(self) -> None:
        await self.move(1, MAIN)
        await self.wait(HOUR)
        await self.bot.on_disconnect()
        await self.wait(3 * HOUR)
        await self.bot.on_resumed()
        await self.wait(120)
        self.assertEqual([round(v.seconds) for v in await self.bot.voicelog.visits(GUILD)], [HOUR, 60])

    async def test_unknown_person_is_fetched_once(self) -> None:
        self.guild._voice_states[4] = SimpleNamespace(channel=self.guild.get_channel(MAIN))
        member = SimpleNamespace(id=4, bot=False, display_name="cichy")
        with mock.patch.object(discord.Guild, "fetch_member", mock.AsyncMock(return_value=member)) as fetch:
            await self.wait(180)
        fetch.assert_awaited_once_with(4)
        self.assertEqual([v.name for v in await self.bot.voicelog.visits(GUILD)], ["cichy"])


if __name__ == "__main__":
    unittest.main()
