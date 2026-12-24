import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

try:
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.night import NightModel, in_hours, magic_packet, parse_hours
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")


class FakeServer:
    """Udaje ollame: lista modeli i odpowiedzi, albo blad, gdy lezy."""

    def __init__(self) -> None:
        self.up = True
        self.answers: list[str] = []
        self.asked: list[dict] = []
        self.models = SimpleNamespace(list=self._list)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def with_options(self, **_: object) -> "FakeServer":
        return self

    async def _list(self) -> list:
        if not self.up:
            raise ConnectionError("lezy")
        return []

    async def _create(self, **kwargs):
        if not self.up:
            raise ConnectionError("lezy")
        self.asked.append(kwargs)
        message = SimpleNamespace(content=self.answers.pop(0), tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=SimpleNamespace(completion_tokens=30))

    async def close(self) -> None: ...


class TestHours(unittest.TestCase):
    def test_hours_and_wake_packet(self) -> None:
        self.assertEqual(parse_hours("3-9"), (3, 9))
        self.assertEqual(parse_hours(" 23 - 6 "), (23, 6))
        self.assertIsNone(parse_hours("rano"))
        self.assertIsNone(parse_hours("5-5"))
        self.assertTrue(in_hours((3, 9), 3))
        self.assertFalse(in_hours((3, 9), 9))
        self.assertTrue(in_hours((23, 6), 1))
        self.assertFalse(in_hours((23, 6), 12))
        packet = magic_packet("AA:bb:cc:dd:ee:01")
        self.assertEqual(len(packet), 102)
        self.assertEqual(packet[6:12], bytes.fromhex("aabbccddee01"))
        with self.assertRaises(ValueError):
            magic_packet("zly")


class TestNightModel(unittest.IsolatedAsyncioTestCase):
    def model(self, hour: int, **extra) -> tuple[NightModel, FakeServer]:
        night = NightModel("http://x/v1", "qwen3:8b", (3, 9), lambda: datetime(2026, 12, 28, hour), **extra)
        server = FakeServer()
        night.client = server
        return night, server

    async def test_sleeps_by_day_and_works_at_night(self) -> None:
        night, _ = self.model(14)
        self.assertFalse(await night.ready())
        night, server = self.model(4)
        self.assertTrue(await night.ready())
        server.answers = ["<think>hmm</think>gotowe"]
        self.assertEqual(await night.ask([{"role": "user", "content": "x"}], 50), "gotowe")
        self.assertEqual(night.answered, 1)
        self.assertEqual(server.asked[0]["reasoning_effort"], "none")
        self.assertGreater(night.last_speed, 0)

    async def test_down_server_gets_woken_once(self) -> None:
        night, server = self.model(4, wake_mac="aa:bb:cc:dd:ee:01", wake_address="192.168.1.255")
        server.up = False
        with mock.patch("cipereusz_premium.night.socket.socket") as sock:
            self.assertFalse(await night.ready())
            night._checked = (float("-inf"), False)
            self.assertFalse(await night.ready())
        sent = sock.return_value.__enter__.return_value.sendto
        self.assertEqual(sent.call_count, 1)
        self.assertEqual(sent.call_args.args[1], ("192.168.1.255", 9))
        self.assertIn("nie odpowiada", night.status())

    def test_whole_day_until_date_then_normal_hours(self) -> None:
        night, _ = self.model(14, always_until=datetime(2026, 12, 27, 23, 59))
        night.clock = lambda: datetime(2026, 12, 27, 14)
        self.assertTrue(night.always())
        self.assertTrue(night.is_night())
        self.assertFalse(night.last_hour())
        self.assertIn("cała doba", night.status())
        night.clock = lambda: datetime(2026, 12, 28, 0, 0)
        self.assertFalse(night.always())
        self.assertFalse(night.is_night())
        night.clock = lambda: datetime(2026, 12, 28, 4)
        self.assertTrue(night.is_night())

    def test_last_hour(self) -> None:
        self.assertTrue(self.model(8)[0].last_hour())
        self.assertFalse(self.model(7)[0].last_hour())
        self.assertFalse(self.model(9)[0].last_hour())


class TestBotNight(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "OPENROUTER_PAID_MODEL": "", "GROQ_FALLBACK_MODEL": "none",
            "NIGHT_LLM_URL": "http://192.168.1.50:11434/v1", "NIGHT_LLM_MODEL": "qwen3:8b", "NIGHT_HOURS": "3-9",
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.night = self.bot.llm.night
        self.server = FakeServer()
        self.night.client = self.server
        self.cloud: list[dict] = []
        self.bot.llm.client.chat.completions.create = self._cloud

    async def _cloud(self, **kwargs):
        self.cloud.append(kwargs)
        message = SimpleNamespace(content="z chmury", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    def at(self, hour: int):
        return mock.patch.object(self.night, "clock", lambda: datetime(2026, 12, 28, hour))

    async def test_background_goes_to_night_server_and_falls_back_to_cloud(self) -> None:
        self.server.answers = ["z nocy"]
        with self.at(4):
            self.assertEqual(await self.bot.llm.write_script("s", "u", 100, background=True), "z nocy")
            self.server.up = False
            self.night._checked = (float("-inf"), True)
            self.assertEqual(await self.bot.llm.write_script("s", "u", 100, background=True), "z chmury")
        self.assertEqual(len(self.cloud), 1)

    async def test_chat_and_daytime_never_touch_night_server(self) -> None:
        with self.at(4):
            await self.bot.llm.write_script("s", "u", 100)
        with self.at(14):
            await self.bot.llm.write_script("s", "u", 100, background=True)
        self.assertEqual(self.server.asked, [])
        self.assertEqual(len(self.cloud), 2)

    async def test_ideas_non_stop_until_date_and_only_on_own_server(self) -> None:
        self.night.always_until = datetime(2026, 12, 27, 23, 59)
        guild = SimpleNamespace(id=1)
        invent = mock.AsyncMock(return_value={1, 2, 3})
        with mock.patch.object(self.bot, "_invent_modules", invent), \
                mock.patch.object(type(self.bot), "guilds", new=[guild]), \
                mock.patch.object(self.bot.memory, "get_ideas", mock.AsyncMock(return_value=[])), \
                mock.patch.object(self.bot.memory, "get_setting", mock.AsyncMock(return_value="")):
            with mock.patch.object(self.night, "clock", lambda: datetime(2026, 12, 25, 14)):
                await self.bot.ideas_watchdog.coro(self.bot)
                await self.bot.ideas_watchdog.coro(self.bot)
                self.assertEqual(invent.await_count, 2)
                self.server.up = False
                self.night._checked = (float("-inf"), True)
                await self.bot.ideas_watchdog.coro(self.bot)
                self.assertEqual(invent.await_count, 2)
            # po terminie znowu raz na noc, a w dzien nic
            with mock.patch.object(self.night, "clock", lambda: datetime(2026, 12, 28, 14)):
                await self.bot.ideas_watchdog.coro(self.bot)
            self.assertEqual(invent.await_count, 2)

    def test_always_until_comes_from_env(self) -> None:
        with mock.patch.dict(os.environ, {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "NIGHT_ALWAYS_UNTIL": "2026-12-27 23:59"}):
            self.assertEqual(load_config().night_always_until, datetime(2026, 12, 27, 23, 59))

    async def test_night_jobs_wait_for_server_until_last_hour(self) -> None:
        self.server.up = False
        with self.at(4):
            self.assertTrue(self.bot._night_window(2, 6))
            self.assertFalse(await self.bot._night_turn())
        self.night._checked = (float("-inf"), False)
        with self.at(8):
            self.assertTrue(await self.bot._night_turn())
        with self.at(10):
            self.assertFalse(self.bot._night_window(2, 6))


if __name__ == "__main__":
    unittest.main()
